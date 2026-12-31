# Ash Discord Bot — JonesySpaceCat Community

A modular Discord moderation, trivia, clip-lore, and AI assistant bot built with `discord.py`, PostgreSQL, and Google Gemini (`google-genai`), deployed on **Railway**.

Ash adopts the persona of Science Officer Ash (*Alien*, 1979) with a 5-tier role-aware context system.

---

## Core Features

* **Role-Aware AI Conversations:** Powered by Google Gemini (`gemini-3.8-flash` primary → `gemini-3.6-flash` fallback) with function-calling tools and persistent role detection in both server channels and DMs.
* **Clip Lore Pipeline:** Automatically downloads stream clips from `#clips` via `yt-dlp`, analyzes them via Gemini Batch or Live APIs, and stores quotes/reactions/outcomes in PostgreSQL (`clip_lore`) with a 1-retry-then-bench failure system and admin DM alerts.
* **Trivia Tuesday:** Automated pre-flight question generation (using played games, stats, and clip lore), DM approval queue, reply-based answer evaluation, and leaderboards.
* **Weekly Briefings & Greetings:** Approved Monday debriefs, Tuesday trivia reminders, and Friday community wrap-ups.
* **Moderation & Community Tools:** Strike tracking, reminders, automated Trainee → Spacecat role promotion, and community game recommendations synced with YouTube, Twitch, and IGDB.

---

## Project Structure

```text
discord/
├── Live/
│   ├── main.py                  # Bot entry point
│   ├── requirements.txt         # Python dependencies
│   ├── Procfile                 # Railway process definitions
│   ├── railway.toml             # Railway Nixpacks build/deploy config
│   ├── bot/
│   │   ├── config.py            # IDs, Gemini model cascade, constants
│   │   ├── commands/            # clips, trivia, games, strikes, reminders, announcements, utility, data_cleanup
│   │   ├── database/            # Modular PostgreSQL layer (core, trivia, games, users, sessions, stats, config)
│   │   ├── handlers/            # AI client/tools/cache, messages, roles, conversations/, queries/, trivia/
│   │   ├── integrations/        # YouTube, Twitch, IGDB APIs
│   │   ├── persona/             # Ash prompts, context builder, FAQs, Pops sarcasm
│   │   ├── tasks/               # Scheduled loops, batch polling, trivia preflight, greetings, VOD sync
│   │   └── utils/               # Permissions, formatting, parsing, data quality
│   └── tests/                   # Pytest test suite
├── PROJECT_MAP.md               # Module-to-task map for developers & AI assistants
└── DEV_CONTEXT_STARTER_PACK.md  # Architecture & developer workflow guide
```

---

## Railway Deployment

### Required Environment Variables

```text
DISCORD_TOKEN=your_discord_bot_token
GOOGLE_API_KEY=your_gemini_api_key
GEMINI_BATCH_API_KEY=your_gemini_batch_api_key
DATABASE_URL=postgresql://...          # Provided automatically by Railway PostgreSQL
```

Optional integrations (for VOD sync & game metadata): `YOUTUBE_API_KEY`, `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, `IGDB_CLIENT_ID`, `IGDB_CLIENT_SECRET`.

### Branching & Environments

* **`develop`** → deploys to **Rook** (staging bot)
* **`stable`** → release candidate
* **`main`** → deploys to **Ash** (production bot)

---

## Key Commands

### Community
* `!addgame <name> - <reason>` / `!recommend <name> - <reason>` — Suggest a game
* `!listgames` — View community game recommendations
* Reply directly to active Trivia Tuesday messages to submit answers

### Moderators & Admins
* **Trivia:** `!starttrivia [id]`, `!endtrivia`, `!addtrivia ...`, `!listpendingquestions`, `!trivialeaderboard [all/month/week]`, `!approvequestion`, `!approvestatus`
* **Clip Lore:** `!scan_clips [limit]`, `!scan_clips_dryrun [limit]`, `!process_clips_live [limit]`, `!benched_clips`, `!unbench_clips [all|youtube|twitch]`
* **Moderation & Utility:** `!strikes @user`, `!resetstrikes @user`, `!allstrikes`, `!removegame`, `!ashstatus`, `!toggleai`, `!testpersona [role] [mins]`

---

## Local Development & Testing

```bash
# Install dependencies
pip install -r Live/requirements.txt

# Run the test suite
pytest
```

All PostgreSQL tables (15 tables including `clip_lore`, `played_games`, `trivia_questions`, `trivia_sessions`, `strikes`, and `ai_token_usage`) are created and migrated automatically on startup via `Live/bot/database/core.py`.
