# Ash Discord Bot — Project Map

> **AI Assistants:** Read this file and `DEV_CONTEXT_STARTER_PACK.md` first. Use the task-to-file table to open only the specific modules you need instead of scanning the whole repository.

## Entry Point & Core Config

| File | Purpose |
|------|---------|
| `Live/main.py` | Bot entry point: startup, intents, cog loading, scheduled task startup |
| `Live/bot/config.py` | Channel/role/user IDs, Gemini model cascade (`GEMINI_MODEL_CASCADE`, `GEMINI_BATCH_MODEL`), static constants |
| `Live/bot/__init__.py` | Package initialization |

## Commands (`Live/bot/commands/`)

| File | Purpose |
|------|---------|
| `clips.py` | Clip lore ingestion (`!scan_clips`, `!scan_clips_dryrun`, `!process_clips_live`, `!benched_clips`, `!unbench_clips`, `!reset_clips`), `yt-dlp` downloads, error classification, 1-retry-then-bench logic, admin DM alerts |
| `trivia.py` | Trivia Tuesday commands (`!starttrivia`, `!endtrivia`, `!addtrivia`, `!trivialeaderboard`, approval triggers) |
| `games.py` | Played games & community recommendations (`!addgame`, `!listgames`, game stats) |
| `strikes.py` | Strike tracking & expiration (`!strikes`, `!resetstrikes`, `!allstrikes`) |
| `reminders.py` | User and moderator reminder management |
| `announcements.py` | Server announcements, emergency alerts, Monday/Friday weekly briefing triggers |
| `data_cleanup.py` | Genre/series normalization, deduplication, DB data quality audits |
| `utility.py` | General utility commands (`!ashstatus`, `!testpersona`, lookups) |

## Database (`Live/bot/database/`)

Facade in `Live/bot/database/__init__.py` (`get_database()`) delegates to modular domain classes:

| File | Purpose |
|------|---------|
| `core.py` | PostgreSQL connection pool, `CREATE TABLE` schemas & `ALTER TABLE` migrations for all 15 tables |
| `trivia.py` | Trivia questions, sessions, answers, `clip_lore` CRUD, batch status, retry/benching (`record_clip_failure`, `unbench_clips`) |
| `games.py` | `played_games` and `game_recommendations` CRUD, bulk imports, playtime updates |
| `users.py` | Strikes, reminders, user-scoped lookups |
| `sessions.py` | Interactive approval and game review session persistence |
| `stats.py` | Analytics, leaderboards, AI token usage & alert logging |
| `config.py` | Dynamic `bot_config` key-value settings |

## Handlers (`Live/bot/handlers/`)

| Path | Purpose |
|------|---------|
| `ai_handler.py` | Gemini Live & Batch API clients (`google-genai`), model cascade, `upload_and_analyze_media`, rate limiting |
| `ai_tools.py` | Gemini function-calling tools for live database/stat queries |
| `ai_cache.py` | AI response caching & TTL management |
| `ai_validation.py` | Response filtering and quality/safety checks |
| `message_handler.py` | Incoming message routing, strike detection, trivia reply capture, DM handling |
| `context_manager.py` | Conversational context & pronoun/entity disambiguation (e.g. Jonesy vs. cat) |
| `role_handler.py` | Automated Trainee Space Cadet → Spacecat role promotion & duplicate cleanup |
| `moderator_faq_handler.py` | Moderator-specific FAQ routing (data in `bot/data/moderator_faq_data.py`) |
| `manual_game_input.py` | Interactive manual game mapping workflow |
| `twitch_view_response.py` | Formatting Twitch view/engagement responses |
| `conversations/` | Multi-step DM workflows & unified priority approval queue (`core.py`, `announcements.py`, `trivia_approval.py`, `mod_trivia.py`, `utils.py`) |
| `queries/` | Natural-language game/stat query handlers (`comparisons.py`, `context.py`, `details.py`, `statistical.py`, `views.py`) |
| `trivia/` | Trivia question generation, clip-lore decoys, answer evaluation & analytics (`generator.py`, `evaluator.py`, `analytics.py`) |

## Persona (`Live/bot/persona/`)

