"""
Live Quiz Cog - Interactive Mod & Creator Quiz Mode (`!quiz`)

Supports:
- Consistent `!quiz` prefix commands (matching the rest of Ash Bot)
- Persistent `discord.ui` Views, Buttons, and Modals (`timeout=None`)
- Solo testing in 1-on-1 DMs and live 4-player hosting in a private voice channel's
  built-in text chat (note: Discord blocks bots from Group DMs)
- Built-in dummy pack (`!quiz start dummy`) for immediate Rook dry-runs without prod DB
"""

import logging
from typing import Any, Dict, Optional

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


# =============================================================================
# EMBED BUILDERS (Ash 1979 Science Officer Persona)
# =============================================================================


def build_question_embed(session: LiveQuizSession) -> discord.Embed:
    """Build the Discord Embed for the active question (or revealed state)."""
    q = session.current_question
    if not q or session.phase == "finished":
        return build_final_embed(session)

    q_num = session.current_index + 1
    total_q = session.total_questions
    rtype = q.get("round_type", "unknown")
    round_title = q.get("round_title") or f"Round {q.get('round_number', '?')}"

    color = discord.Color.teal() if session.phase == "question" else discord.Color.gold()
    embed = discord.Embed(
        title=f"🧬 {round_title} — Question {q_num}/{total_q}",
        description=q.get("prompt", ""),
        color=color,
    )

    # Progressive clues for Round 3 (Clip Trivia Remix) & Round 5 (Gaming in 2026)
    if rtype == "staged_clues":
        clues = q.get("clues", [])
        visible_count = len(clues) if session.phase == "revealed" else (session.clue_stage + 1)
        clue_lines = []
        for idx in range(min(visible_count, len(clues))):
            pts = CLUE_POINTS[idx] if idx < len(CLUE_POINTS) else CLUE_POINTS[-1]
            clue_lines.append(f"**Clue {idx + 1} ({pts} pts):** {clues[idx]}")
        embed.add_field(
            name="📋 Archived Clues",
            value="\n".join(clue_lines) if clue_lines else "*No clues loaded.*",
            inline=False,
        )
        if session.phase == "question":
            embed.add_field(
                name="⚡ Current Lock-In Value",
                value=f"**{session.current_clue_points()} pts** (Clue {session.clue_stage + 1}/{len(clues)})",
                inline=True,
            )

    # Show who has locked in (without spoiling their answers!) during question phase
    subs = session.current_submissions()
    if session.phase == "question":
        if subs:
            locked_names = [
                f"✅ {session.get_player_label(uid)}"
                + (f" *(Clue {sub['stage'] + 1})*" if rtype == "staged_clues" else "")
                for uid, sub in subs.items()
            ]
            lock_text = "\n".join(locked_names)
        else:
            lock_text = "*Awaiting crew lock-ins...*"
        embed.add_field(name="🔒 Locked In", value=lock_text, inline=True)
        embed.set_footer(text=f"Ash Quiz Engine • Pack: {session.pack_id} • Lock in before Reveal")
    else:
        # Revealed phase: show answer, note, clip URL, and all player submissions
        embed.add_field(
            name="🎯 Official Record",
            value=f"**{q.get('answer')}**",
            inline=False,
        )
        if q.get("reveal_note"):
            embed.add_field(name="📎 Science Officer Note", value=q["reveal_note"], inline=False)
        if q.get("reveal_url"):
            embed.add_field(name="🎬 Reference Clip", value=q["reveal_url"], inline=False)

        if subs:
            lines = []
            for uid, sub in subs.items():
                label = session.get_player_label(uid)
                pts = sub.get("awarded_points", 0)
                badge = f"✅ +{pts}" if pts > 0 else "❌ 0"
                stage_tag = f" [Clue {sub['stage'] + 1}]" if rtype == "staged_clues" else ""
                lines.append(f"**{label}**{stage_tag}: `{sub['answer']}` → {badge}")
            embed.add_field(name="📊 Crew Submissions", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="📊 Crew Submissions", value="*No answers locked in.*", inline=False)

        if rtype == "ships_log":
            embed.add_field(
                name="⚖️ Crew Judging",
                value="Use **Adjust Score** below to award points to accurate translations.",
                inline=False,
            )

        embed.set_footer(text="Click Next Question when ready, or Adjust Score to override.")

    return embed


