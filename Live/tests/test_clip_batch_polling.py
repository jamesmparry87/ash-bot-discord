"""
Tests for Gemini Batch API clip polling:
- JOB_STATE_SUCCEEDED downloading via batch.dest.file_name and reading JSONL "key"
- JOB_STATE_FAILED / EXPIRED cleanup via clear_batch_job_clips
- 404 NOT_FOUND automatic recovery
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

LIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if LIVE_DIR not in sys.path:
    sys.path.insert(0, LIVE_DIR)

# autopep8: off
from bot.tasks import scheduled  # noqa: E402
# autopep8: on


def _make_mock_bot_and_channel():
    mock_msg = MagicMock()
    mock_msg.add_reaction = AsyncMock()
    mock_msg.remove_reaction = AsyncMock()

    mock_channel = MagicMock()
    mock_channel.fetch_message = AsyncMock(return_value=mock_msg)

    mock_cog = MagicMock()
    mock_cog.target_channel_id = 1210874007591718982

    mock_jam = MagicMock()
    mock_jam.send = AsyncMock()

    mock_bot = MagicMock()
    mock_bot.user = MagicMock()
    mock_bot.get_cog = MagicMock(return_value=mock_cog)
    mock_bot.get_channel = MagicMock(return_value=mock_channel)
    mock_bot.fetch_user = AsyncMock(return_value=mock_jam)

    return mock_bot, mock_msg, mock_jam


def test_poll_gemini_batches_succeeded_downloads_dest_file_and_reacts():
    """JOB_STATE_SUCCEEDED downloads batch.dest.file_name, parses JSONL 'key', updates DB, and adds ✅."""
    mock_bot, mock_msg, mock_jam = _make_mock_bot_and_channel()

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.get_pending_batch_clips = MagicMock(
        return_value=[
            {
                "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/TestClip1",
                "batch_job_id": "batches/job123",
                "batch_status": "PROCESSING"}])
    mock_db.trivia.update_clip_lore_from_batch = MagicMock(return_value=True)
    mock_db.trivia.clear_batch_job_clips = MagicMock(return_value=0)
    mock_db.log_token_usage = MagicMock()

    clip_payload = {
        "game_title": "Elden Ring",
        "reaction": "Screamed in panic",
        "trigger": "Ambushed by a Rune Bear",
        "lore_summary": "Jonesy was ambushed by a Rune Bear while looting in Elden Ring.",
        "notable_quote": "Oh no not the giant bear again run away!",
        "emotion_category": "Terror",
        "characters_involved": "Rune Bear",
        "clip_outcome": "Death",
    }
    jsonl_line = json.dumps({
        "key": "https://www.twitch.tv/jonesyspacecat/clip/TestClip1|999888777",
        "response": {
            "candidates": [{"content": {"parts": [{"text": json.dumps(clip_payload)}]}}],
            "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 120},
        },
    }).encode("utf-8")

    fake_batch = SimpleNamespace(
        state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
        dest=SimpleNamespace(file_name="files/output-jsonl-123"),
    )

    mock_client = MagicMock()
    mock_client.batches.get = MagicMock(return_value=fake_batch)
    mock_client.files.download = MagicMock(return_value=jsonl_line)
    mock_client.batches.delete = MagicMock()

    with patch.object(scheduled, "get_bot_instance", return_value=mock_bot), \
            patch.object(scheduled, "get_database", return_value=mock_db), \
            patch("bot.handlers.ai_handler.gemini_batch_client", mock_client):
        asyncio.run(scheduled.poll_gemini_batches.coro())

    mock_client.files.download.assert_called_once_with(file="files/output-jsonl-123")
    mock_db.trivia.update_clip_lore_from_batch.assert_called_once()
    call_url, call_data = mock_db.trivia.update_clip_lore_from_batch.call_args.args
    assert call_url == "https://www.twitch.tv/jonesyspacecat/clip/TestClip1"
    assert call_data["batch_status"] == "COMPLETED"
    assert call_data["game_title"] == "Elden Ring"
    mock_msg.add_reaction.assert_awaited_once_with("✅")
    mock_jam.send.assert_awaited()


def test_poll_gemini_batches_failed_clears_stuck_rows():
    """JOB_STATE_FAILED clears stuck placeholder rows and notifies JAM."""
    mock_bot, _, mock_jam = _make_mock_bot_and_channel()

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.get_pending_batch_clips = MagicMock(
        return_value=[
            {
                "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/TestClip2",
                "batch_job_id": "batches/failed1",
                "batch_status": "PROCESSING"}])
    mock_db.trivia.clear_batch_job_clips = MagicMock(return_value=12)

    fake_batch = SimpleNamespace(state=SimpleNamespace(name="JOB_STATE_FAILED"), dest=None)
    mock_client = MagicMock()
    mock_client.batches.get = MagicMock(return_value=fake_batch)

    with patch.object(scheduled, "get_bot_instance", return_value=mock_bot), \
            patch.object(scheduled, "get_database", return_value=mock_db), \
            patch("bot.handlers.ai_handler.gemini_batch_client", mock_client):
        asyncio.run(scheduled.poll_gemini_batches.coro())

    mock_db.trivia.clear_batch_job_clips.assert_called_once_with("batches/failed1")
    mock_jam.send.assert_awaited_once()
    assert "12" in mock_jam.send.call_args.args[0]


def test_poll_gemini_batches_404_auto_clears_expired_job():
    """404 NOT_FOUND from Gemini API automatically clears the expired batch's placeholder rows."""
    mock_bot, _, _ = _make_mock_bot_and_channel()

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.get_pending_batch_clips = MagicMock(
        return_value=[
            {
                "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/OldClip",
                "batch_job_id": "batches/expired404",
                "batch_status": "PROCESSING"}])
    mock_db.trivia.clear_batch_job_clips = MagicMock(return_value=998)

    mock_client = MagicMock()
    mock_client.batches.get = MagicMock(side_effect=RuntimeError("404 NOT_FOUND. Requested entity was not found."))

    with patch.object(scheduled, "get_bot_instance", return_value=mock_bot), \
            patch.object(scheduled, "get_database", return_value=mock_db), \
            patch("bot.handlers.ai_handler.gemini_batch_client", mock_client):
        asyncio.run(scheduled.poll_gemini_batches.coro())

    mock_db.trivia.clear_batch_job_clips.assert_called_once_with("batches/expired404")


