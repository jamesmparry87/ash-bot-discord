# Ash Discord Bot — Developer Context Pack

> **For AI Assistants:** Read this file and `PROJECT_MAP.md` before editing code. Keep changes incremental ("baby steps"), explain *why* in plain English, and always check the current Git branch first.

---

## 1. Identity, Maintainer & Working Rules

* **Project:** Ash Discord Bot for the **JonesySpaceCat** community.
* **Persona:** Ash (Science Officer from *Alien*, 1979) — cold, analytical, precise, loyal to "The Company" (Server Mods). Never break character in user-facing bot responses.
* **Maintainer:** James (`JAM_USER_ID` / Sir Decent Jam) — novice/intermediate Python maintainer. Explain changes clearly aloud; prefer readable code over clever one-liners.
* **Documentation Rule:** Do **not** auto-generate summary markdown files (e.g. `FIX_SUMMARY.md`) unless James explicitly asks.

---

## 2. Tech Stack & Deployment

| Component | Current Setup |
|-----------|---------------|
| **Runtime** | Python 3.12, `discord.py >= 2.3.0`, hosted on **Railway** (`Live/railway.toml`, Nixpacks) |
| **Database** | PostgreSQL on Railway (`psycopg2-binary`), modularized in `Live/bot/database/` |
| **AI Backend** | `google-genai` SDK (`genai.Client`) — **Cascade:** `gemini-3.8-flash` (primary & batch) → `gemini-3.6-flash` (fallback) |
| **Media / Clips** | `yt-dlp` + Gemini Files API & Gemini Batch API (`GEMINI_BATCH_API_KEY`) |
| **Integrations** | YouTube Data API v3, Twitch Helix API, IGDB (via Twitch OAuth) |
| **Testing** | `pytest` (`Live/tests/`, configured in `pytest.ini`) |
| **Timezone / Dates** | `Europe/London` (UK format `DD-MM-YYYY`) |

---

## 3. Git Branching & Testing Workflow

| Branch | Environment | Rule |
|--------|-------------|------|
| `develop` | **Rook** (staging bot on live server) | All new features, fixes, and pytest runs happen here first. |
| `stable` | Release candidate | Merged from `develop` after verifying on Rook. |
| `main` | **Ash** (production bot) | Production only — merged from `stable` or `hotfix/*`. |

**Mandatory checks:**
1. Confirm active branch before starting work.
2. Every new feature/fix must include a `pytest` unit test.
3. Run `pytest` locally on `develop` before committing or merging.
4. Automated scheduled tasks check `_should_run_automated_tasks()` in `Live/bot/tasks/utils.py` so Rook (staging) does not duplicate Ash's live cron posts.

---

## 4. Core Systems Architecture

### A. Clip Lore Ingestion Pipeline (`Live/bot/commands/clips.py`, `Live/bot/tasks/scheduled.py`)
* **Purpose:** Downloads stream clips from `#clips`, analyzes them with Gemini to extract game, reaction, trigger, lore summary, quote, emotion, and outcome, and stores them in `clip_lore` for Trivia Tuesday questions.
* **Modes:**
  * **Automated Nightly Batch** (`daily_clip_scan_task` 20:15 UK, `process_clip_backlog` 21:15 UK) → uploads clips to Gemini Batch API; `poll_gemini_batches` polls results and saves to Postgres.
  * **Manual Live Processing** (`!process_clips_live <limit>`) → processes clips one-by-one via the main Gemini Live API with a 10-consecutive-failure circuit breaker.
* **Failure Handling (1-Retry-Then-Bench):**
  * `classify_clip_error()` distinguishes per-clip/environment download failures (`Missing ffmpeg`, `YouTube bot-check`, `Clip deleted or unavailable`) from transient `Gemini API / quota error`.
  * Per-clip/download failures call `db.trivia.record_clip_failure()`: **1st failure** → `RETRY_PENDING` (1 automatic retry next run); **2nd failure** → `BENCHED` (skipped on future runs so the queue never gets stuck).
  * Transient Gemini API/quota errors **never bench** clips.
  * Quality-control duds (missing quote/reaction/outcome) are saved as `UNPROCESSABLE` and skipped.
  * Admin commands: `!benched_clips` (inspect counts & reasons), `!unbench_clips [all|youtube|twitch]`.
* **Server-Side DM Alerts:** Automated clip scans and scheduled tasks DM `JAM_USER_ID` on total download failure, partial failure warnings, missing batch client, batch job completion/failure, or unhandled exceptions.
* **Note on YouTube Clips:** Railway's default Nixpacks container does not include `ffmpeg` and datacenter IPs trigger YouTube's bot check; Twitch clips process normally, while historical YouTube `/clip/` URLs bench cleanly after 1 retry unless processed locally or with `ffmpeg` + cookies.

