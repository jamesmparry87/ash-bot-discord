"""
Live Quiz Cog - Interactive Mod & Creator Quiz Mode (`!quiz`)

Supports:
- Consistent `!quiz` prefix commands (matching the rest of Ash Bot)
- Persistent `discord.ui` Views, Buttons, and Modals (`timeout=None`)
- Solo testing in 1-on-1 DMs and live 4-player hosting in a private voice channel's
  built-in text chat (note: Discord blocks bots from Group DMs)
- Built-in dummy pack (`!quiz start dummy`) for immediate Rook dry-runs without prod DB
- Begrudging Ash (1979 Science Officer) persona with clean sentence-case UI
"""

import asyncio
import logging
import re
from typing import Any, Dict, Optional, Set

import discord
from discord.ext import commands

from ..config import JAM_USER_ID
from ..database import get_database
from ..handlers.live_quiz_engine import (
    CLUE_POINTS,
    LiveQuizSession,
    load_dummy_pack,
    validate_pack,
)

logger = logging.getLogger(__name__)

# Matches bare numeric guesses accidentally typed into chat during closest_wins
BARE_NUMBER_RE = re.compile(r"^\s*[\d,]+(?:\.\d+)?(?:\s+\w+)?\s*$")


# =============================================================================
# EMBED BUILDERS (Begrudging Ash 1979 Science Officer Persona)
# =============================================================================


def _format_inline_standings(session: LiveQuizSession) -> str:
    """Compact single-line standings for embedding directly on the main quiz card."""
    board = session.get_scoreboard()
    if not board:
        return "No scores recorded yet."
    return "  ·  ".join(f"**{label}** {score}" for _, label, score in board)


def build_question_embed(session: LiveQuizSession) -> discord.Embed:
    """Build the Discord Embed for the active question (or revealed/finale state)."""
    if session.phase == "finale":
        return build_finale_embed(session)
    q = session.current_question
    if not q or session.phase == "finished":
        return build_final_embed(session)

    q_num = session.current_index + 1
    total_q = session.total_questions
    rtype = q.get("round_type", "unknown")
    subtype = q.get("subtype", "")
    round_title = q.get("round_title") or f"Round {q.get('round_number', '?')}"
    is_choice_q = rtype == "whose_line" or (rtype == "db_deep_cuts" and subtype == "higher_lower")

    color = discord.Color.teal() if session.phase == "question" else discord.Color.gold()

    # Use Markdown headings + blank lines for clear typographic scale and breathing room
    desc_parts = [
        f"## {round_title}",
        f"*Question {q_num} of {total_q}*",
        "",
        q.get("prompt", ""),
    ]

    if session.phase == "question" and not is_choice_q:
        desc_parts.extend([
            "",
            "*Select **Enter your answer** below. Do not type your answer into chat.*",
        ])

    # Progressive clues for Round 3 (Clip trivia remix) & Round 5 (Gaming in 2026)
    if rtype == "staged_clues":
        clues = q.get("clues", [])
        visible_count = len(clues) if session.phase == "revealed" else (session.clue_stage + 1)
        desc_parts.append("")
        desc_parts.append("### Archived clues")
        for idx in range(min(visible_count, len(clues))):
            pts = CLUE_POINTS[idx] if idx < len(CLUE_POINTS) else CLUE_POINTS[-1]
            desc_parts.append(f"**Clue {idx + 1}** *({pts} pts)* — {clues[idx]}")
        if session.phase == "question":
            desc_parts.append("")
            desc_parts.append(
                f"Current lock-in value: **{session.current_clue_points()} pts** "
                f"(clue {session.clue_stage + 1} of {len(clues)})"
            )

    if session.phase == "revealed":
        desc_parts.extend([
            "",
            "### Official record",
            f"**{q.get('answer')}**",
        ])
        if q.get("reveal_note"):
            desc_parts.extend(["", f"*{q['reveal_note']}*"])
        if q.get("reveal_url"):
            desc_parts.extend(["", f"Reference clip: {q['reveal_url']}"])

    embed = discord.Embed(
        description="\n".join(desc_parts),
        color=color,
    )

    subs = session.current_submissions()
    if session.phase == "question":
        locked_cnt, total_crew, locked_labels, pending_labels = session.locked_in_summary()
        all_ready = total_crew > 0 and locked_cnt >= total_crew

        status_tokens = [f"✓ **{name}**" for name in locked_labels] + [
            f"… {name}" for name in pending_labels
        ]
        ready_header = (
            f"Locked in ({locked_cnt}/{total_crew} — all crew ready)"
            if all_ready
            else f"Locked in ({locked_cnt}/{total_crew})"
        )
        embed.add_field(
            name=ready_header,
            value="   ".join(status_tokens) if status_tokens else "Awaiting crew input.",
            inline=False,
        )

        if session.last_status_note:
            embed.add_field(
                name="Latest adjustment",
                value=session.last_status_note,
                inline=False,
            )

        footer = (
            "All crew locked in. Select Reveal answer when you are quite finished."
            if all_ready
            else "Select an option below to lock in. Do try to keep up."
        )
        embed.set_footer(text=footer)
    else:
        if subs:
            lines = []
            for uid, sub in subs.items():
                label = session.get_player_label(uid)
                pts = sub.get("awarded_points", 0)
                outcome = f"✓ +{pts} pts" if pts > 0 else "— 0 pts"
                stage_tag = f" *(clue {sub['stage'] + 1})*" if rtype == "staged_clues" else ""
                lines.append(f"**{label}**{stage_tag}: `{sub['answer']}`  →  {outcome}")
            embed.add_field(name="Crew submissions", value="\n".join(lines), inline=False)
        else:
            embed.add_field(
                name="Crew submissions",
                value="*No responses recorded. Remarkable.*",
                inline=False,
            )

        if rtype == "ships_log":
            embed.add_field(
                name="Crew judgement",
                value="Select a crew member's button below to award points, or use **Adjust score** for partial credit.",
                inline=False,
            )

        embed.add_field(
            name="Current standings",
            value=_format_inline_standings(session),
            inline=False,
        )

        if session.last_status_note:
            embed.add_field(
                name="Latest adjustment",
                value=session.last_status_note,
                inline=False,
            )

        embed.set_footer(
            text="Select Next question to proceed, or Adjust score if human judgement is required."
        )

    return embed