def test_process_clips_live_uses_live_client_and_adds_checkmark():
    """!process_clips_live processes unprocessed clips with is_batch=False and swaps 👀 -> ✅."""
    import discord
    from bot.commands import clips as clips_mod
    from bot.config import JAM_USER_ID

    mock_bot = MagicMock()
    mock_bot.user = MagicMock()

    clip_msg = MagicMock()
    clip_msg.id = 555123
    clip_msg.author = MagicMock(bot=False)
    clip_msg.content = "Check out this clip https://clips.twitch.tv/FunnyMoment123"
    clip_msg.add_reaction = AsyncMock()
    clip_msg.remove_reaction = AsyncMock()

    async def _fake_history(limit=2000):
        yield clip_msg

    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_channel.history = _fake_history
    mock_bot.get_channel = MagicMock(return_value=mock_channel)

    status_msg = MagicMock()
    status_msg.edit = AsyncMock()

    ctx = MagicMock()
    ctx.author = MagicMock(id=JAM_USER_ID)
    ctx.send = AsyncMock(return_value=status_msg)

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.clip_lore_exists = MagicMock(return_value=False)
    mock_db.trivia.is_clip_completed = MagicMock(return_value=True)

    with patch.object(clips_mod, "get_database", return_value=mock_db):
        cog = clips_mod.ClipTriviaCog(mock_bot)
        cog.parser.process_clip = AsyncMock(return_value=True)
        asyncio.run(cog.process_clips_live.callback(cog, ctx, 25))

    cog.parser.process_clip.assert_awaited_once_with(
        "https://clips.twitch.tv/FunnyMoment123",
        clip_msg,
        is_batch=False,
    )
    clip_msg.add_reaction.assert_awaited_once_with("✅")
    clip_msg.remove_reaction.assert_any_await("👀", mock_bot.user)
    status_msg.edit.assert_awaited()


def test_cleanup_gemini_files_skips_batch_files_when_batch_active():
    """cleanup_gemini_files must NOT delete Batch API files while a batch job is pending/processing."""
    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.has_pending_batch = MagicMock(return_value=True)

    mock_batch_client = MagicMock()
    mock_batch_client.files.list = MagicMock(return_value=[SimpleNamespace(name="files/batch-video-1")])
    mock_batch_client.files.delete = MagicMock()

    mock_live_client = MagicMock()
    mock_live_client.files.list = MagicMock(return_value=[SimpleNamespace(name="files/live-temp-1")])
    mock_live_client.files.delete = MagicMock()

    with patch.object(scheduled, "get_database", return_value=mock_db), \
            patch.object(scheduled, "get_bot_instance", return_value=None), \
            patch("bot.handlers.ai_handler.gemini_batch_client", mock_batch_client), \
            patch("bot.handlers.ai_handler.gemini_live_client", mock_live_client):
        asyncio.run(scheduled.cleanup_gemini_files.coro())

    mock_batch_client.files.delete.assert_not_called()
    mock_live_client.files.delete.assert_called_once_with(name="files/live-temp-1")


