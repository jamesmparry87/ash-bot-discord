"""
Tests for Monday/Friday greeting privacy (no moderation strikes)
and upcoming known events awareness (Christmas, Easter, New Year, Jonesy's birthday).
"""

import asyncio
import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

LIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if LIVE_DIR not in sys.path:
    sys.path.insert(0, LIVE_DIR)

# autopep8: off
from bot import config as bot_config  # noqa: E402
from bot.handlers import ai_handler  # noqa: E402
from bot.utils.time_utils import (  # noqa: E402
    calculate_easter_sunday,
    get_upcoming_events,
    get_upcoming_events_context,
)
# autopep8: on

UK = ZoneInfo("Europe/London")


def test_calculate_easter_sunday_known_years():
    """Easter Sunday matches exact Gregorian calendar dates."""
    assert calculate_easter_sunday(2026).date().isoformat() == "2026-04-05"
    assert calculate_easter_sunday(2027).date().isoformat() == "2027-03-28"
    assert calculate_easter_sunday(2028).date().isoformat() == "2028-04-16"


def test_upcoming_events_detects_christmas_new_year_easter_and_jonesy_birthday():
    """Events within lookahead window are detected accurately, including Dec -> Jan rollover."""
    # Dec 22 -> Christmas (3 days) + New Year's Day (10 days)
    dec_events = get_upcoming_events(datetime(2026, 12, 22, 9, 0, tzinfo=UK), lookahead_days=10)
    names = [e["name"] for e in dec_events]
    assert "Christmas" in names
    assert "New Year's Day" in names

    # Mar 22, 2027 -> Easter (Mar 28, 6 days away)
    easter_events = get_upcoming_events(datetime(2027, 3, 22, 9, 0, tzinfo=UK), lookahead_days=10)
    assert any(e["name"] == "Easter" and e["days_away"] == 6 for e in easter_events)

    # Captain Jonesy's birthday (4 November) detected automatically from config.py
    bday_ctx = get_upcoming_events_context(datetime(2027, 10, 30, 9, 0, tzinfo=UK), lookahead_days=10)
    assert "Captain Jonesy's Birthday" in bday_ctx
    assert "in 5 days" in bday_ctx


def test_friday_and_monday_reports_never_include_strikes_and_include_events():
    """Weekly greetings never leak strike counts and inject upcoming event context."""
    captured_calls = []

    async def _fake_call_ai(prompt, system_instruction=None):
        captured_calls.append((prompt, system_instruction))
        return "Mock briefing text", "success"

    with patch.object(ai_handler, "call_ai_for_generation", new=AsyncMock(side_effect=_fake_call_ai)), \
            patch("bot.utils.time_utils.get_upcoming_events_context", return_value="\n\n=== UPCOMING KNOWN EVENTS ===\n- Christmas (in 3 days)\n"):
        asyncio.run(ai_handler.generate_friday_report({"modules": []}, strikes=42))
        asyncio.run(ai_handler.generate_monday_report({"new_hours": 5}, []))

    assert len(captured_calls) == 2
    friday_prompt, friday_sys = captured_calls[0]
    monday_prompt, monday_sys = captured_calls[1]

    # Neither prompt leaks strike numbers or disciplinary notices
    assert "Total Moderation Strikes" not in friday_prompt
    assert "42" not in friday_prompt
    assert "Operational Recalibration Notice" not in (friday_sys or "")
    assert "NEVER mention moderation strikes" in (friday_sys or "")
    assert "NEVER mention moderation strikes" in (monday_sys or "")

    # Both prompts include the upcoming event context
    assert "UPCOMING KNOWN EVENTS" in friday_prompt
    assert "Christmas" in friday_prompt
    assert "UPCOMING KNOWN EVENTS" in monday_prompt
    assert "Christmas" in monday_prompt
