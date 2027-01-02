"""
Live Quiz Engine - Pure Game State & Scoring Logic (Mod & Creator Quiz Mode)

Completely decoupled from discord.py so every round mechanic, scoring rule,
debounce guard, and JSON persistence round-trip is directly unit-testable.
"""

import difflib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from ..utils.text_processing import normalize_trivia_answer
except ImportError:
    from bot.utils.text_processing import normalize_trivia_answer  # type: ignore

# Progressive clue point tiers for Round 3 (Clip Trivia Remix) & Round 5 (Gaming in 2026)
CLUE_POINTS: List[int] = [5, 3, 2, 1]
DEFAULT_DEBOUNCE_SECONDS: float = 2.0

VALID_ROUND_TYPES = {"whose_line", "db_deep_cuts", "staged_clues", "ships_log"}


def get_dummy_pack_path() -> Path:
    """Return path to the committed dummy test pack."""
    return Path(__file__).resolve().parents[2] / "data" / "quiz_dummy_pack.json"


def load_dummy_pack() -> Dict[str, Any]:
    """Load and return the committed spoiler-free dummy quiz pack."""
    path = get_dummy_pack_path()
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def validate_pack(pack_data: Dict[str, Any]) -> List[str]:
    """Validate a quiz pack structure and return a list of error strings (empty = valid)."""
    errors: List[str] = []
    if not isinstance(pack_data, dict):
        return ["Pack must be a JSON object."]

    if not pack_data.get("pack_id"):
        errors.append("Missing required top-level field: pack_id")
    if not pack_data.get("title"):
        errors.append("Missing required top-level field: title")

    questions = pack_data.get("questions")
    if not isinstance(questions, list) or len(questions) == 0:
        errors.append("Pack must contain a non-empty 'questions' list.")
        return errors

    for idx, q in enumerate(questions):
        prefix = f"Question #{idx + 1}"
        if not isinstance(q, dict):
            errors.append(f"{prefix}: must be an object.")
            continue
        rtype = q.get("round_type")
        if rtype not in VALID_ROUND_TYPES:
            errors.append(f"{prefix}: invalid round_type '{rtype}'.")
        if not q.get("prompt"):
            errors.append(f"{prefix}: missing 'prompt'.")
        if "answer" not in q or q["answer"] in (None, ""):
            errors.append(f"{prefix}: missing 'answer'.")
        if rtype == "staged_clues":
            clues = q.get("clues")
            if not isinstance(clues, list) or len(clues) == 0:
                errors.append(f"{prefix}: staged_clues requires a non-empty 'clues' list.")
        if rtype == "whose_line" or (rtype == "db_deep_cuts" and q.get("subtype") == "higher_lower"):
            choices = q.get("choices")
            if not isinstance(choices, list) or len(choices) < 2:
                errors.append(f"{prefix}: requires at least 2 'choices'.")

    return errors


def _parse_number(raw: str) -> Optional[float]:
    """Extract a numeric value from a player's text guess (e.g. '42,500' or '42.5 hrs')."""
    if raw is None:
        return None
    cleaned = str(raw).strip().replace(",", "")
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _is_fuzzy_match(guess: str, acceptable: List[str], threshold: float = 0.82) -> bool:
    """Compare a player's answer against acceptable answers using trivia normalization + fuzzy ratio."""
    norm_guess = normalize_trivia_answer(str(guess or "")).lower().strip()
    if not norm_guess:
        return False

    for target in acceptable:
        norm_target = normalize_trivia_answer(str(target or "")).lower().strip()
        if not norm_target:
            continue
        if norm_guess == norm_target:
            return True
        ratio = difflib.SequenceMatcher(None, norm_guess, norm_target).ratio()
        if ratio >= threshold:
            return True
    return False