def test_process_backlog_batch_skips_overlapping_run():
    """process_backlog_batch returns immediately if another upload pass is already in progress."""
    import discord
    from bot.commands import clips as clips_mod

    mock_bot = MagicMock()
    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_bot.get_channel = MagicMock(return_value=mock_channel)

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.has_pending_batch = MagicMock(return_value=False)

    with patch.object(clips_mod, "get_database", return_value=mock_db):
        cog = clips_mod.ClipTriviaCog(mock_bot)
        cog._batch_in_progress = True
        found, queued = asyncio.run(cog.process_backlog_batch(search_limit=10, max_process=5, ctx=None))

    assert (found, queued) == (0, 0)


def test_poll_gemini_batches_does_not_react_or_delete_when_db_save_fails():
    """If update_clip_lore_from_batch returns False, do NOT add ✅, report failure, and keep batch job."""
    mock_bot, mock_msg, mock_jam = _make_mock_bot_and_channel()

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.get_pending_batch_clips = MagicMock(
        return_value=[
            {
                "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/FailSave1",
                "batch_job_id": "batches/jobfaildb",
                "batch_status": "PROCESSING"}])
    mock_db.trivia.update_clip_lore_from_batch = MagicMock(return_value=False)
    mock_db.trivia.clear_batch_job_clips = MagicMock(return_value=0)
    mock_db.log_token_usage = MagicMock()

    clip_payload = {
        "game_title": "Elden Ring",
        "reaction": "Screamed",
        "trigger": "Rune Bear",
        "lore_summary": "Ambushed by Rune Bear.",
        "notable_quote": "Oh no not the giant bear again!",
        "emotion_category": "Terror",
        "characters_involved": "Rune Bear",
        "clip_outcome": "Death",
    }
    jsonl_line = json.dumps({
        "key": "https://www.twitch.tv/jonesyspacecat/clip/FailSave1|111222333",
        "response": {
            "candidates": [{"content": {"parts": [{"text": json.dumps(clip_payload)}]}}],
        },
    }).encode("utf-8")

    fake_batch = SimpleNamespace(
        state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
        dest=SimpleNamespace(file_name="files/output-faildb"),
    )

    mock_client = MagicMock()
    mock_client.batches.get = MagicMock(return_value=fake_batch)
    mock_client.files.download = MagicMock(return_value=jsonl_line)
    mock_client.batches.delete = MagicMock()

    with patch.object(scheduled, "get_bot_instance", return_value=mock_bot), \
            patch.object(scheduled, "get_database", return_value=mock_db), \
            patch("bot.handlers.ai_handler.gemini_batch_client", mock_client):
        asyncio.run(scheduled.poll_gemini_batches.coro())

    mock_msg.add_reaction.assert_not_awaited()
    mock_client.batches.delete.assert_not_called()
    mock_db.trivia.clear_batch_job_clips.assert_not_called()
    dm_text = mock_jam.send.call_args.args[0]
    assert "Database save failures" in dm_text
    assert "0 clips" in dm_text


def test_process_clips_live_skips_reactions_on_old_backlog_messages():
    """Old backlog clips (>24h old) are saved silently without adding reactions (avoids pinging posters)."""
    from datetime import datetime, timedelta, timezone
    import discord
    from bot.commands import clips as clips_mod
    from bot.config import JAM_USER_ID

    mock_bot = MagicMock()
    mock_bot.user = MagicMock()

    old_msg = MagicMock()
    old_msg.id = 777888
    old_msg.author = MagicMock(bot=False)
    old_msg.created_at = datetime.now(timezone.utc) - timedelta(days=5)
    old_msg.content = "Old clip https://clips.twitch.tv/OldOzricClip99"
    old_msg.add_reaction = AsyncMock()
    old_msg.remove_reaction = AsyncMock()

    async def _fake_history(limit=5000):
        yield old_msg

    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_channel.history = _fake_history
    mock_bot.get_channel = MagicMock(return_value=mock_channel)

    status_msg = MagicMock()
    status_msg.edit = AsyncMock()

    ctx = MagicMock()
    ctx.author = MagicMock(id=JAM_USER_ID)
    ctx.send = AsyncMock(return_value=status_msg)

    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.clip_lore_exists = MagicMock(return_value=False)
    mock_db.trivia.is_clip_completed = MagicMock(return_value=True)

    with patch.object(clips_mod, "get_database", return_value=mock_db):
        cog = clips_mod.ClipTriviaCog(mock_bot)
        cog.parser.process_clip = AsyncMock(return_value=True)
        asyncio.run(cog.process_clips_live.callback(cog, ctx, 25))

    cog.parser.process_clip.assert_awaited_once()
    old_msg.add_reaction.assert_not_awaited()
    old_msg.remove_reaction.assert_not_awaited()