def build_scoreboard_embed(session: LiveQuizSession) -> discord.Embed:
    """Build the Ash-styled live scoreboard embed."""
    board = session.get_scoreboard()
    medals = ["🥇", "🥈", "🥉", "4️⃣"]
    lines = []
    for idx, (_, label, score) in enumerate(board):
        prefix = medals[idx] if idx < len(medals) else f"{idx + 1}."
        lines.append(f"{prefix} **{label}** — `{score}` pts")

    embed = discord.Embed(
        title=f"📊 Evaluation Telemetry — {session.pack_title}",
        description="\n".join(lines) if lines else "*No scores recorded yet.*",
        color=discord.Color.blue(),
    )
    embed.set_footer(
        text=f"Question {min(session.current_index + 1, session.total_questions)}/{session.total_questions} • Status: {session.phase}"
    )
    return embed


def build_final_embed(session: LiveQuizSession) -> discord.Embed:
    """Build Ash's final debrief & podium embed."""
    board = session.get_scoreboard()
    medals = ["🥇", "🥈", "🥉", "4️⃣"]
    lines = []
    for idx, (_, label, score) in enumerate(board):
        prefix = medals[idx] if idx < len(medals) else f"{idx + 1}."
        lines.append(f"{prefix} **{label}** — `{score}` pts")

    winner_line = (
        f"Commendations to **{board[0][1]}** for top analytical performance."
        if board
        else "Evaluation concluded."
    )

    embed = discord.Embed(
        title=f"🏁 Evaluation Complete — {session.pack_title}",
        description=(
            f"All crew assessments have been archived by Special Order 937.\n"
            f"{winner_line}\n\n" + "\n".join(lines)
        ),
        color=discord.Color.purple(),
    )
    embed.set_footer(text="Ash Science Officer Evaluation • Session Archived")
    return embed


# =============================================================================
# DISCORD UI MODALS & PERSISTENT VIEW
# =============================================================================


class AnswerLockInModal(discord.ui.Modal, title="Lock In Your Answer"):
    """Private modal for typing and locking in a quiz answer."""

    answer_input = discord.ui.TextInput(
        label="Your Answer",
        placeholder="Type your answer (locked in once submitted)...",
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
                "❌ No active quiz session found in this channel.", ephemeral=True
            )
            return

        ok, msg = session.lock_in_answer(
            user_id=interaction.user.id,
            display_name=interaction.user.display_name,
            answer_text=self.answer_input.value,
        )
        if ok:
            self.cog.persist_session(session)
            await interaction.response.send_message(f"🔒 {msg}", ephemeral=True)
            await self.cog.refresh_message(
                interaction, session, card_message=self.card_message
            )
        else:
            await interaction.response.send_message(f"⚠️ {msg}", ephemeral=True)


class ScoreAdjustModal(discord.ui.Modal, title="Adjust Player Score"):
    """Quick host modal to apply +1 / -1 (or custom delta) overrides."""

    player_input = discord.ui.TextInput(
        label="Player Name (Jonesy, James, Pops, Ozric)",
        placeholder="e.g. Pops",
        style=discord.TextStyle.short,
        required=True,
        max_length=64,
    )
    delta_input = discord.ui.TextInput(
        label="Points Change (e.g. +1, -1, +3)",
        placeholder="+1",
        style=discord.TextStyle.short,
        required=True,
        max_length=10,
    )
    reason_input = discord.ui.TextInput(
        label="Reason (optional)",
        placeholder="e.g. Close enough spelling / Ship's Log award",
        style=discord.TextStyle.short,
        required=False,
        max_length=120,
    )

    def __init__(self, cog: "LiveQuizCog", channel_id: int):
        super().__init__()
        self.cog = cog
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(self.channel_id)
        if not session:
            await interaction.response.send_message(
                "❌ No active quiz session found in this channel.", ephemeral=True
            )
            return

        uid = session.resolve_player_id(self.player_input.value)
        if not uid:
            await interaction.response.send_message(
                f"❌ Could not match player `{self.player_input.value}`.", ephemeral=True
            )
            return

        try:
            delta = int(self.delta_input.value.strip().replace("+", ""))
        except ValueError:
            await interaction.response.send_message(
                "❌ Points change must be a whole number (e.g. `+1`, `-1`, `3`).", ephemeral=True
            )
            return

        new_total = session.adjust_score(
            uid,
            delta,
            reason=self.reason_input.value.strip(),
            actor_id=interaction.user.id,
        )
        self.cog.persist_session(session)
        label = session.get_player_label(uid)
        sign = f"+{delta}" if delta >= 0 else str(delta)
        await interaction.response.send_message(
            f"⚖️ **Score Override:** {label} `{sign}` → **{new_total} pts**"
            + (f" *({self.reason_input.value.strip()})*" if self.reason_input.value.strip() else ""),
            ephemeral=False,
        )