class LiveQuizSession:
    """
    Holds the live state of an active Mod & Creator Quiz session.
    Designed to serialize cleanly to/from JSONB in `quiz_live_sessions.state_data`.
    """

    def __init__(
        self,
        pack_data: Dict[str, Any],
        session_id: Optional[str] = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    ):
        self.pack_data: Dict[str, Any] = pack_data
        self.pack_id: str = str(pack_data.get("pack_id", "unknown"))
        self.pack_title: str = str(pack_data.get("title", "Live Quiz"))
        self.session_id: str = session_id or f"quiz_{uuid.uuid4().hex[:10]}"
        self.debounce_seconds: float = debounce_seconds

        # Active pointer & phase
        self.current_index: int = 0
        self.clue_stage: int = 0  # 0-indexed into question['clues'] (0 => 5 pts, 1 => 3, 2 => 2, 3 => 1)
        self.phase: str = "question"  # "question" | "revealed" | "finale" | "finished"
        self.finale_revealed_count: int = 0  # How many ascending ranks (4th -> 1st) have been revealed

        # Participants, aliases & scores
        self.player_labels: Dict[str, str] = {}
        self.player_aliases: Dict[str, List[str]] = {}
        self.scores: Dict[str, int] = {}
        for p in pack_data.get("players", []):
            uid = str(p.get("discord_id", "")).strip()
            label = str(p.get("label", uid)).strip()
            if uid:
                self.player_labels[uid] = label
                self.scores[uid] = 0
                raw_aliases = [str(a).strip().lower() for a in (p.get("aliases") or []) if str(a).strip()]
                if label.lower() not in raw_aliases:
                    raw_aliases.append(label.lower())
                self.player_aliases[uid] = raw_aliases

        # Submissions keyed by str(question_index) -> {user_id_str: {answer, stage, locked_at, awarded_points}}
        self.submissions: Dict[str, Dict[str, Dict[str, Any]]] = {}

        # Audit trail of manual score overrides, per-question one-click awards & latest status note
        self.score_log: List[Dict[str, Any]] = []
        self.manual_awards: Dict[str, List[str]] = {}
        self.last_status_note: str = ""

        # Shared host control debounce guard
        self.last_action_ts: float = 0.0
        self.last_action_by: Optional[str] = None

    # -------------------------------------------------------------------------
    # Properties & helpers
    # -------------------------------------------------------------------------

    @property
    def questions(self) -> List[Dict[str, Any]]:
        return self.pack_data.get("questions", [])

    @property
    def total_questions(self) -> int:
        return len(self.questions)

    @property
    def current_question(self) -> Optional[Dict[str, Any]]:
        if 0 <= self.current_index < len(self.questions):
            return self.questions[self.current_index]
        return None

    def current_clue_points(self) -> int:
        """Return the active point value for the current question/stage."""
        q = self.current_question
        if not q:
            return 0
        if q.get("round_type") == "staged_clues":
            if 0 <= self.clue_stage < len(CLUE_POINTS):
                return CLUE_POINTS[self.clue_stage]
            return CLUE_POINTS[-1]
        return int(q.get("points", 2))

    def get_player_label(self, user_id: Any, fallback: Optional[str] = None) -> str:
        uid = str(user_id)
        if uid in self.player_labels:
            return self.player_labels[uid]
        if fallback:
            self.player_labels[uid] = fallback
            self.scores.setdefault(uid, 0)
            return fallback
        return f"User {uid}"

    def is_registered_participant(self, user_id: Any) -> bool:
        return str(user_id) in self.player_labels

    def current_submissions(self) -> Dict[str, Dict[str, Any]]:
        return self.submissions.setdefault(str(self.current_index), {})

    def locked_in_summary(self) -> Tuple[int, int, List[str], List[str]]:
        """
        Return (locked_count, total_registered, locked_labels, pending_labels)
        so the card clearly shows who has locked in and who we are still waiting on.
        """
        subs = self.current_submissions()
        registered_ids = list(self.player_labels.keys())
        locked_labels: List[str] = []
        pending_labels: List[str] = []

        for uid in registered_ids:
            label = self.player_labels[uid]
            if uid in subs:
                locked_labels.append(label)
            else:
                pending_labels.append(label)

        # Include any ad-hoc participant not pre-listed in pack['players']
        for uid in subs:
            if uid not in self.player_labels:
                locked_labels.append(self.get_player_label(uid))

        total = max(len(registered_ids), len(locked_labels))
        return len(locked_labels), total, locked_labels, pending_labels

    def check_debounce(self, now: Optional[float] = None) -> Tuple[bool, float]:
        """
        Check whether a shared host control action is allowed right now.
        Returns (allowed, remaining_seconds).
        """
        ts = now if now is not None else time.monotonic()
        elapsed = ts - self.last_action_ts
        if self.last_action_ts > 0 and elapsed < self.debounce_seconds:
            return False, round(self.debounce_seconds - elapsed, 2)
        return True, 0.0

    def _record_host_action(self, actor_id: Any, now: Optional[float] = None) -> None:
        self.last_action_ts = now if now is not None else time.monotonic()
        self.last_action_by = str(actor_id)

    # -------------------------------------------------------------------------
    # Player Answer Lock-In
    # -------------------------------------------------------------------------

    def lock_in_answer(
        self,
        user_id: Any,
        display_name: str,
        answer_text: str,
        now: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """
        Lock in a player's answer for the current question.
        Once locked in, a player cannot overwrite their answer for this question.
        """
        if self.phase != "question":
            return False, "This question is already revealed or finished — locking in is closed."

        q = self.current_question
        if not q:
            return False, "No active question."

        cleaned = (answer_text or "").strip()
        if not cleaned:
            return False, "Answer cannot be empty."

        uid = str(user_id)
        label = self.get_player_label(uid, fallback=display_name)
        self.scores.setdefault(uid, 0)

        q_subs = self.current_submissions()
        if uid in q_subs:
            prev = q_subs[uid]
            return (
                False,
                f"You already locked in **`{prev['answer']}`** for this question.",
            )

        stage = self.clue_stage if q.get("round_type") == "staged_clues" else 0
        potential_pts = self.current_clue_points()
        q_subs[uid] = {
            "answer": cleaned,
            "stage": stage,
            "potential_points": potential_pts,
            "locked_at": now if now is not None else time.time(),
            "awarded_points": 0,
            "auto_correct": False,
        }

        if q.get("round_type") == "staged_clues":
            return (
                True,
                f"Locked in for **{label}** at Clue {stage + 1} (**{potential_pts} pts**): `{cleaned}`",
            )
        return True, f"Locked in for **{label}**: `{cleaned}`"

    # -------------------------------------------------------------------------
    # Shared Host Controls (with 2-Second Debounce Guard)
    # -------------------------------------------------------------------------

    def advance_clue(self, actor_id: Any, now: Optional[float] = None) -> Tuple[bool, str]:
        """Advance to the next progressive clue (for staged_clues questions)."""
        allowed, rem = self.check_debounce(now)
        if not allowed:
            return False, f"Control locked for {rem:.1f}s to prevent double-clicks."

        q = self.current_question
        if not q or self.phase != "question":
            return False, "Cannot advance clues right now."

        if q.get("round_type") != "staged_clues":
            return False, "This question does not use progressive clues."

        clues = q.get("clues", [])
        if self.clue_stage + 1 >= len(clues):
            return False, "All clues are already revealed — click **Reveal** when ready."

        self.clue_stage += 1
        self._record_host_action(actor_id, now)
        pts = self.current_clue_points()
        return True, f"Clue {self.clue_stage + 1} of {len(clues)} revealed (now worth **{pts} pts**)."

    def reveal_question(self, actor_id: Any, now: Optional[float] = None) -> Tuple[bool, Dict[str, Any]]:
        """
        Reveal the current question's answer and run automatic scoring where applicable.
        Returns (ok, summary_dict).
        """
        allowed, rem = self.check_debounce(now)
        if not allowed:
            return False, {"error": f"Control locked for {rem:.1f}s to prevent double-clicks."}

        q = self.current_question
        if not q:
            return False, {"error": "No active question."}
        if self.phase != "question":
            return False, {"error": "This question has already been revealed."}

        self.phase = "revealed"
        self._record_host_action(actor_id, now)

        rtype = q.get("round_type")
        subtype = q.get("subtype", "")
        q_subs = self.current_submissions()
        results: List[Dict[str, Any]] = []

        if rtype == "db_deep_cuts" and subtype == "closest_wins":
            target_num = _parse_number(str(q.get("answer")))
            pts = int(q.get("points", 3))
            diffs: Dict[str, float] = {}
            for uid, sub in q_subs.items():
                guess_num = _parse_number(sub["answer"])
                if guess_num is not None and target_num is not None:
                    diffs[uid] = abs(guess_num - target_num)

            min_diff = min(diffs.values()) if diffs else None
            for uid, sub in q_subs.items():
                won = min_diff is not None and uid in diffs and diffs[uid] == min_diff
                awarded = pts if won else 0
                sub["auto_correct"] = won
                sub["awarded_points"] = awarded
                if awarded:
                    self.scores[uid] = self.scores.get(uid, 0) + awarded
                results.append({
                    "user_id": uid,
                    "label": self.get_player_label(uid),
                    "answer": sub["answer"],
                    "stage": sub.get("stage", 0),
                    "awarded_points": awarded,
                    "auto_correct": won,
                })

        elif rtype == "ships_log":
            # Free-text incident translations are discussed & awarded by the crew via Adjust Score
            for uid, sub in q_subs.items():
                sub["auto_correct"] = False
                sub["awarded_points"] = 0
                results.append({
                    "user_id": uid,
                    "label": self.get_player_label(uid),
                    "answer": sub["answer"],
                    "stage": sub.get("stage", 0),
                    "awarded_points": 0,
                    "auto_correct": False,
                })

        else:
            # whose_line, db_deep_cuts (higher_lower / chronology), and staged_clues
            acceptable = list(q.get("acceptable_answers") or [])
            if q.get("answer") is not None:
                acceptable.insert(0, str(q["answer"]))

            for uid, sub in q_subs.items():
                is_exact_choice = (
                    rtype == "whose_line" or
                    (rtype == "db_deep_cuts" and subtype == "higher_lower")
                )
                if is_exact_choice:
                    correct = str(sub["answer"]).strip().lower() == str(q["answer"]).strip().lower()
                else:
                    correct = _is_fuzzy_match(sub["answer"], acceptable)

                awarded = int(sub.get("potential_points", q.get("points", 2))) if correct else 0
                sub["auto_correct"] = correct
                sub["awarded_points"] = awarded
                if awarded:
                    self.scores[uid] = self.scores.get(uid, 0) + awarded
                results.append({
                    "user_id": uid,
                    "label": self.get_player_label(uid),
                    "answer": sub["answer"],
                    "stage": sub.get("stage", 0),
                    "awarded_points": awarded,
                    "auto_correct": correct,
                })

        return True, {
            "question_id": q.get("id"),
            "answer": q.get("answer"),
            "reveal_note": q.get("reveal_note", ""),
            "reveal_url": q.get("reveal_url", ""),
            "results": results,
            "manual_scoring_hint": rtype == "ships_log",
        }

    def next_question(self, actor_id: Any, now: Optional[float] = None) -> Tuple[bool, str]:
        """Move to the next question (or finish the quiz if on the final question)."""
        allowed, rem = self.check_debounce(now)
        if not allowed:
            return False, f"Control locked for {rem:.1f}s to prevent double-clicks."

        if self.phase in ("finale", "finished"):
            return False, "All questions are already complete."

        self._record_host_action(actor_id, now)
        if self.current_index + 1 >= self.total_questions:
            self.phase = "finale"
            self.finale_revealed_count = 0
            self.last_status_note = ""
            return True, "All questions complete. Entering staged finale countdown."

        self.current_index += 1
        self.clue_stage = 0
        self.phase = "question"
        self.last_status_note = ""
        return True, f"Advanced to question {self.current_index + 1} of {self.total_questions}."

    def advance_finale(self, actor_id: Any, now: Optional[float] = None, reveal_all: bool = False) -> Tuple[bool, str]:
        """Reveal the next rank in ascending order (4th -> 3rd -> 2nd -> 1st) during the finale."""
        allowed, rem = self.check_debounce(now)
        if not allowed:
            return False, f"Control locked for {rem:.1f}s to prevent double-clicks."

        if self.phase != "finale":
            return False, "Finale countdown is not active."

        self._record_host_action(actor_id, now)
        total_players = max(len(self.get_scoreboard()), 1)

        if reveal_all:
            self.finale_revealed_count = total_players
            self.phase = "finished"
            return True, "Final standings revealed."

        self.finale_revealed_count += 1
        if self.finale_revealed_count >= total_players:
            self.finale_revealed_count = total_players
            self.phase = "finished"
            return True, "First place revealed. Evaluation complete."

        remaining = total_players - self.finale_revealed_count
        return True, f"Revealed rank {remaining + 1}. {remaining} remaining."

    def skip_question(self, actor_id: Any, now: Optional[float] = None) -> Tuple[bool, str]:
        """Skip the current question without awarding points."""
        return self.next_question(actor_id, now)

    def adjust_score(
        self,
        user_id: Any,
        delta: int,
        reason: str = "",
        actor_id: Optional[Any] = None,
    ) -> int:
        """Manually adjust a player's score (+1, -1, etc.) and log the change."""
        uid = str(user_id)
        self.scores[uid] = self.scores.get(uid, 0) + int(delta)
        label = self.get_player_label(uid)
        sign = f"+{int(delta)}" if int(delta) >= 0 else str(int(delta))
        note = f"Score override: {label} {sign} (now {self.scores[uid]} pts)"
        if reason:
            note += f" — {reason}"
        self.last_status_note = note
        self.score_log.append({
            "user_id": uid,
            "delta": int(delta),
            "reason": reason,
            "actor_id": str(actor_id) if actor_id is not None else None,
            "question_index": self.current_index,
            "ts": time.time(),
        })
        return self.scores[uid]

    def current_manual_awards(self) -> List[str]:
        """Return list of user_ids awarded via one-click buttons on the current question."""
        return self.manual_awards.setdefault(str(self.current_index), [])

    def toggle_manual_award(
        self,
        user_id: Any,
        points: int,
        actor_id: Optional[Any] = None,
    ) -> Tuple[bool, int]:
        """
        Toggle a one-click full-points award for a player on the current question.
        Returns (is_now_awarded, new_total_score).
        """
        uid = str(user_id)
        awarded_list = self.current_manual_awards()
        subs = self.current_submissions()
        pts = int(points)

        if uid in awarded_list:
            awarded_list.remove(uid)
            new_total = self.adjust_score(
                uid, -pts, reason="Award removed", actor_id=actor_id
            )
            if uid in subs:
                subs[uid]["awarded_points"] = max(0, int(subs[uid].get("awarded_points", 0)) - pts)
            return False, new_total

        awarded_list.append(uid)
        new_total = self.adjust_score(
            uid, pts, reason="Decrypted ship's log award", actor_id=actor_id
        )
        if uid in subs:
            subs[uid]["awarded_points"] = int(subs[uid].get("awarded_points", 0)) + pts
        return True, new_total

    def resolve_player_id(self, query: str) -> Optional[str]:
        """Resolve a player name, alias (e.g. 'James' -> 'Jam'), mention (<@123>), or raw ID."""
        cleaned = (query or "").strip()
        mention_match = re.match(r"^<@!?(\d+)>$", cleaned)
        if mention_match:
            return mention_match.group(1)

        if cleaned.isdigit():
            return cleaned

        q_lower = cleaned.lower()
        # 1. Exact label or alias match first
        for uid, label in self.player_labels.items():
            if label.lower() == q_lower or q_lower in self.player_aliases.get(uid, []):
                return uid
        # 2. Partial substring match on label or aliases
        for uid, label in self.player_labels.items():
            if q_lower in label.lower() or any(q_lower in a for a in self.player_aliases.get(uid, [])):
                return uid
        return None

    def get_scoreboard(self) -> List[Tuple[str, str, int]]:
        """Return list of (user_id, label, score) sorted descending by score."""
        all_ids = set(self.player_labels.keys()) | set(self.scores.keys())
        board = [
            (uid, self.get_player_label(uid), self.scores.get(uid, 0))
            for uid in all_ids
        ]
        board.sort(key=lambda item: (-item[2], item[1].lower()))
        return board

    # -------------------------------------------------------------------------
    # Persistence (JSONB Serialization)
    # -------------------------------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        """Serialize live state to a JSON-safe dict for Postgres JSONB."""
        return {
            "session_id": self.session_id,
            "pack_id": self.pack_id,
            "pack_title": self.pack_title,
            "current_index": self.current_index,
            "clue_stage": self.clue_stage,
            "phase": self.phase,
            "finale_revealed_count": self.finale_revealed_count,
            "player_labels": dict(self.player_labels),
            "scores": dict(self.scores),
            "submissions": self.submissions,
            "score_log": self.score_log,
            "manual_awards": self.manual_awards,
            "last_status_note": self.last_status_note,
        }

    @classmethod
    def from_dict(
        cls,
        state_data: Dict[str, Any],
        pack_data: Dict[str, Any],
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    ) -> "LiveQuizSession":
        """Restore a LiveQuizSession from Postgres JSONB state_data + pack_data."""
        session = cls(
            pack_data=pack_data,
            session_id=state_data.get("session_id"),
            debounce_seconds=debounce_seconds,
        )
        session.current_index = int(state_data.get("current_index", 0))
        session.clue_stage = int(state_data.get("clue_stage", 0))
        session.phase = str(state_data.get("phase", "question"))
        session.finale_revealed_count = int(state_data.get("finale_revealed_count", 0))
        session.player_labels.update(state_data.get("player_labels") or {})
        session.scores.update({str(k): int(v) for k, v in (state_data.get("scores") or {}).items()})
        session.submissions = dict(state_data.get("submissions") or {})
        session.score_log = list(state_data.get("score_log") or [])
        session.manual_awards = dict(state_data.get("manual_awards") or {})
        session.last_status_note = str(state_data.get("last_status_note") or "")
        return session
