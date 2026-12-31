"""Tests for clip failure classification, 1-retry-then-bench logic, and admin DM alerts."""

import asyncio
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord

LIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if LIVE_DIR not in sys.path:
    sys.path.insert(0, LIVE_DIR)

# autopep8: off
from bot.commands.clips import ClipTriviaCog, classify_clip_error  # noqa: E402
from bot.config import JAM_USER_ID  # noqa: E402
from bot.database.trivia import TriviaDatabase  # noqa: E402
# autopep8: on


def test_classify_clip_error_categories():
    """Verify error classification separates environment/per-clip errors from transient Gemini API errors."""
    cat, transient = classify_clip_error(
        "ERROR: You have requested downloading the video partially, but ffmpeg is not installed. Aborting"
    )
    assert "ffmpeg" in cat.lower()
    assert transient is False

    cat, transient = classify_clip_error(
        "ERROR: [youtube] tRi1992qiSU: Sign in to confirm you’re not a bot. Use --cookies for authentication."
    )
    assert "bot-check" in cat.lower()
    assert transient is False

    cat, transient = classify_clip_error("ERROR: Video unavailable / 404 Not Found")
    assert "unavailable" in cat.lower()
    assert transient is False

    cat, transient = classify_clip_error("Gemini analysis failed: 429 RESOURCE_EXHAUSTED quota exceeded")
    assert "gemini" in cat.lower()
    assert transient is True


def test_clip_lore_exists_allows_retry_pending_and_skips_benched():
    """clip_lore_exists should return False for RETRY_PENDING (1 retry) and True for BENCHED/COMPLETED."""
    mock_cursor = MagicMock()
    mock_conn = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    mock_db_manager = MagicMock()
    mock_db_manager.get_connection.return_value = mock_conn
    trivia_db = TriviaDatabase(mock_db_manager)

    # Not in DB -> False
    mock_cursor.fetchone.return_value = None
    assert trivia_db.clip_lore_exists("https://youtube.com/clip/abc") is False

    # RETRY_PENDING -> False (gets 1 retry)
    mock_cursor.fetchone.return_value = {"batch_status": "RETRY_PENDING"}
    assert trivia_db.clip_lore_exists("https://youtube.com/clip/abc") is False

    # BENCHED -> True (skipped)
    mock_cursor.fetchone.return_value = {"batch_status": "BENCHED"}
    assert trivia_db.clip_lore_exists("https://youtube.com/clip/abc") is True

    # COMPLETED -> True (skipped)
    mock_cursor.fetchone.return_value = {"batch_status": "COMPLETED"}
    assert trivia_db.clip_lore_exists("https://youtube.com/clip/abc") is True

    # Legacy NULL status -> True (skipped)
    mock_cursor.fetchone.return_value = {"batch_status": None}
    assert trivia_db.clip_lore_exists("https://youtube.com/clip/abc") is True


def test_record_clip_failure_returns_retry_then_benched():
    """record_clip_failure records RETRY_PENDING on 1st failure and BENCHED on 2nd failure."""
    mock_cursor = MagicMock()
    mock_conn = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    mock_db_manager = MagicMock()
    mock_db_manager.get_connection.return_value = mock_conn
    trivia_db = TriviaDatabase(mock_db_manager)

    mock_cursor.fetchone.return_value = {"batch_status": "RETRY_PENDING"}
    status_1 = trivia_db.record_clip_failure("https://youtube.com/clip/test1", "Missing ffmpeg")
    assert status_1 == "RETRY_PENDING"

    mock_cursor.fetchone.return_value = {"batch_status": "BENCHED"}
    status_2 = trivia_db.record_clip_failure("https://youtube.com/clip/test1", "Missing ffmpeg")
    assert status_2 == "BENCHED"
    assert mock_conn.commit.call_count == 2


def test_process_backlog_batch_dms_jam_when_all_clips_fail():
    """When an automated batch scan fails to download all clips, JAM receives a DM alert with reasons."""
    mock_jam = MagicMock()
    mock_jam.send = AsyncMock()

    mock_msg = MagicMock()
    mock_msg.id = 12345
    mock_msg.author = MagicMock(bot=False)
    mock_msg.content = "https://youtube.com/clip/UgkxTestClip123"
    mock_msg.created_at = datetime.now(timezone.utc)
    mock_msg.add_reaction = AsyncMock()
    mock_msg.reactions = []

    async def fake_history(limit=200, before=None):
        yield mock_msg

    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_channel.history = fake_history

    mock_bot = MagicMock()
    mock_bot.user = MagicMock()
    mock_bot.get_channel.return_value = mock_channel
    mock_bot.fetch_user = AsyncMock(return_value=mock_jam)

    mock_db = MagicMock()
    mock_db.trivia.has_pending_batch.return_value = False
    mock_db.trivia.clip_lore_exists.return_value = False
    mock_db.trivia.record_clip_failure.return_value = "RETRY_PENDING"
    mock_db.games.get_all_played_games.return_value = []

    mock_client = MagicMock()

    with patch("bot.commands.clips.get_database", return_value=mock_db), \
            patch("bot.handlers.ai_handler.gemini_batch_client", mock_client):
        cog = ClipTriviaCog(mock_bot)
        cog.parser._download_video_with_error = MagicMock(
            return_value=(None, "ERROR: You have requested downloading the video partially, but ffmpeg is not installed. Aborting")
        )
        found, queued = asyncio.run(
            cog.process_backlog_batch(search_limit=50, max_process=10, ctx=None, resume_from_state=False)
        )

    assert found == 1
    assert queued == 0
    mock_db.trivia.record_clip_failure.assert_called_once()
    mock_bot.fetch_user.assert_awaited_with(JAM_USER_ID)
    mock_jam.send.assert_awaited_once()
    dm_text = mock_jam.send.call_args.args[0]
    assert "Automated Clip Scan Alert" in dm_text
    assert "Missing ffmpeg" in dm_text
    assert "queued for 1 retry" in dm_text


def test_process_clips_live_does_not_bench_transient_gemini_quota_errors():
    """Transient Gemini quota errors should NOT bench clips in !process_clips_live."""
    mock_msg = MagicMock()
    mock_msg.id = 99999
    mock_msg.author = MagicMock(bot=False)
    mock_msg.content = "https://www.twitch.tv/jonesyspacecat/clip/GoodClip123"
    mock_msg.created_at = datetime.now(timezone.utc)

    async def fake_history(limit=5000):
        yield mock_msg

    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_channel.history = fake_history

    mock_bot = MagicMock()
    mock_bot.user = MagicMock()
    mock_bot.get_channel.return_value = mock_channel

    mock_status_msg = MagicMock()
    mock_status_msg.edit = AsyncMock()

    mock_ctx = MagicMock()
    mock_ctx.author = MagicMock(id=JAM_USER_ID)
    mock_ctx.send = AsyncMock(return_value=mock_status_msg)

    mock_db = MagicMock()
    mock_db.trivia.clip_lore_exists.return_value = False

    with patch("bot.commands.clips.get_database", return_value=mock_db):
        cog = ClipTriviaCog(mock_bot)

        async def fake_process_clip(url, msg, is_batch=False):
            cog.parser.last_error = "Gemini analysis failed: 429 RESOURCE_EXHAUSTED"
            return False

        cog.parser.process_clip = fake_process_clip
        asyncio.run(cog.process_clips_live.callback(cog, mock_ctx, limit=5))

    mock_db.trivia.record_clip_failure.assert_not_called()
    final_edit = mock_status_msg.edit.call_args.kwargs["content"]
    assert "Gemini API / quota error" in final_edit