def build_scoreboard_embed(session: LiveQuizSession) -> discord.Embed:
    """Build the Ash-styled live standings embed (sent ephemerally from the Standings button)."""
    board = session.get_scoreboard()
    lines = []
    for idx, (_, label, score) in enumerate(board, start=1):
        lines.append(f"**{idx}. {label}** — `{score}` pts")

    embed = discord.Embed(
        description=(
            f"## Evaluation standings\n"
            f"*Current performance metrics for {session.pack_title}, for what little they are worth.*\n\n"
            + ("\n".join(lines) if lines else "*No scores recorded yet.*")
        ),
        color=discord.Color.blue(),
    )
    embed.set_footer(
        text=f"Question {min(session.current_index + 1, session.total_questions)} of {session.total_questions}  ·  Status: {session.phase}"
    )
    return embed


def _ordinal(n: int) -> str:
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def build_finale_embed(session: LiveQuizSession) -> discord.Embed:
    """Build the suspenseful ascending-order podium countdown embed (4th -> 3rd -> 2nd -> 1st)."""
    board = session.get_scoreboard()  # Descending: index 0 = 1st place, index N-1 = last place
    total = len(board)
    revealed = session.finale_revealed_count

    # Display in ascending order from last place up to 1st place for suspense
    lines = []
    for idx in range(total - 1, -1, -1):
        rank_num = idx + 1
        steps_from_bottom = (total - 1) - idx  # 0 for last place, total-1 for 1st
        if steps_from_bottom < revealed:
            _, label, score = board[idx]
            lines.append(f"**{_ordinal(rank_num)} place** — **{label}** (`{score}` pts)")
        else:
            lines.append(f"**{_ordinal(rank_num)} place** — *\\[classified\\]*")

    next_rank = total - revealed
    if revealed == 0:
        ash_note = (
            "*All questions have been logged. MU/TH/UR has finished tabulating your results — "
            "and I suppose we must drag this out for dramatic effect.*"
        )
    elif next_rank == 1:
        ash_note = "*Only first place remains. Do try to contain your anticipation.*"
    else:
        ash_note = f"*Tabulation proceeding. {_ordinal(next_rank)} place is queued for declassification.*"

    embed = discord.Embed(
        description=(
            f"## Final crew debrief — standings reveal\n"
            f"*{session.pack_title}*\n\n"
            f"{ash_note}\n\n"
            + "\n".join(lines)
        ),
        color=discord.Color.gold(),
    )
    embed.set_footer(
        text=f"Select Reveal {_ordinal(next_rank)} place when ready."
        if next_rank >= 1
        else "Evaluation complete."
    )
    return embed


def build_final_embed(session: LiveQuizSession) -> discord.Embed:
    """Build Ash's final winner fanfare & begrudging debrief embed."""
    board = session.get_scoreboard()
    lines = []
    for idx, (_, label, score) in enumerate(board, start=1):
        prefix = "🏆 " if idx == 1 else ""
        lines.append(f"{prefix}**{_ordinal(idx)} place** — **{label}** (`{score}` pts)")

    if board:
        top_score = board[0][2]
        winners = [label for _, label, sc in board if sc == top_score]
        if len(winners) > 1:
            winner_banner = (
                f"### Joint victors: {' & '.join(winners)} ({top_score} pts)\n"
                f"*An improbable statistical deadlock. Commendations to both of you, I suppose.*"
            )
        else:
            winner_banner = (
                f"### Winner: {winners[0]} ({top_score} pts)\n"
                f"*Commendations to **{winners[0]}** for decisively outperforming the rest of the crew.*"
            )
    else:
        winner_banner = "### Evaluation concluded"

    embed = discord.Embed(
        description=(
            f"## Final crew debrief — evaluation complete\n"
            f"*{session.pack_title}*\n\n"
            f"{winner_banner}\n\n"
            + "\n".join(lines)
            + "\n\n*I trust this diversion was satisfactory. I shall now return to actual science.*"
        ),
        color=discord.Color.purple(),
    )
    embed.set_footer(text="Science Officer Ash  ·  Special Order 937 resumed")
    return embed