### B. 5-Tier Role-Aware Persona System (`Live/bot/persona/`)
Detection priority in `detect_user_context()` (`Live/bot/handlers/ai_handler.py`):
1. **Hardcoded User ID Overrides** (works in DMs too):
   * `JONESY_USER_ID` (`651329927895056384`) → `COMMANDING_OFFICER` (protective, deferential)
   * `JAM_USER_ID` (`337833732901961729`) → `CREATOR` (technical deference)
   * `POPS_ARCADE_USER_ID` (`371536135580549122`) → `MODERATOR` / `ANTAGONISTIC` (sarcasm layer via `persona/sarcasm.py`)
2. **Test Alias Override:** `!testpersona <captain|creator|moderator|member|standard|clear> [mins]` (1-hour auto-expiry).
3. **DM Member Fetch:** Looks up guild member so roles persist in DMs.
4. **Dynamic Discord Roles:** `manage_messages` permission → `MODERATOR` / `COLLEAGUE`; `MEMBER_ROLE_IDS` → `STANDARD_MEMBER`.
5. **Default Fallback:** `RESTRICTED` / `PERSONNEL`.

FAQs (`persona/faq_handler.py`) adapt tone by role. Use `"simulate_pops"` in a message to test Pops sarcasm.

### C. Unified Approval Queue & Trivia Tuesday
* `bot/handlers/conversations/` manages a priority-based DM approval queue (`add_to_approval_queue` / `process_next_approval`) preventing overlaps between Monday/Friday weekly briefings and Trivia Tuesday question approvals.
* `bot/tasks/trivia_preflight.py` handles pre-Trivia question generation with a consecutive-failure circuit breaker and DM alerts to James.

---

## 5. PostgreSQL Schema Overview (`Live/bot/database/core.py`)

All 15 tables are auto-created and safely migrated (`ADD COLUMN IF NOT EXISTS`) on startup:

| Table | Purpose |
|-------|---------|
| `clip_lore` | Analyzed stream clips (`COMPLETED`, `UNPROCESSABLE`, `PENDING`, `PROCESSING`, `RETRY_PENDING`, `BENCHED`, `retry_count`, `failure_reason`) |
| `played_games` | Canonical game library, YouTube/Twitch playtime, IGDB metadata, genres, series |
| `game_recommendations` | Community game suggestions (`!addgame`) |
| `trivia_questions` | Trivia question pool (`pending_approval`, `available`, `answered`, `rejected`) |
| `trivia_sessions` | Active & completed Trivia Tuesday sessions |
| `trivia_answers` | User answers, fuzzy-match evaluation, leaderboard scoring |
| `trivia_approval_sessions` | Persistent DM approval state for trivia questions |
| `weekly_announcements` | Monday/Friday briefing drafts & approval status |
| `game_review_sessions` | Interactive game review/mapping session state |
| `strikes` | Moderation strike counts & timestamps |
| `reminders` | Scheduled user/mod reminders |
| `bot_config` | Dynamic runtime settings |
| `ai_usage_tracking` | Daily AI request rate-limit tracking |
| `ai_token_usage` | Gemini Live & Batch token usage for the 08:00 Daily System Report |
| `ai_alert_log` | Logged AI/system alert history |

---

## 6. Available Agent Skills (`.agents/skills/`)

Always check if an existing skill applies before writing ad-hoc scripts:
* **Clips & DB:** `db_clip_inspector`, `discord_clip_backlog_checker`, `clip_lore_auditor`, `db_schema_sync`
* **AI & Trivia:** `trivia_generator_sandbox`, `ai_parameter_auditor`
* **Debugging & Quality:** `stream_data_inspector`, `log_diagnostics`, `pylance_resolver`, `bot_code_reviewer`, `test_scaffolder`

---

## 7. Future Roadmap (High-Level Priorities)

* **Completed:** Modular `Live/bot/database/` refactor, Gemini `google-genai` SDK migration, Clip Lore Batch + Live ingestion pipeline with retry/benching, Unified Approval Queue, Role-Aware Persona & FAQs.
* **Planned / Ongoing:**
  * **Server Cortex (`lore_memory` / `!remember`):** Persistent community lore injected into briefings & trivia.
  * **Real-Time Engagement Stats & Write-Through Caching:** On-demand YouTube/Twitch stats queries that refresh `played_games`.
  * **Discord Raid Briefings:** Twitch EventSub live notifications & post-stream debriefings in Ash's voice.
  * **Sustainable Twitch Title Parsing:** Database-first fuzzy title matching to reduce IGDB calls during bulk VOD syncs.