| File | Purpose |
|------|---------|
| `prompts.py` | Core Ash system instruction (Science Officer from *Alien*, 1979) |
| `context_builder.py` | Dynamic 5-tier user clearance/relationship context & UK date injection |
| `examples.py` | Few-shot persona examples |
| `faqs.py` & `faq_handler.py` | Role-aware FAQ responses |
| `sarcasm.py` | Antagonistic sarcasm layer for Pops Arcade |

## Integrations (`Live/bot/integrations/`)

| File | Purpose |
|------|---------|
| `youtube.py` | YouTube Data API integration (playlists, videos, stats) |
| `twitch.py` | Twitch Helix API integration (VODs, streams, clips) |
| `igdb.py` | IGDB metadata validation & genre/series enrichment |

## Background Tasks (`Live/bot/tasks/`)

| File | Purpose |
|------|---------|
| `scheduled.py` | Cron tasks: daily/nightly clip scans, Gemini batch polling (`poll_gemini_batches`), 08:00 Daily System Report, Gemini file cleanup |
| `trivia_preflight.py` | Pre-Trivia Tuesday question generation, circuit breaker, approval queue |
| `greetings.py` | Monday morning debrief, Tuesday trivia reminder, Friday wrap-up, annual birthdays |
| `reminders.py` | Due reminder delivery loop |
| `sync_vods.py` & `sync_youtube_vods.py` | Periodic Twitch/YouTube VOD synchronization |
| `utils.py` | Shared task helpers (`_should_run_automated_tasks()` staging guard) |

## Utilities (`Live/bot/utils/`)

Key helpers: `permissions.py`, `dm_permissions.py`, `formatters.py`, `parsers.py`, `time_utils.py`, `data_quality.py`, `text_processing.py`, `game_series.py`, `trivia_formatting.py`, `trivia_generation.py`, `trivia_parsing.py`, `youtube_helpers.py`, `verify_gemini_models.py`.

## Tests & Agent Skills

* **Pytest Suite (`Live/tests/`)**: Run with `pytest` from repo root (configured via `pytest.ini`). Key suites: `test_clip_failure_handling.py`, `test_clip_batch_polling.py`, `test_clip_trivia_decoys.py`, `test_approval_queue.py`, `test_weekly_briefings.py`, `test_database.py`, `test_ai_integration.py`, `test_commands.py`, `test_role_handler.py`.
* **Reusable Agent Skills (`.agents/skills/`)**:
  * `db_clip_inspector` — inspect `clip_lore` counts & stuck batches
  * `discord_clip_backlog_checker` — check recent `#clips` backlog
  * `clip_lore_auditor` — audit/clean low-quality clip quotes
  * `db_schema_sync` — safely add columns to PostgreSQL tables
  * `trivia_generator_sandbox` — test trivia generation offline
  * `ai_parameter_auditor` — check for deprecated Gemini API params/models
  * `stream_data_inspector`, `log_diagnostics`, `pylance_resolver`, `bot_code_reviewer`, `test_scaffolder`

## Legacy Files (Do Not Edit)

* `Live/ash_bot_fallback.py` — archived monolithic bot (reference only)
* `Live/database.py` — legacy wrapper retained for backward compatibility

## Quick Task-to-File Reference

| Task | Primary File(s) |
|------|-----------------|
| Clip ingestion, retries, benching, DM alerts | `Live/bot/commands/clips.py`, `Live/bot/database/trivia.py`, `Live/bot/tasks/scheduled.py` |
| Trivia generation / evaluation / approval | `Live/bot/handlers/trivia/`, `Live/bot/tasks/trivia_preflight.py`, `Live/bot/handlers/conversations/trivia_approval.py` |
| Gemini models, AI chat, tool calling | `Live/bot/config.py`, `Live/bot/handlers/ai_handler.py`, `Live/bot/handlers/ai_tools.py` |
| Persona, role tiers, FAQs | `Live/bot/persona/prompts.py`, `Live/bot/persona/context_builder.py`, `Live/bot/persona/faq_handler.py` |
| Database schema / migrations | `Live/bot/database/core.py` + domain module in `Live/bot/database/` |
| Monday/Friday briefings & greetings | `Live/bot/tasks/greetings.py`, `Live/bot/handlers/conversations/announcements.py` |
| Role auto-promotion | `Live/bot/handlers/role_handler.py` |
| VOD sync (Twitch/YouTube) & IGDB | `Live/bot/tasks/sync_vods.py`, `Live/bot/tasks/sync_youtube_vods.py`, `Live/bot/integrations/` |