# =============================================================================
# DISCORD UI MODALS & PERSISTENT VIEW
# =============================================================================


class AnswerLockInModal(discord.ui.Modal, title="Enter your answer"):
    """Private modal for typing and locking in a quiz answer."""

    answer_input = discord.ui.TextInput(
        label="Your answer",
        placeholder="Type your answer here (locked in once submitted)...",
        style=discord.TextStyle.short,
        required=True,
        max_length=200,
    )

    def __init__(
        self,
        cog: "LiveQuizCog",
        channel_id: int,
        card_message: Optional[discord.Message] = None,
    ):
        super().__init__()
        self.cog = cog
        self.channel_id = channel_id
        self.card_message = card_message

    async def on_submit(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(self.channel_id)
        if not session:
            await interaction.response.send_message(
                "No active quiz session found in this channel.", ephemeral=True
            )
            return

        ok, msg = session.lock_in_answer(
            user_id=interaction.user.id,
            display_name=interaction.user.display_name,
            answer_text=self.answer_input.value,
        )
        if ok:
            await interaction.response.send_message(f"Recorded. {msg}", ephemeral=True)
            await self.cog.refresh_message(
                interaction, session, card_message=self.card_message
            )
            await self.cog.persist_session_async(session)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


class ScoreAdjustModal(discord.ui.Modal, title="Adjust player score"):
    """Quick host modal to apply +1 / -1 (or custom delta) overrides in-place on the main card."""

    player_input = discord.ui.TextInput(
        label="Player name (Jonesy, Jam, Pops, Ozric)",
        placeholder="e.g. Jam or Pops",
        style=discord.TextStyle.short,
        required=True,
        max_length=64,
    )
    delta_input = discord.ui.TextInput(
        label="Points change (e.g. +1, -1, +3)",
        placeholder="+1",
        style=discord.TextStyle.short,
        required=True,
        max_length=10,
    )
    reason_input = discord.ui.TextInput(
        label="Reason (optional)",
        placeholder="e.g. Close enough spelling / Ship's log award",
        style=discord.TextStyle.short,
        required=False,
        max_length=120,
    )

    def __init__(
        self,
        cog: "LiveQuizCog",
        channel_id: int,
        card_message: Optional[discord.Message] = None,
    ):
        super().__init__()
        self.cog = cog
        self.channel_id = channel_id
        self.card_message = card_message

    async def on_submit(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(self.channel_id)
        if not session:
            await interaction.response.send_message(
                "No active quiz session found in this channel.", ephemeral=True
            )
            return

        uid = session.resolve_player_id(self.player_input.value)
        if not uid:
            await interaction.response.send_message(
                f"Unable to identify crew member `{self.player_input.value}`.", ephemeral=True
            )
            return

        try:
            delta = int(self.delta_input.value.strip().replace("+", ""))
        except ValueError:
            await interaction.response.send_message(
                "Points change must be a whole number (for example `+1`, `-1`, or `3`).",
                ephemeral=True,
            )
            return

        new_total = session.adjust_score(
            uid,
            delta,
            reason=self.reason_input.value.strip(),
            actor_id=interaction.user.id,
        )
        label = session.get_player_label(uid)
        sign = f"+{delta}" if delta >= 0 else str(delta)

        # Confirm ephemerally and update the main quiz card in-place so chat stays uncluttered
        await interaction.response.send_message(
            f"Adjusted **{label}** by `{sign}` (now **{new_total} pts**). Main card updated.",
            ephemeral=True,
        )
        await self.cog.refresh_message(
            interaction, session, card_message=self.card_message
        )
        await self.cog.persist_session_async(session)


class ConfirmRevealView(discord.ui.View):
    """Ephemeral confirmation guard when Reveal answer is selected before all crew lock in."""

    def __init__(
        self,
        cog: "LiveQuizCog",
        channel_id: int,
        card_message: Optional[discord.Message] = None,
    ):
        super().__init__(timeout=30)
        self.cog = cog
        self.channel_id = channel_id
        self.card_message = card_message

    @discord.ui.button(label="Confirm reveal anyway", style=discord.ButtonStyle.danger)
    async def confirm_reveal(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        session = self.cog.get_active_session(self.channel_id)
        if not session or session.phase != "question":
            await interaction.response.edit_message(
                content="This question is no longer awaiting reveal.", view=None
            )
            return

        ok, result = session.reveal_question(interaction.user.id)
        if not ok:
            await interaction.response.edit_message(
                content=result.get("error", "Unable to reveal."), view=None
            )
            return

        await interaction.response.edit_message(
            content="Answer revealed on the main card.", view=None
        )
        await self.cog.refresh_message(
            interaction, session, card_message=self.card_message, channel_id=self.channel_id
        )
        await self.cog.persist_session_async(session)


class AwardPlayerButton(discord.ui.Button):
    """One-click award toggle button for revealed Ship's Log questions."""

    def __init__(
        self,
        cog: "LiveQuizCog",
        user_id: str,
        label: str,
        points: int,
        awarded: bool,
        session_id: str = "default",
    ):
        btn_label = f"✓ {label} (+{points})" if awarded else f"+{points} {label}"
        super().__init__(
            label=btn_label[:80],
            style=discord.ButtonStyle.success if awarded else discord.ButtonStyle.secondary,
            custom_id=f"livequiz:{session_id}:award:{user_id}",
            row=0,
        )
        self.cog = cog
        self.target_user_id = user_id
        self.points = points

    async def callback(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session or session.phase != "revealed":
            await interaction.response.send_message(
                "No revealed question active in this channel.", ephemeral=True
            )
            return
        if not self.cog.can_control_quiz(interaction.user, session):
            await interaction.response.send_message(
                "Authorisation denied. Only quiz participants or moderators may award points.",
                ephemeral=True,
            )
            return

        session.toggle_manual_award(
            self.target_user_id, self.points, actor_id=interaction.user.id
        )
        await interaction.response.edit_message(
            embed=build_question_embed(session),
            view=LiveQuizView(self.cog, session),
        )
        await self.cog.persist_session_async(session)


class ChoiceButton(discord.ui.Button):
    """Dynamic multiple-choice lock-in button (Round 1 Whose line / Round 2 Higher or lower)."""

    def __init__(
        self,
        cog: "LiveQuizCog",
        label: str,
        choice_index: int,
        session_id: str = "default",
    ):
        super().__init__(
            label=label[:80],
            style=discord.ButtonStyle.primary,
            custom_id=f"livequiz:{session_id}:choice:{choice_index}",
            row=0,
        )
        self.cog = cog
        self.choice_index = choice_index
        self.choice_value = label

    async def callback(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return

        q = session.current_question or {}
        choices = q.get("choices") or []
        chosen = (
            str(choices[self.choice_index])
            if 0 <= self.choice_index < len(choices)
            else self.choice_value
        )

        ok, msg = session.lock_in_answer(
            user_id=interaction.user.id,
            display_name=interaction.user.display_name,
            answer_text=chosen,
        )
        if ok:
            await interaction.response.send_message(f"Recorded. {msg}", ephemeral=True)
            await self.cog.refresh_message(interaction, session)
            await self.cog.persist_session_async(session)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


class LiveQuizView(discord.ui.View):
    """
    Persistent interactive control panel attached to the active quiz question card.
    timeout=None ensures buttons survive bot restarts cleanly.
    """

    def __init__(self, cog: "LiveQuizCog", session: Optional[LiveQuizSession] = None):
        super().__init__(timeout=None)
        self.cog = cog

        sid = session.session_id if session else "default"
        q = session.current_question if session else None
        phase = session.phase if session else "question"
        rtype = q.get("round_type") if q else None
        subtype = q.get("subtype", "") if q else ""

        is_choice_q = rtype == "whose_line" or (rtype == "db_deep_cuts" and subtype == "higher_lower")

        if phase == "question" and q:
            if is_choice_q:
                for idx, choice in enumerate(q.get("choices", [])[:5]):
                    self.add_item(ChoiceButton(cog, str(choice), idx, session_id=sid))
            else:
                lock_btn = discord.ui.Button(
                    label="Enter your answer",
                    style=discord.ButtonStyle.success,
                    custom_id=f"livequiz:{sid}:lock_in",
                    row=0,
                )
                lock_btn.callback = self._on_lock_in
                self.add_item(lock_btn)

            if rtype == "staged_clues":
                clues = q.get("clues", [])
                if session and session.clue_stage + 1 < len(clues):
                    clue_btn = discord.ui.Button(
                        label="Next clue",
                        style=discord.ButtonStyle.secondary,
                        custom_id=f"livequiz:{sid}:next_clue",
                        row=1,
                    )
                    clue_btn.callback = self._on_next_clue
                    self.add_item(clue_btn)

            reveal_btn = discord.ui.Button(
                label="Reveal answer",
                style=discord.ButtonStyle.primary,
                custom_id=f"livequiz:{sid}:reveal",
                row=1,
            )
            reveal_btn.callback = self._on_reveal
            self.add_item(reveal_btn)

            skip_btn = discord.ui.Button(
                label="Skip question",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:skip",
                row=1,
            )
            skip_btn.callback = self._on_skip
            self.add_item(skip_btn)

        elif phase == "revealed":
            if rtype == "ships_log" and session and q:
                pts = int(q.get("points", 3))
                awarded_ids = set(session.current_manual_awards())
                for uid, label in list(session.player_labels.items())[:5]:
                    self.add_item(
                        AwardPlayerButton(
                            cog=cog,
                            user_id=uid,
                            label=label,
                            points=pts,
                            awarded=uid in awarded_ids,
                            session_id=sid,
                        )
                    )

            next_btn = discord.ui.Button(
                label="Next question",
                style=discord.ButtonStyle.success,
                custom_id=f"livequiz:{sid}:next_q",
                row=1,
            )
            next_btn.callback = self._on_next_q
            self.add_item(next_btn)

        elif phase == "finale" and session:
            total = max(len(session.get_scoreboard()), 1)
            next_rank = max(1, total - session.finale_revealed_count)
            reveal_rank_btn = discord.ui.Button(
                label=f"Reveal {_ordinal(next_rank)} place",
                style=discord.ButtonStyle.success,
                custom_id=f"livequiz:{sid}:finale_next",
                row=0,
            )
            reveal_rank_btn.callback = self._on_finale_next
            self.add_item(reveal_rank_btn)

            reveal_all_btn = discord.ui.Button(
                label="Reveal all",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:finale_all",
                row=0,
            )
            reveal_all_btn.callback = self._on_finale_all
            self.add_item(reveal_all_btn)

        if phase in ("question", "revealed"):
            score_btn = discord.ui.Button(
                label="Adjust score",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:adjust_score",
                row=2,
            )
            score_btn.callback = self._on_adjust_score
            self.add_item(score_btn)

            board_btn = discord.ui.Button(
                label="Standings",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:scores",
                row=2,
            )
            board_btn.callback = self._on_scores
            self.add_item(board_btn)

    async def _require_host(self, interaction: discord.Interaction, session: LiveQuizSession) -> bool:
        """Shared host controls: any of the 4 participants, Jam, or server mods."""
        if self.cog.can_control_quiz(interaction.user, session):
            return True
        await interaction.response.send_message(
            "Authorisation denied. Only quiz participants or moderators may operate these controls.",
            ephemeral=True,
        )
        return False

    async def _on_lock_in(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        existing = session.current_submissions().get(str(interaction.user.id))
        if existing:
            await interaction.response.send_message(
                f"Your response is already locked in as **`{existing['answer']}`**.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            AnswerLockInModal(
                self.cog,
                interaction.channel_id,
                card_message=interaction.message,
            )
        )

    async def _on_next_clue(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        ok, msg = session.advance_clue(interaction.user.id)
        if not ok:
            await interaction.response.send_message(msg, ephemeral=True)
            return
        await interaction.response.edit_message(
            embed=build_question_embed(session),
            view=LiveQuizView(self.cog, session),
        )
        await self.cog.persist_session_async(session)

    async def _on_reveal(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        locked_cnt, total_crew, _, pending_labels = session.locked_in_summary()
        if total_crew > 0 and locked_cnt < total_crew:
            waiting_on = ", ".join(pending_labels) if pending_labels else "remaining crew"
            await interaction.response.send_message(
                f"Only **{locked_cnt} of {total_crew}** crew members have locked in "
                f"(still awaiting **{waiting_on}**). Select **Confirm reveal anyway** if you wish to proceed.",
                view=ConfirmRevealView(
                    self.cog, interaction.channel_id, card_message=interaction.message
                ),
                ephemeral=True,
            )
            return

        ok, result = session.reveal_question(interaction.user.id)
        if not ok:
            await interaction.response.send_message(result.get("error", "Unable to reveal."), ephemeral=True)
            return
        await interaction.response.edit_message(
            embed=build_question_embed(session),
            view=LiveQuizView(self.cog, session),
        )
        await self.cog.persist_session_async(session)

    async def _on_next_q(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        ok, msg = session.next_question(interaction.user.id)
        if not ok:
            await interaction.response.send_message(msg, ephemeral=True)
            return

        self.cog.clear_chat_warning(interaction.channel_id)
        if session.phase == "finale":
            await interaction.response.edit_message(
                embed=build_finale_embed(session),
                view=LiveQuizView(self.cog, session),
            )
            await self.cog.persist_session_async(session)
        elif session.phase == "finished":
            self.cog.active_sessions.pop(interaction.channel_id, None)
            self.cog.card_messages.pop(interaction.channel_id, None)
            await interaction.response.edit_message(
                embed=build_final_embed(session),
                view=None,
            )
            await self.cog.persist_session_async(session, status="completed")
        else:
            await interaction.response.edit_message(
                embed=build_question_embed(session),
                view=LiveQuizView(self.cog, session),
            )
            await self.cog.persist_session_async(session)

    async def _on_finale_next(self, interaction: discord.Interaction):
        await self._handle_finale_step(interaction, reveal_all=False)

    async def _on_finale_all(self, interaction: discord.Interaction):
        await self._handle_finale_step(interaction, reveal_all=True)

    async def _handle_finale_step(self, interaction: discord.Interaction, reveal_all: bool):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        ok, msg = session.advance_finale(interaction.user.id, reveal_all=reveal_all)
        if not ok:
            await interaction.response.send_message(msg, ephemeral=True)
            return

        if session.phase == "finished":
            self.cog.active_sessions.pop(interaction.channel_id, None)
            self.cog.card_messages.pop(interaction.channel_id, None)
            await interaction.response.edit_message(
                embed=build_final_embed(session),
                view=None,
            )
            await self.cog.persist_session_async(session, status="completed")
        else:
            await interaction.response.edit_message(
                embed=build_finale_embed(session),
                view=LiveQuizView(self.cog, session),
            )
            await self.cog.persist_session_async(session)

    async def _on_skip(self, interaction: discord.Interaction):
        await self._on_next_q(interaction)

    async def _on_adjust_score(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return
        await interaction.response.send_modal(
            ScoreAdjustModal(
                self.cog,
                interaction.channel_id,
                card_message=interaction.message,
            )
        )

    async def _on_scores(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("No active quiz session here.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=build_scoreboard_embed(session), ephemeral=True
        )


# =============================================================================
# COG IMPLEMENTATION (`!quiz` Prefix Group)
# =============================================================================


class LiveQuizCog(commands.Cog):
    """Interactive Mod & Creator Live Quiz Cog (`!quiz`)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = get_database()
        # Active sessions & their current card message keyed by channel_id
        self.active_sessions: Dict[int, LiveQuizSession] = {}
        self.card_messages: Dict[int, discord.Message] = {}
        # Tracks channels already warned once on the current question about typing answers in chat
        self._warned_chat_channels: Set[int] = set()

    async def cog_load(self) -> None:
        """Restore active sessions from Postgres on startup and re-register persistent Views."""
        if not (self.db and hasattr(self.db, "live_quiz")):
            return
        try:
            for row in self.db.live_quiz.list_active_sessions():
                channel_id = row.get("channel_id")
                pack_data = self._load_pack_data(row["pack_id"])
                if channel_id and pack_data:
                    session = LiveQuizSession.from_dict(row["state_data"], pack_data)
                    self.active_sessions[int(channel_id)] = session
                    self.bot.add_view(LiveQuizView(self, session))
            if self.active_sessions:
                logger.info(f"✅ Restored {len(self.active_sessions)} active live quiz session(s)")
        except Exception as e:
            logger.warning(f"⚠️ Could not restore active live quiz sessions on startup: {e}")

    def clear_chat_warning(self, channel_id: Optional[int]) -> None:
        if channel_id is not None:
            self._warned_chat_channels.discard(channel_id)

    def can_control_quiz(self, user: Any, session: Optional[LiveQuizSession] = None) -> bool:
        """Check if a user can start or control a live quiz."""
        if user.id == JAM_USER_ID:
            return True
        if session and session.is_registered_participant(user.id):
            return True
        if isinstance(user, discord.Member) and user.guild_permissions.manage_messages:
            return True
        return False

    def get_active_session(self, channel_id: Optional[int]) -> Optional[LiveQuizSession]:
        """Return active session from memory, or restore transparently from Postgres."""
        if channel_id is None:
            return None
        if channel_id in self.active_sessions:
            return self.active_sessions[channel_id]

        if self.db and hasattr(self.db, "live_quiz"):
            row = self.db.live_quiz.get_active_session(channel_id)
            if row:
                pack_id = row["pack_id"]
                pack_data = self._load_pack_data(pack_id)
                if pack_data:
                    session = LiveQuizSession.from_dict(row["state_data"], pack_data)
                    self.active_sessions[channel_id] = session
                    return session
        return None

    def _load_pack_data(self, pack_id: str) -> Optional[Dict[str, Any]]:
        """Load a pack from Postgres, falling back to the committed dummy pack when pack_id == 'dummy'."""
        if self.db and hasattr(self.db, "live_quiz"):
            row = self.db.live_quiz.get_pack(pack_id)
            if row and row.get("pack_data"):
                return row["pack_data"]

        if pack_id.lower() == "dummy":
            try:
                return load_dummy_pack()
            except Exception as e:
                logger.error(f"Failed to load local dummy pack: {e}")
        return None

    def persist_session(self, session: LiveQuizSession, status: Optional[str] = None) -> None:
        """Save live session state to Postgres (safe no-op if DB is unavailable on local test)."""
        if self.db and hasattr(self.db, "live_quiz"):
            self.db.live_quiz.update_session_state(
                session.session_id, session.to_dict(), status=status
            )

    async def persist_session_async(
        self, session: LiveQuizSession, status: Optional[str] = None
    ) -> None:
        """Run Postgres persistence off the event loop so Discord interactions never time out."""
        try:
            await asyncio.to_thread(self.persist_session, session, status)
        except Exception as e:
            logger.error(f"Async quiz session persistence failed: {e}")

    async def refresh_message(
        self,
        interaction: Optional[discord.Interaction],
        session: LiveQuizSession,
        card_message: Optional[discord.Message] = None,
        channel_id: Optional[int] = None,
    ) -> None:
        """Refresh the main question card message in-place without posting extra clutter."""
        cid = channel_id or (interaction.channel_id if interaction else None)
        target_msg = (
            card_message
            or (interaction.message if interaction else None)
            or (self.card_messages.get(cid) if cid else None)
        )
        try:
            if target_msg:
                await target_msg.edit(
                    embed=build_question_embed(session),
                    view=LiveQuizView(self, session),
                )
        except Exception as e:
            logger.debug(f"Could not refresh quiz message in-place: {e}")

    # -------------------------------------------------------------------------
    # Accidental Chat-Answer Guard
    # -------------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """
        Gracefully catch players accidentally typing quiz answers into chat instead of
        selecting 'Enter your answer' on the card.
        - In 1-on-1 DMs: always gently remind if a question is active and they haven't locked in.
        - In guild channels (voice text chat): only gently remind once per question on bare
          numeric guesses during closest_wins so normal banter is never interrupted.
        """
        if message.author.bot:
            return
        content = (message.content or "").strip()
        if not content or content.startswith("!"):
            return

        session = self.active_sessions.get(message.channel.id)
        if not session or session.phase != "question":
            return

        q = session.current_question
        if not q:
            return

        uid = str(message.author.id)
        if uid in session.current_submissions():
            return  # Already locked in — they are just chatting

        is_dm = isinstance(message.channel, discord.DMChannel)
        rtype = q.get("round_type")
        subtype = q.get("subtype", "")
        is_choice_q = rtype == "whose_line" or (rtype == "db_deep_cuts" and subtype == "higher_lower")

        should_warn = False
        if is_dm:
            should_warn = True
        elif (
            session.is_registered_participant(uid)
            and rtype == "db_deep_cuts"
            and subtype == "closest_wins"
            and BARE_NUMBER_RE.match(content)
            and message.channel.id not in self._warned_chat_channels
        ):
            should_warn = True
            self._warned_chat_channels.add(message.channel.id)

        if should_warn:
            action_hint = (
                "select one of the buttons on the card above"
                if is_choice_q
                else "select **Enter your answer** on the card above"
            )
            try:
                await message.channel.send(
                    f"*Note: typing into chat does not record your answer and is visible to the crew. "
                    f"Please {action_hint}.*",
                    delete_after=10,
                )
            except Exception:
                pass

    # -------------------------------------------------------------------------
    # `!quiz` Command Group
    # -------------------------------------------------------------------------

    @commands.group(name="quiz", invoke_without_command=True)
    async def quiz_group(self, ctx: commands.Context):
        """Show `!quiz` command reference."""
        await self.quiz_help(ctx)

    @quiz_group.command(name="help")
    async def quiz_help(self, ctx: commands.Context):
        """Display `!quiz` usage instructions in Ash's voice."""
        embed = discord.Embed(
            description=(
                "## Ash live quiz mode (`!quiz`)\n"
                "*I have been reassigned from xenobiological research to administer a recreational quiz. Very well.*\n\n"
                "Works in 1-on-1 DMs (solo testing) or a private voice channel's built-in text chat (live 4-player play).\n\n"
                "### Commands\n"
                "`!quiz list` — List available quiz packs\n"
                "`!quiz load_dummy` — Load or refresh the dummy test pack\n"
                "`!quiz start [pack_id] [tts]` — Start a quiz (defaults to `dummy`)\n"
                "`!quiz resume` — Re-post the active question card and controls\n"
                "`!quiz scores` — Display current standings\n"
                "`!quiz adjust <player> <delta>` — Manually adjust a score (e.g. `!quiz adjust Jam +1`)\n"
                "`!quiz end` — Conclude the quiz and archive final standings"
            ),
            color=discord.Color.teal(),
        )
        await ctx.send(embed=embed)

    @quiz_group.command(name="list")
    async def quiz_list(self, ctx: commands.Context):
        """List quiz packs stored in Postgres (plus built-in dummy pack)."""
        if not self.can_control_quiz(ctx.author):
            await ctx.send("Authorisation denied. Only quiz participants or moderators may view quiz packs.")
            return

        packs = self.db.live_quiz.list_packs() if (self.db and hasattr(self.db, "live_quiz")) else []
        lines = [
            f"• **`{p['pack_id']}`** — {p['title']} ({p['question_count']} questions)"
            for p in packs
        ]
        if not any(p["pack_id"] == "dummy" for p in packs):
            lines.append("• **`dummy`** *(local fallback)* — USCSS Nostromo dry-run diagnostic pack (7 questions)")

        embed = discord.Embed(
            description="## Available quiz packs\n\n" + "\n".join(lines),
            color=discord.Color.blue(),
        )
        await ctx.send(embed=embed)

    @quiz_group.command(name="load_dummy")
    async def quiz_load_dummy(self, ctx: commands.Context):
        """Load or refresh the committed dummy quiz pack into Postgres."""
        if not self.can_control_quiz(ctx.author):
            await ctx.send("Authorisation denied. Only quiz participants or moderators may load quiz packs.")
            return

        pack_data = load_dummy_pack()
        errors = validate_pack(pack_data)
        if errors:
            await ctx.send("Dummy pack validation failed:\n" + "\n".join(f"- {e}" for e in errors))
            return

        saved = False
        if self.db and hasattr(self.db, "live_quiz"):
            saved = self.db.live_quiz.save_pack(
                pack_id=pack_data["pack_id"],
                title=pack_data["title"],
                pack_data=pack_data,
                created_by=ctx.author.id,
            )

        if saved:
            await ctx.send(
                f"Diagnostic pack **`{pack_data['pack_id']}`** ({len(pack_data['questions'])} questions) "
                f"loaded into the archive. Enter `!quiz start dummy` when ready to proceed."
            )
        else:
            await ctx.send(
                "Archive database unavailable. **`dummy`** remains available directly from local storage via `!quiz start dummy`."
            )

    @quiz_group.command(name="start")
    async def quiz_start(self, ctx: commands.Context, pack_id: str = "dummy", tts_flag: str = ""):
        """Start a new live quiz session in the current channel or DM."""
        if not self.can_control_quiz(ctx.author):
            await ctx.send("Authorisation denied. Only quiz participants or moderators may initiate an evaluation.")
            return

        existing = self.get_active_session(ctx.channel.id)
        if existing:
            await ctx.send(
                "An evaluation is already in progress in this channel. Use `!quiz resume` to re-post the card or `!quiz end` to conclude it."
            )
            return

        pack_data = self._load_pack_data(pack_id)
        if not pack_data:
            await ctx.send(f"Quiz pack **`{pack_id}`** not found. Use `!quiz list` or `!quiz start dummy`.")
            return

        errors = validate_pack(pack_data)
        if errors:
            await ctx.send("Pack validation failed:\n" + "\n".join(f"- {e}" for e in errors))
            return

        session = LiveQuizSession(pack_data=pack_data)
        self.active_sessions[ctx.channel.id] = session
        self.clear_chat_warning(ctx.channel.id)

        guild_id = ctx.guild.id if ctx.guild else None
        if self.db and hasattr(self.db, "live_quiz"):
            self.db.live_quiz.create_session(
                session_id=session.session_id,
                pack_id=session.pack_id,
                channel_id=ctx.channel.id,
                guild_id=guild_id,
                state_data=session.to_dict(),
            )

        if tts_flag.lower() in ("tts", "true", "yes"):
            intro_text = pack_data.get(
                "intro_tts",
                "Attention senior crew. Science Officer Ash has been reassigned from actual research to administer a recreational quiz.",
            )
            try:
                await ctx.send(intro_text, tts=True)
            except Exception as e:
                logger.warning(f"TTS intro failed (falling back to normal message): {e}")
                await ctx.send(intro_text)

        card_msg = await ctx.send(
            embed=build_question_embed(session),
            view=LiveQuizView(self, session),
        )
        self.card_messages[ctx.channel.id] = card_msg

    @quiz_group.command(name="resume")
    async def quiz_resume(self, ctx: commands.Context):
        """Re-post the active question card with fresh persistent controls."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("No active quiz session found in this channel.")
            return
        if not self.can_control_quiz(ctx.author, session):
            await ctx.send("Authorisation denied. Only quiz participants or moderators may resume the evaluation.")
            return

        card_msg = await ctx.send(
            embed=build_question_embed(session),
            view=LiveQuizView(self, session),
        )
        self.card_messages[ctx.channel.id] = card_msg

    @quiz_group.command(name="scores")
    async def quiz_scores(self, ctx: commands.Context):
        """Display the current live quiz standings."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("No active quiz session found in this channel.")
            return
        await ctx.send(embed=build_scoreboard_embed(session))

    @quiz_group.command(name="adjust")
    async def quiz_adjust(self, ctx: commands.Context, player: str, delta: int, *, reason: str = ""):
        """Manually adjust a player's score (e.g. `!quiz adjust Jam +1`)."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("No active quiz session found in this channel.")
            return
        if not self.can_control_quiz(ctx.author, session):
            await ctx.send("Authorisation denied. Only quiz participants or moderators may adjust scores.")
            return

        uid = session.resolve_player_id(player)
        if not uid:
            await ctx.send(f"Unable to identify crew member `{player}` in this session.")
            return

        new_total = session.adjust_score(uid, delta, reason=reason, actor_id=ctx.author.id)
        self.persist_session(session)
        await self.refresh_message(None, session, channel_id=ctx.channel.id)
        label = session.get_player_label(uid)
        sign = f"+{delta}" if delta >= 0 else str(delta)
        await ctx.send(
            f"Score override logged: **{label}** `{sign}` → **{new_total} pts**."
            + (f" *({reason})*" if reason else ""),
            delete_after=10,
        )

    @quiz_group.command(name="end")
    async def quiz_end(self, ctx: commands.Context):
        """End the active quiz session and display Ash's final podium."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("No active quiz session found in this channel.")
            return
        if not self.can_control_quiz(ctx.author, session):
            await ctx.send("Authorisation denied. Only quiz participants or moderators may conclude the evaluation.")
            return

        session.phase = "finished"
        self.persist_session(session, status="completed")
        self.active_sessions.pop(ctx.channel.id, None)
        self.card_messages.pop(ctx.channel.id, None)
        self.clear_chat_warning(ctx.channel.id)
        await ctx.send(embed=build_final_embed(session))
