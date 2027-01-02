"""
Unit tests for the Mod & Creator Live Quiz Mode (Phase 3):
- Dummy pack schema validation
- LiveQuizSession engine across all 5 round types
- Progressive 5/3/2/1 clue lock-in & fuzzy answer matching
- Closest-wins numeric evaluation
- 2-second shared host control debounce guard
- JSONB persistence round-trip
- LiveQuizDatabase mocked Postgres CRUD
- Discord Embed builders smoke test
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Ensure Live/ is on sys.path when pytest runs from the repo root
LIVE_DIR = Path(__file__).resolve().parents[1]
if str(LIVE_DIR) not in sys.path:
    sys.path.insert(0, str(LIVE_DIR))

from bot.commands.live_quiz import (
    build_final_embed,
    build_finale_embed,
    build_question_embed,
    build_scoreboard_embed,
)
from bot.database.live_quiz import LiveQuizDatabase
from bot.handlers.live_quiz_engine import (
    CLUE_POINTS,
    LiveQuizSession,
    load_dummy_pack,
    validate_pack,
)


def test_dummy_pack_loads_and_validates():
    pack = load_dummy_pack()
    errors = validate_pack(pack)
    assert errors == [], f"Unexpected dummy pack validation errors: {errors}"
    assert pack["pack_id"] == "dummy"
    assert len(pack["questions"]) == 7
    round_types = {q["round_type"] for q in pack["questions"]}
    assert round_types == {"whose_line", "db_deep_cuts", "staged_clues", "ships_log"}


def test_validate_pack_catches_invalid_structures():
    assert validate_pack({}) != []
    bad_pack = {
        "pack_id": "bad",
        "title": "Bad Pack",
        "questions": [
            {"round_type": "invalid_type", "prompt": "Hi", "answer": "A"},
            {"round_type": "staged_clues", "prompt": "Missing clues", "answer": "B"},
            {"round_type": "whose_line", "prompt": "Too few choices", "choices": ["OnlyOne"], "answer": "OnlyOne"},
        ],
    }
    errors = validate_pack(bad_pack)
    assert len(errors) == 3


def test_round1_whose_line_lockin_and_scoring():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=2.0)

    # Question 0 is Round 1: Whose Line (answer: "Pops", 2 pts)
    ok, msg = session.lock_in_answer("337833732901961729", "Jam", "Pops", now=100.0)
    assert ok is True
    assert "Jam" in msg

    # Crew readiness summary should show 1/4 locked in
    locked_cnt, total_crew, locked_labels, pending_labels = session.locked_in_summary()
    assert locked_cnt == 1
    assert total_crew == 4
    assert locked_labels == ["Jam"]
    assert "Jonesy" in pending_labels

    # Duplicate lock-in should be rejected
    ok2, msg2 = session.lock_in_answer("337833732901961729", "Jam", "Ozric", now=101.0)
    assert ok2 is False
    assert "already locked in" in msg2

    # Another player guesses wrong
    ok3, _ = session.lock_in_answer("154550873790349312", "Ozric", "Jonesy", now=102.0)
    assert ok3 is True

    # Reveal and verify scores
    ok_rev, summary = session.reveal_question("337833732901961729", now=110.0)
    assert ok_rev is True
    assert summary["answer"] == "Pops"
    assert session.scores["337833732901961729"] == 2
    assert session.scores["154550873790349312"] == 0


def test_round2_closest_wins_numeric_evaluation():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=0.0)
    # Jump to Question 2: Closest Wins (answer: 420, 3 pts)
    session.current_index = 2

    session.lock_in_answer("651329927895056384", "Jonesy", "400 mugs")
    session.lock_in_answer("337833732901961729", "James", "415")
    session.lock_in_answer("371536135580549122", "Pops", "9,000")

    ok, summary = session.reveal_question("337833732901961729")
    assert ok is True
    assert session.scores["337833732901961729"] == 3  # Closest (diff=5)
    assert session.scores["651329927895056384"] == 0
    assert session.scores["371536135580549122"] == 0


def test_staged_clues_progressive_points_and_fuzzy_matching():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=0.0)
    # Question 3: staged_clues (answer: "Astro Chef", clues: 4 => 5/3/2/1 pts)
    session.current_index = 3
    assert session.current_clue_points() == CLUE_POINTS[0] == 5

    # Jonesy locks in at Clue 1 (5 pts) with slight casing/spacing variation
    ok, _ = session.lock_in_answer("651329927895056384", "Jonesy", "astrochef!")
    assert ok is True

    # Advance to Clue 2 (3 pts)
    ok_c, _ = session.advance_clue("337833732901961729")
    assert ok_c is True
    assert session.clue_stage == 1
    assert session.current_clue_points() == 3

    # Pops locks in at Clue 2 (3 pts) with correct answer
    session.lock_in_answer("371536135580549122", "Pops", "Astro Chef")

    # Advance to Clue 3 (2 pts) — James guesses wrong
    session.advance_clue("337833732901961729")
    session.lock_in_answer("337833732901961729", "James", "Wrong Game")

    ok_rev, summary = session.reveal_question("337833732901961729")
    assert ok_rev is True
    assert summary["reveal_url"] == "https://www.twitch.tv/jonesyspacecat"
    assert session.scores["651329927895056384"] == 5
    assert session.scores["371536135580549122"] == 3
    assert session.scores["337833732901961729"] == 0


def test_round4_ships_log_manual_scoring_and_adjust():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=0.0)
    # Question 5: ships_log
    session.current_index = 5

    session.lock_in_answer("154550873790349312", "Ozric", "Cat walked on keyboard")
    ok, summary = session.reveal_question("337833732901961729")
    assert ok is True
    assert summary["manual_scoring_hint"] is True
    assert session.scores["154550873790349312"] == 0

    uid = session.resolve_player_id("Ozric")
    assert uid == "154550873790349312"
    # Alias lookup: "James" should resolve to Jam's Discord ID and display "Jam"
    jam_uid = session.resolve_player_id("James")
    assert jam_uid == "337833732901961729"
    assert session.get_player_label(jam_uid) == "Jam"

    new_score = session.adjust_score(uid, 3, reason="Nailed it", actor_id="337833732901961729")
    assert new_score == 3
    assert "Ozric +3" in session.last_status_note
    assert len(session.score_log) == 1

    # One-click award toggle (award + undo)
    awarded, jam_score = session.toggle_manual_award(jam_uid, 3, actor_id="337833732901961729")
    assert awarded is True
    assert jam_score == 3
    assert jam_uid in session.current_manual_awards()

    awarded2, jam_score2 = session.toggle_manual_award(jam_uid, 3, actor_id="337833732901961729")
    assert awarded2 is False
    assert jam_score2 == 0
    assert jam_uid not in session.current_manual_awards()


def test_debounce_blocks_rapid_double_clicks():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=2.0)
    session.current_index = 3  # staged_clues

    ok1, _ = session.advance_clue("337833732901961729", now=1000.0)
    assert ok1 is True

    # Another player clicks 0.5s later -> blocked by 2s debounce
    ok2, msg2 = session.advance_clue("371536135580549122", now=1000.5)
    assert ok2 is False
    assert "Control locked" in msg2

    # 2.1s later -> allowed
    ok3, _ = session.advance_clue("371536135580549122", now=1002.1)
    assert ok3 is True


def test_session_json_roundtrip_for_restart_recovery():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=0.0)
    session.lock_in_answer("337833732901961729", "James", "Pops")
    session.reveal_question("337833732901961729")
    session.next_question("337833732901961729")

    serialized = json.dumps(session.to_dict())
    restored = LiveQuizSession.from_dict(json.loads(serialized), pack)

    assert restored.session_id == session.session_id
    assert restored.current_index == 1
    assert restored.phase == "question"
    assert restored.scores["337833732901961729"] == 2
    assert "0" in restored.submissions


def test_embed_builders_smoke():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=0.0)

    q_embed = build_question_embed(session)
    assert "Round 1" in (q_embed.description or "")
    assert any("Locked in (0/4)" in f.name for f in q_embed.fields)

    session.lock_in_answer("337833732901961729", "Jam", "Pops")
    session.reveal_question("337833732901961729")
    rev_embed = build_question_embed(session)
    assert "Official record" in (rev_embed.description or "")
    assert any("Current standings" in f.name for f in rev_embed.fields)

    sb_embed = build_scoreboard_embed(session)
    assert "Jam" in (sb_embed.description or "")

    fin_embed = build_final_embed(session)
    assert "evaluation complete" in (fin_embed.description or "").lower()


def test_staged_finale_ascending_countdown():
    pack = load_dummy_pack()
    session = LiveQuizSession(pack, debounce_seconds=0.0)
    session.scores = {
        "651329927895056384": 12,  # Jonesy (1st)
        "337833732901961729": 9,   # Jam (2nd)
        "154550873790349312": 6,   # Ozric (3rd)
        "371536135580549122": 3,   # Pops (4th)
    }
    session.current_index = session.total_questions - 1

    ok, _ = session.next_question("337833732901961729")
    assert ok is True
    assert session.phase == "finale"
    assert session.finale_revealed_count == 0

    e0 = build_finale_embed(session)
    assert "classified" in (e0.description or "")
    assert "Jonesy" not in (e0.description or "")

    # Reveal 4th (Pops), 3rd (Ozric), 2nd (Jam), then 1st (Jonesy -> finished)
    session.advance_finale("337833732901961729")
    e1 = build_finale_embed(session)
    assert "Pops" in (e1.description or "")
    assert "Jonesy" not in (e1.description or "")

    session.advance_finale("337833732901961729")
    session.advance_finale("337833732901961729")
    assert session.phase == "finale"

    session.advance_finale("337833732901961729")
    assert session.phase == "finished"
    final_e = build_final_embed(session)
    assert "Winner: Jonesy" in (final_e.description or "")


def test_live_quiz_database_crud_with_mocked_postgres():
    mock_db = MagicMock()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    mock_db.get_connection.return_value = mock_conn

    lq_db = LiveQuizDatabase(mock_db)
    pack = load_dummy_pack()

    # save_pack
    assert lq_db.save_pack("dummy", pack["title"], pack, created_by=337833732901961729) is True
    assert mock_conn.commit.called

    # get_pack
    mock_cur.fetchone.return_value = {
        "pack_id": "dummy",
        "title": pack["title"],
        "pack_data": pack,
        "created_by": 337833732901961729,
        "created_at": None,
        "updated_at": None,
    }
    fetched = lq_db.get_pack("dummy")
    assert fetched is not None
    assert fetched["pack_id"] == "dummy"

    # create_session & update_session_state
    session = LiveQuizSession(pack)
    assert lq_db.create_session(session.session_id, "dummy", 12345, 869525857562161182, session.to_dict()) is True
    mock_cur.rowcount = 1
    assert lq_db.update_session_state(session.session_id, session.to_dict(), status="completed") is True