class ChoiceButton(discord.ui.Button):
    """Dynamic multiple-choice lock-in button (Round 1 Whose Line / Round 2 Higher-Lower)."""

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
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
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
            self.cog.persist_session(session)
            await interaction.response.send_message(f"🔒 {msg}", ephemeral=True)
            await self.cog.refresh_message(interaction, session)
        else:
            await interaction.response.send_message(f"⚠️ {msg}", ephemeral=True)


class LiveQuizView(discord.ui.View):
    """
    Persistent interactive control panel attached to the active quiz question card.
    timeout=None ensures buttons survive bot restarts cleanly.
    """

    def __init__(self, cog: "LiveQuizCog", session: Optional[LiveQuizSession] = None):
        super().__init__(timeout=None)
        self.cog = cog

        # Populate question-specific lock-in buttons if a session is provided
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
                    label="Lock In Answer",
                    emoji="🔒",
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
                        label="Next Clue",
                        emoji="🔍",
                        style=discord.ButtonStyle.secondary,
                        custom_id=f"livequiz:{sid}:next_clue",
                        row=1,
                    )
                    clue_btn.callback = self._on_next_clue
                    self.add_item(clue_btn)

            reveal_btn = discord.ui.Button(
                label="Reveal",
                emoji="👁️",
                style=discord.ButtonStyle.primary,
                custom_id=f"livequiz:{sid}:reveal",
                row=1,
            )
            reveal_btn.callback = self._on_reveal
            self.add_item(reveal_btn)

            skip_btn = discord.ui.Button(
                label="Skip",
                emoji="⏭️",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:skip",
                row=1,
            )
            skip_btn.callback = self._on_skip
            self.add_item(skip_btn)

        elif phase == "revealed":
            next_btn = discord.ui.Button(
                label="Next Question",
                emoji="➡️",
                style=discord.ButtonStyle.success,
                custom_id=f"livequiz:{sid}:next_q",
                row=1,
            )
            next_btn.callback = self._on_next_q
            self.add_item(next_btn)

        # Always show Scoreboard + Adjust Score on active/revealed cards
        if phase in ("question", "revealed"):
            score_btn = discord.ui.Button(
                label="Adjust Score",
                emoji="⚖️",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:adjust_score",
                row=2,
            )
            score_btn.callback = self._on_adjust_score
            self.add_item(score_btn)

            board_btn = discord.ui.Button(
                label="Scores",
                emoji="📊",
                style=discord.ButtonStyle.secondary,
                custom_id=f"livequiz:{sid}:scores",
                row=2,
            )
            board_btn.callback = self._on_scores
            self.add_item(board_btn)

    async def _require_host(self, interaction: discord.Interaction, session: LiveQuizSession) -> bool:
        """Shared host controls: any of the 4 participants, James, or server mods."""
        if self.cog.can_control_quiz(interaction.user, session):
            return True
        await interaction.response.send_message(
            "❌ Only quiz participants or moderators can use host controls.", ephemeral=True
        )
        return False

    async def _on_lock_in(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
            return
        existing = session.current_submissions().get(str(interaction.user.id))
        if existing:
            await interaction.response.send_message(
                f"⚠️ You already locked in **`{existing['answer']}`** for this question.",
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
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        ok, msg = session.advance_clue(interaction.user.id)
        if not ok:
            await interaction.response.send_message(f"⏳ {msg}", ephemeral=True)
            return
        self.cog.persist_session(session)
        await interaction.response.edit_message(
            embed=build_question_embed(session),
            view=LiveQuizView(self.cog, session),
        )

    async def _on_reveal(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        ok, result = session.reveal_question(interaction.user.id)
        if not ok:
            await interaction.response.send_message(f"⏳ {result.get('error')}", ephemeral=True)
            return
        self.cog.persist_session(session)
        await interaction.response.edit_message(
            embed=build_question_embed(session),
            view=LiveQuizView(self.cog, session),
        )

    async def _on_next_q(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return

        ok, msg = session.next_question(interaction.user.id)
        if not ok:
            await interaction.response.send_message(f"⏳ {msg}", ephemeral=True)
            return

        if session.phase == "finished":
            self.cog.persist_session(session, status="completed")
            self.cog.active_sessions.pop(interaction.channel_id, None)
            await interaction.response.edit_message(
                embed=build_final_embed(session),
                view=None,
            )
        else:
            self.cog.persist_session(session)
            await interaction.response.edit_message(
                embed=build_question_embed(session),
                view=LiveQuizView(self.cog, session),
            )

    async def _on_skip(self, interaction: discord.Interaction):
        await self._on_next_q(interaction)

    async def _on_adjust_score(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
            return
        if not await self._require_host(interaction, session):
            return
        await interaction.response.send_modal(ScoreAdjustModal(self.cog, interaction.channel_id))

    async def _on_scores(self, interaction: discord.Interaction):
        session = self.cog.get_active_session(interaction.channel_id)
        if not session:
            await interaction.response.send_message("❌ No active quiz session here.", ephemeral=True)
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
        # In-memory cache of active sessions keyed by channel_id (backed by Postgres)
        self.active_sessions: Dict[int, LiveQuizSession] = {}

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

    async def refresh_message(
        self,
        interaction: discord.Interaction,
        session: LiveQuizSession,
        card_message: Optional[discord.Message] = None,
    ) -> None:
        """Refresh the question card message after a player locks in an answer."""
        target_msg = card_message or interaction.message
        try:
            if target_msg:
                await target_msg.edit(
                    embed=build_question_embed(session),
                    view=LiveQuizView(self, session),
                )
        except Exception as e:
            logger.debug(f"Could not refresh quiz message after lock-in: {e}")

    # -------------------------------------------------------------------------
    # `!quiz` Command Group
    # -------------------------------------------------------------------------

    @commands.group(name="quiz", invoke_without_command=True)
    async def quiz_group(self, ctx: commands.Context):
        """Show `!quiz` command reference."""
        await self.quiz_help(ctx)

    @quiz_group.command(name="help")
    async def quiz_help(self, ctx: commands.Context):
        """Display `!quiz` usage instructions."""
        embed = discord.Embed(
            title="🧬 Ash Live Quiz Mode (`!quiz`)",
            description=(
                "Run an interactive multi-round quiz with persistent buttons & private answer lock-ins.\n"
                "*Works in 1-on-1 DMs (solo testing) or a private voice channel's built-in text chat (live 4-player play).*"
            ),
            color=discord.Color.teal(),
        )
        embed.add_field(
            name="Commands",
            value=(
                "`!quiz list` — List available quiz packs\n"
                "`!quiz load_dummy` — Load/refresh the dummy test pack into the database\n"
                "`!quiz start [pack_id] [tts]` — Start a quiz (defaults to `dummy`)\n"
                "`!quiz resume` — Re-post the active question card & buttons\n"
                "`!quiz scores` — Show current scoreboard\n"
                "`!quiz adjust <player> <delta>` — Manually adjust a score (e.g. `!quiz adjust Pops +1`)\n"
                "`!quiz end` — End the active quiz and show final podium"
            ),
            inline=False,
        )
        await ctx.send(embed=embed)

    @quiz_group.command(name="list")
    async def quiz_list(self, ctx: commands.Context):
        """List quiz packs stored in Postgres (plus built-in dummy pack)."""
        if not self.can_control_quiz(ctx.author):
            await ctx.send("❌ Only quiz participants or moderators can view quiz packs.")
            return

        packs = self.db.live_quiz.list_packs() if (self.db and hasattr(self.db, "live_quiz")) else []
        lines = [
            f"• **`{p['pack_id']}`** — {p['title']} ({p['question_count']} questions)"
            for p in packs
        ]
        if not any(p["pack_id"] == "dummy" for p in packs):
            lines.append("• **`dummy`** *(built-in local fallback)* — USCSS Nostromo Dry-Run Diagnostic Pack (7 questions)")

        embed = discord.Embed(
            title="📦 Available Quiz Packs",
            description="\n".join(lines),
            color=discord.Color.blue(),
        )
        await ctx.send(embed=embed)

    @quiz_group.command(name="load_dummy")
    async def quiz_load_dummy(self, ctx: commands.Context):
        """Load or refresh the committed dummy quiz pack into Postgres."""
        if not self.can_control_quiz(ctx.author):
            await ctx.send("❌ Only quiz participants or moderators can load quiz packs.")
            return

        pack_data = load_dummy_pack()
        errors = validate_pack(pack_data)
        if errors:
            await ctx.send("❌ Dummy pack validation failed:\n" + "\n".join(f"- {e}" for e in errors))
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
                f"✅ Loaded dummy pack **`{pack_data['pack_id']}`** ({len(pack_data['questions'])} questions) into Postgres. "
                f"Run `!quiz start dummy` to begin!"
            )
        else:
            await ctx.send(
                f"⚠️ Database unavailable — **`dummy`** is still ready to run directly from disk with `!quiz start dummy`."
            )

    @quiz_group.command(name="start")
    async def quiz_start(self, ctx: commands.Context, pack_id: str = "dummy", tts_flag: str = ""):
        """Start a new live quiz session in the current channel or DM."""
        if not self.can_control_quiz(ctx.author):
            await ctx.send("❌ Only quiz participants or moderators can start a quiz.")
            return

        existing = self.get_active_session(ctx.channel.id)
        if existing:
            await ctx.send(
                "⚠️ A quiz is already active in this channel. Use `!quiz resume` to re-post the card or `!quiz end` to finish it."
            )
            return

        pack_data = self._load_pack_data(pack_id)
        if not pack_data:
            await ctx.send(f"❌ Quiz pack **`{pack_id}`** not found. Try `!quiz list` or `!quiz start dummy`.")
            return

        errors = validate_pack(pack_data)
        if errors:
            await ctx.send("❌ Pack validation failed:\n" + "\n".join(f"- {e}" for e in errors))
            return

        session = LiveQuizSession(pack_data=pack_data)
        self.active_sessions[ctx.channel.id] = session

        guild_id = ctx.guild.id if ctx.guild else None
        if self.db and hasattr(self.db, "live_quiz"):
            self.db.live_quiz.create_session(
                session_id=session.session_id,
                pack_id=session.pack_id,
                channel_id=ctx.channel.id,
                guild_id=guild_id,
                state_data=session.to_dict(),
            )

        # Optional TTS intro cue
        if tts_flag.lower() in ("tts", "true", "yes"):
            intro_text = pack_data.get(
                "intro_tts",
                "Attention crew. Science Officer Ash initiating evaluation sequence.",
            )
            try:
                await ctx.send(intro_text, tts=True)
            except Exception as e:
                logger.warning(f"TTS intro failed (falling back to normal message): {e}")
                await ctx.send(intro_text)

        await ctx.send(
            embed=build_question_embed(session),
            view=LiveQuizView(self, session),
        )

    @quiz_group.command(name="resume")
    async def quiz_resume(self, ctx: commands.Context):
        """Re-post the active question card with fresh persistent controls."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("ℹ️ No active quiz session found in this channel.")
            return
        if not self.can_control_quiz(ctx.author, session):
            await ctx.send("❌ Only quiz participants or moderators can resume the quiz.")
            return

        await ctx.send(
            embed=build_question_embed(session),
            view=LiveQuizView(self, session),
        )

    @quiz_group.command(name="scores")
    async def quiz_scores(self, ctx: commands.Context):
        """Display the current live quiz scoreboard."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("ℹ️ No active quiz session found in this channel.")
            return
        await ctx.send(embed=build_scoreboard_embed(session))

    @quiz_group.command(name="adjust")
    async def quiz_adjust(self, ctx: commands.Context, player: str, delta: int, *, reason: str = ""):
        """Manually adjust a player's score (e.g. `!quiz adjust Pops +1`)."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("ℹ️ No active quiz session found in this channel.")
            return
        if not self.can_control_quiz(ctx.author, session):
            await ctx.send("❌ Only quiz participants or moderators can adjust scores.")
            return

        uid = session.resolve_player_id(player)
        if not uid:
            await ctx.send(f"❌ Could not find player `{player}` in this session.")
            return

        new_total = session.adjust_score(uid, delta, reason=reason, actor_id=ctx.author.id)
        self.persist_session(session)
        label = session.get_player_label(uid)
        sign = f"+{delta}" if delta >= 0 else str(delta)
        await ctx.send(
            f"⚖️ **Score Override:** {label} `{sign}` → **{new_total} pts**"
            + (f" *({reason})*" if reason else "")
        )

    @quiz_group.command(name="end")
    async def quiz_end(self, ctx: commands.Context):
        """End the active quiz session and display Ash's final podium."""
        session = self.get_active_session(ctx.channel.id)
        if not session:
            await ctx.send("ℹ️ No active quiz session found in this channel.")
            return
        if not self.can_control_quiz(ctx.author, session):
            await ctx.send("❌ Only quiz participants or moderators can end the quiz.")
            return

        session.phase = "finished"
        self.persist_session(session, status="completed")
        self.active_sessions.pop(ctx.channel.id, None)
        await ctx.send(embed=build_final_embed(session))
