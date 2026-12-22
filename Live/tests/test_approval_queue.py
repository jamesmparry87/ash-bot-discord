"""
Tests for the approval queue, priority preemption, timeout recovery,
one-at-a-time delivery, and duplicate auto-skip behavior.
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

# Ensure Live/ is on sys.path so `bot.*` imports work regardless of working directory
LIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if LIVE_DIR not in sys.path:
    sys.path.insert(0, LIVE_DIR)

# autopep8: off
from bot.config import JAM_USER_ID  # noqa: E402
from bot.handlers.conversations import announcements as ann  # noqa: E402
from bot.handlers.conversations import core as conv_core  # noqa: E402
from bot.handlers.conversations import trivia_approval as ta  # noqa: E402
# autopep8: on


def _reset_approval_state():
    """Reset all in-memory approval queues, conversations, and recent-processed caches."""
    conv_core.jam_approval_conversations.clear()
    conv_core.weekly_announcement_approvals.clear()
    conv_core.game_review_conversations.clear()
    conv_core.sync_approval_conversations.clear()
    conv_core.jam_approval_queue.clear()
    ta._recent_processed_question_ids.clear()
    ta._recent_processed_question_texts.clear()
    ta.jam_approval_active = False


def _make_mock_bot():
    """Create a mock Discord bot and JAM user whose .send() is an AsyncMock."""
    mock_user = MagicMock()
    mock_user.name = "JAM"
    mock_user.discriminator = "0001"
    mock_user.send = AsyncMock()

    mock_bot = MagicMock()
    mock_bot.user = MagicMock()
    mock_bot.fetch_user = AsyncMock(return_value=mock_user)
    return mock_bot, mock_user


def _make_mock_db(status_by_id=None):
    """Create a lightweight mock DB for approval tests."""
    status_map = dict(status_by_id or {})
    mock_db = MagicMock()
    mock_db.create_approval_session = MagicMock(return_value=101)
    mock_db.complete_approval_session = MagicMock(return_value=True)
    mock_db.cleanup_expired_approval_sessions = MagicMock()
    mock_db.set_config_value = MagicMock()
    mock_db.update_announcement_status = MagicMock()
    mock_db.trivia = MagicMock()

    def _approve(qid):
        status_map[qid] = "available"
        return True

    def _reject(qid):
        status_map[qid] = "rejected"
        return True

    def _get_by_id(qid):
        if qid in status_map:
            return {"id": qid, "status": status_map[qid]}
        return {"id": qid, "status": "pending_approval"}

    mock_db.trivia.approve_trivia_question = MagicMock(side_effect=_approve)
    mock_db.trivia.reject_trivia_question = MagicMock(side_effect=_reject)
    mock_db.get_trivia_question_by_id = MagicMock(side_effect=_get_by_id)
    mock_db.add_trivia_question = MagicMock(return_value=999)
    return mock_db


def _make_dm_message(content: str, user_id: int = JAM_USER_ID):
    msg = MagicMock()
    msg.author = MagicMock()
    msg.author.id = user_id
    msg.content = content
    msg.reply = AsyncMock()
    return msg


def test_only_one_message_sent_at_a_time():
    """Queueing 5 trivia questions and calling process_next_approval sends only 1 DM."""
    _reset_approval_state()
    mock_bot, mock_user = _make_mock_bot()
    mock_db = _make_mock_db()

    with patch.object(ta, "_get_bot_instance", return_value=mock_bot), patch.object(ta, "db", mock_db):
        for i in range(1, 6):
            pos = ta.add_to_approval_queue(
                item_type="trivia_question",
                data={
                    "id": i,
                    "question_text": f"Unique test question number {i}?",
                    "correct_answer": f"Answer {i}",
                    "question_type": "single_answer",
                },
                priority=ta.PRIORITY_TRIVIA_POOL,
                source=f"daily_replenish_{i}",
            )
            assert pos >= 0

        sent = asyncio.run(ta.process_next_approval())
        assert sent is True
        assert mock_user.send.await_count == 1
        assert ta.get_queue_length() == 4
        assert JAM_USER_ID in conv_core.jam_approval_conversations
        assert conv_core.jam_approval_conversations[JAM_USER_ID]["data"]["question_data"]["id"] == 1


def test_approving_question_advances_without_overwriting_next():
    """Approving Q1 must NOT overwrite jam_approval_conversations back to Q1 after Q2 starts."""
    _reset_approval_state()
    mock_bot, mock_user = _make_mock_bot()
    mock_db = _make_mock_db({1: "pending_approval", 2: "pending_approval"})

    with patch.object(ta, "_get_bot_instance", return_value=mock_bot), patch.object(ta, "db", mock_db):
        ta.add_to_approval_queue(
            "trivia_question",
            {"id": 1, "question_text": "First question?", "correct_answer": "One", "question_type": "single_answer"},
            priority=ta.PRIORITY_TRIVIA_POOL,
            source="test",
        )
        ta.add_to_approval_queue(
            "trivia_question",
            {"id": 2, "question_text": "Second question?", "correct_answer": "Two", "question_type": "single_answer"},
            priority=ta.PRIORITY_TRIVIA_POOL,
            source="test",
        )

        asyncio.run(ta.process_next_approval())
        assert conv_core.jam_approval_conversations[JAM_USER_ID]["data"]["question_data"]["id"] == 1

        # JAM replies '1' to approve Q1
        msg = _make_dm_message("1")
        asyncio.run(ta.handle_jam_approval_conversation(msg))

        # Active conversation MUST now be Q2, not Q1!
        assert JAM_USER_ID in conv_core.jam_approval_conversations
        assert conv_core.jam_approval_conversations[JAM_USER_ID]["data"]["question_data"]["id"] == 2
        assert 1 in ta._recent_processed_question_ids
        assert ta.get_queue_length() == 0


def test_higher_priority_preempts_and_resumes_paused_trivia():
    """Friday greeting (priority 8) safely shelves unanswered trivia (priority 3) and resumes it after."""
    _reset_approval_state()
    mock_bot, mock_user = _make_mock_bot()
    mock_db = _make_mock_db({10: "pending_approval"})

    with patch.object(ta, "_get_bot_instance", return_value=mock_bot), \
            patch.object(ta, "db", mock_db), \
            patch.object(ann, "db", mock_db), \
            patch.object(ann, "_get_bot_instance", return_value=mock_bot):

        # 1. Start low-priority trivia question at 08:00
        ta.add_to_approval_queue("trivia_question",
                                 {"id": 10,
                                  "question_text": "Which game took longest?",
                                  "correct_answer": "Elden Ring",
                                  "question_type": "single_answer"},
                                 priority=ta.PRIORITY_TRIVIA_POOL,
                                 source="daily_replenish_1",
                                 )
        asyncio.run(ta.process_next_approval())
        assert JAM_USER_ID in conv_core.jam_approval_conversations

        # 2. Friday greeting arrives at 08:15 (priority 8)
        asyncio.run(ann.start_weekly_announcement_approval(55, "Happy Friday crew!", "friday"))

        # Greeting should now be active, and trivia Q10 safely shelved back in the queue!
        assert JAM_USER_ID in conv_core.weekly_announcement_approvals
        assert JAM_USER_ID not in conv_core.jam_approval_conversations
        assert ta.get_queue_length() == 1
        assert conv_core.jam_approval_queue[0]["data"]["id"] == 10

        # The DM sent for Friday greeting should mention pausing Trivia Question
        sent_text = mock_user.send.call_args_list[-1].args[0]
        assert "Paused Trivia Question" in sent_text

        # 3. JAM cancels the Friday greeting (option 5) -> shelved trivia Q10 must resume automatically!
        cancel_msg = _make_dm_message("5")
        asyncio.run(ann.handle_weekly_announcement_approval(cancel_msg))

        assert JAM_USER_ID not in conv_core.weekly_announcement_approvals
        assert JAM_USER_ID in conv_core.jam_approval_conversations
        assert conv_core.jam_approval_conversations[JAM_USER_ID]["data"]["question_data"]["id"] == 10


def test_timeout_shows_restart_prompt_and_background_sweep_advances_queue():
    """Timed-out trivia shows !approvals prompt, and cleanup_expired_approvals unblocks the queue."""
    _reset_approval_state()
    mock_bot, mock_user = _make_mock_bot()
    mock_db = _make_mock_db({20: "pending_approval", 21: "pending_approval"})

    with patch.object(ta, "_get_bot_instance", return_value=mock_bot), patch.object(ta, "db", mock_db):
        # Put an expired trivia conversation in memory (4 hours old)
        four_hours_ago = datetime.now(ZoneInfo("Europe/London")) - timedelta(hours=4)
        conv_core.jam_approval_conversations[JAM_USER_ID] = {
            "step": "approval",
            "data": {"question_data": {"id": 20, "question_text": "Old Q?"}, "session_id": 500},
            "last_activity": four_hours_ago,
            "initiated_at": four_hours_ago,
        }
        ta.add_to_approval_queue(
            "trivia_question",
            {"id": 21, "question_text": "Next Q?", "correct_answer": "Ans", "question_type": "single_answer"},
            priority=ta.PRIORITY_TRIVIA_POOL,
            source="test",
        )

        # User replies after timeout -> gets clear !approvals restart prompt & stale session cleared
        msg = _make_dm_message("1")
        asyncio.run(ta.handle_jam_approval_conversation(msg))
        assert JAM_USER_ID not in conv_core.jam_approval_conversations
        reply_text = msg.reply.call_args.args[0]
        assert "!approvals" in reply_text

        # Now test background sweep unblocking a queued item
        conv_core.jam_approval_conversations[JAM_USER_ID] = {
            "step": "approval",
            "data": {"question_data": {"id": 20, "question_text": "Old Q?"}, "session_id": 501},
            "last_activity": four_hours_ago,
            "initiated_at": four_hours_ago,
        }
        expired = asyncio.run(ta.cleanup_expired_approvals())
        assert expired == 1
        assert JAM_USER_ID in conv_core.jam_approval_conversations
        assert conv_core.jam_approval_conversations[JAM_USER_ID]["data"]["question_data"]["id"] == 21


def test_duplicate_and_already_processed_questions_are_auto_skipped():
    """Exact duplicates are not queued twice, and already-approved/rejected DB items are auto-skipped."""
    _reset_approval_state()
    mock_bot, mock_user = _make_mock_bot()
    mock_db = _make_mock_db({30: "available", 31: "pending_approval"})

    with patch.object(ta, "_get_bot_instance", return_value=mock_bot), patch.object(ta, "db", mock_db):
        # Q30 is already 'available' in DB -> add_to_approval_queue skips it immediately
        pos_already_done = ta.add_to_approval_queue(
            "trivia_question",
            {"id": 30, "question_text": "Already approved?", "correct_answer": "Yes", "question_type": "single_answer"},
            priority=ta.PRIORITY_TRIVIA_POOL,
            source="test",
        )
        assert pos_already_done == -1

        # Q31 queued once succeeds; second identical enqueue returns -1
        q31 = {"id": 31, "question_text": "Fresh question?", "correct_answer": "Yep", "question_type": "single_answer"}
        assert ta.add_to_approval_queue("trivia_question", q31, priority=ta.PRIORITY_TRIVIA_POOL, source="test") == 0
        assert ta.add_to_approval_queue(
            "trivia_question",
            dict(q31),
            priority=ta.PRIORITY_TRIVIA_POOL,
            source="test") == -1

        # If a previously queued item becomes processed before dispatch, process_next_approval skips it automatically
        conv_core.jam_approval_queue.insert(0, {
            "type": "trivia_question",
            "data": {"id": 30, "question_text": "Already approved?", "correct_answer": "Yes"},
            "priority": ta.PRIORITY_TRIVIA_POOL,
            "added_at": datetime.now(ZoneInfo("Europe/London")),
            "source": "stale_queue_entry",
        })

        sent = asyncio.run(ta.process_next_approval())
        assert sent is True
        assert conv_core.jam_approval_conversations[JAM_USER_ID]["data"]["question_data"]["id"] == 31


def test_database_manager_forwards_question_answer_to_duplicate_check():
    """DatabaseManager.check_question_duplicate must forward question_answer and check_retired."""
    from bot.database.core import DatabaseManager

    mgr = object.__new__(DatabaseManager)
    mgr._trivia = MagicMock()
    mgr._trivia.check_question_duplicate = MagicMock(return_value=None)

    mgr.check_question_duplicate("Test question?", similarity_threshold=0.8, question_answer="Elden Ring")

    mgr._trivia.check_question_duplicate.assert_called_once_with(
        "Test question?",
        similarity_threshold=0.8,
        check_retired=True,
        question_answer="Elden Ring",
    )
