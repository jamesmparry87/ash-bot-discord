import asyncio
import json
import logging
import os
import re
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import discord
from discord.ext import commands

from ..config import JAM_USER_ID, JONESY_USER_ID
from ..database import get_database
from ..handlers.ai_handler import upload_and_analyze_media


def _is_recent_message(msg: Any, max_age_hours: int = 24) -> bool:
    """Return True if a Discord message is newer than max_age_hours (avoids reaction spam on old backlog)."""
    created_at = getattr(msg, "created_at", None)
    if not isinstance(created_at, datetime):
        return True  # Safe default for mock messages in tests
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created_at <= timedelta(hours=max_age_hours)


logger = logging.getLogger(__name__)

TRIVIA_PROMPT = """
Watch this stream clip carefully. Analyse both the visual events in the game and the streamer's reaction and audio.
Return a strict JSON response with the following keys:
- "game_title": Name of the game being played (if recognizable, else "Unknown").
- "reaction": The streamer's exact reaction (e.g. screamed, rage quit, burst out laughing, fell off chair).
- "trigger": What happened in the game to cause this reaction.
- "lore_summary": A one-sentence trivia fact focused on the streamer's experience (e.g. "During a stream, Jonesy fell off the cliff after being startled by a chicken in Skyrim").
- "notable_quote": A memorable or funny direct quote spoken by the streamer during the clip. Capture a longer, full sentence or a few sentences to ensure there is enough context to understand what they are reacting to (if any, otherwise "").
- "emotion_category": MUST be exactly one of the following: ["Rage", "Joy", "Terror", "Confusion", "Amusement", "Frustration", "Shock", "Neutral"]. Do not use synonyms.
- "characters_involved": Any specific enemies, bosses, or NPCs involved. Format as a simple comma-separated string (e.g., "Banished Knight, Godrick Soldiers"). Do not use brackets, braces, or quotes.
- "clip_outcome": MUST be exactly one of the following: ["Success", "Failure", "Death", "Neutral"]. Do not use synonyms.
Ensure the response is ONLY valid JSON, without markdown formatting.
"""


def canonicalize_clip_url(url: str) -> str:
    """Strip tracking parameters to get a canonical clip URL for deduplication."""
    try:
        parsed = urlparse(url)

        # Specific logic for Twitch clips to handle both clips.twitch.tv and twitch.tv/streamer/clip formats
        if 'twitch.tv' in parsed.netloc:
            clip_id = None
            if 'clips.twitch.tv' in parsed.netloc:
                clip_id = parsed.path.strip('/')
            elif '/clip/' in parsed.path:
                clip_id = parsed.path.split('/clip/')[-1].strip('/')

            if clip_id:
                # We standardise all clips to the long format as it presents better in Discord
                return f"https://www.twitch.tv/jonesyspacecat/clip/{clip_id}"

        # Reconstruct without query parameters or fragments
        canonical = urlunparse((parsed.scheme, parsed.netloc, parsed.path, '', '', ''))
        return canonical
    except Exception:
        return url


def classify_clip_error(error_msg: Optional[str]) -> Tuple[str, bool]:
    """Classify a clip processing error into (human_readable_category, is_transient_api_error).

    Transient API errors (e.g. Gemini quota/rate limits) should NOT bench clips.
    Per-clip or environment download errors get 1 retry and then are benched so they don't block the queue.
    """
    text = (error_msg or "").lower()
    if "ffmpeg is not installed" in text or ("ffmpeg" in text and "partial" in text):
        return "Missing ffmpeg (YouTube partial download)", False
    if "sign in to confirm" in text or "--cookies" in text or "confirm you’re not a bot" in text or "confirm you're not a bot" in text:
        return "YouTube bot-check (cookies required)", False
    if any(
        k in text for k in (
            "429",
            "resource_exhausted",
            "quota",
            "gemini analysis failed",
            "rate limit",
            "503",
            "service unavailable")):
        return "Gemini API / quota error", True
    if any(
        k in text for k in (
            "private video",
            "video unavailable",
            "404",
            "does not exist",
            "has been removed",
            "not found",
            "clip is no longer available")):
        return "Clip deleted or unavailable", False
    return "Download or upload error", False


def _format_failure_summary(
    failure_reasons: Counter,
    retry_queued_count: int,
    benched_count: int,
) -> str:
    """Format a concise breakdown of clip failures for Discord messages and admin DMs."""
    lines = []
    if failure_reasons:
        for reason, count in failure_reasons.most_common():
            lines.append(f"  • {count}× {reason}")
    status_parts = []
    if retry_queued_count:
        status_parts.append(f"**{retry_queued_count}** queued for 1 retry")
    if benched_count:
        status_parts.append(f"**{benched_count}** benched (skipped on future runs)")
    if status_parts:
        lines.append("• Action taken: " + ", ".join(status_parts))
    return "\n".join(lines)


class ClipParsingService:
    def __init__(self):
        self.db = get_database()
        self.last_error: Optional[str] = None

    def _download_video_with_error(self, url: str, output_path: str) -> Tuple[Optional[str], Optional[str]]:
        """Synchronous yt-dlp download returning (output_path, error_message)."""
        import yt_dlp

        ydl_opts = {
            'outtmpl': output_path,
            # Fallback to /best[ext=mp4]/best because Twitch clips often don't have separate video/audio tracks
            'format': 'bestvideo[ext=mp4][height<=480]+bestaudio[ext=m4a]/best[ext=mp4]/best',
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:  # type: ignore
                ydl.download([url])
            return output_path, None
        except Exception as e:
            err_str = str(e)
            logger.error(f"yt-dlp download failed for {url}: {err_str}")
            return None, err_str

    def _download_video_sync(self, url: str, output_path: str) -> Optional[str]:
        """Synchronous yt-dlp download to be run in a thread."""
        result, _ = self._download_video_with_error(url, output_path)
        return result

    async def process_clip(self, url: str, message: discord.Message, is_batch: bool = True) -> bool:
        """Download, analyze, and save clip lore. Returns True on success."""
        self.last_error = None
        canonical_url = canonicalize_clip_url(url)

        # Pre-flight check
        if self.db.trivia.clip_lore_exists(canonical_url):
            logger.info(f"Clip {canonical_url} already exists in Lore Compendium. Skipping.")
            return True

        file_id = f"clip_{message.id}"
        local_filename = f"temp/{file_id}.mp4"
        os.makedirs("temp", exist_ok=True)

        try:
            # 1. Download asynchronously
            print(f"📥 Downloading clip: {url}")
            download_result, download_error = await asyncio.to_thread(
                self._download_video_with_error, url, local_filename
            )
            if not download_result or not os.path.exists(local_filename):
                raise RuntimeError(download_error or f"Failed to download video from {url}")

            # Prepare dynamic prompt with known games list
            played_games = self.db.games.get_all_played_games()
            game_titles = [str(g.get('canonical_name')) for g in played_games if g.get('canonical_name')]
            prompt = TRIVIA_PROMPT

            if game_titles:
                game_list_str = ", ".join(game_titles)
                prompt += f"\n\nCRITICAL INSTRUCTION FOR 'game_title': Whenever possible, match the game to one of our known played games: [{game_list_str}]. For example, if it looks like Hitman 2, use 'Hitman: World of Assassination' if that is in the list. Only use a new name if it definitely does not match any game in this list."

            # 2. Upload and analyze via ai_handler (handles polling and deletion)
            response_text, status = await upload_and_analyze_media(local_filename, prompt, is_batch=is_batch)

            if not response_text or status != "success":
                raise RuntimeError(f"Gemini analysis failed: {status}")

            # 3. Parse JSON
            try:
                # Remove markdown formatting if Gemini included it
                clean_text = response_text.strip()
                if clean_text.startswith("```json"):
                    clean_text = clean_text[7:]
                if clean_text.endswith("```"):
                    clean_text = clean_text[:-3]

                data = json.loads(clean_text)
            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse Gemini JSON: {response_text}")
                raise RuntimeError(f"JSON Parse Error: {e}")

            # 4. Save to Database
            success = self.db.trivia.add_clip_lore(
                canonical_url=canonical_url,
                original_url=url,
                game_title=data.get("game_title", "Unknown"),
                reaction=data.get("reaction", ""),
                trigger=data.get("trigger", ""),
                lore_summary=data.get("lore_summary", ""),
                notable_quote=data.get("notable_quote", ""),
                emotion_category=data.get("emotion_category", ""),
                characters_involved=data.get("characters_involved", ""),
                clip_outcome=data.get("clip_outcome", ""),
                submitted_by=str(message.author.id),
                message_id=message.id
            )

            return success

        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Error processing clip {url}: {e}")
            return False

        finally:
            # Clean up local temp file
            if os.path.exists(local_filename):
                try:
                    os.remove(local_filename)
                except Exception as e:
                    logger.error(f"Failed to delete temp file {local_filename}: {e}")


class ClipTriviaCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.parser = ClipParsingService()
        self.target_channel_id = 1210874007591718982
        self._batch_in_progress = False
        self._live_processing_in_progress = False
        self.url_pattern = re.compile(
            r'https?://(?:www\.)?(?:clips\.twitch\.tv/\S+|twitch\.tv/\w+/clip/\S+|youtube\.com/clip/\S+|youtube\.com/shorts/\S+|youtu\.be/clip/\S+)'
        )

    async def _notify_jam(self, content: str) -> None:
        """Safely DM JAM_USER_ID with server-side clip alerts (chunked if long)."""
        try:
            jam = await self.bot.fetch_user(JAM_USER_ID)
            if not jam:
                return
            if len(content) <= 1950:
                await jam.send(content)
            else:
                for i in range(0, len(content), 1900):
                    await jam.send(content[i:i + 1900])
        except Exception as e:
            logger.error(f"Failed to DM JAM: {e}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.channel.id != self.target_channel_id:
            return

        # Allow both live and staging bots to acknowledge with 👀
        # (This helps verify the bot is seeing the clips in all environments)

        match = self.url_pattern.search(message.content)
        if match:
            clip_url = match.group(0)
            canonical_url = canonicalize_clip_url(clip_url)

            # Fast DB check
            db = get_database()
            if db.trivia.clip_lore_exists(canonical_url):
                return

            # Acknowledge visually so users know it's in the queue for 8 PM
            await message.add_reaction("👀")

    async def process_backlog_batch(self, search_limit: int = 200, max_process: int = 50,
                                    ctx=None, dryrun: bool = False, resume_from_state: bool = True,
                                    _is_retry: bool = False) -> tuple[int, int]:
        """Scans the clips channel history for unprocessed clips backwards through time.
        Uploads clips to Gemini Files API and creates a batch job.
        Returns (found_count, queued_count)."""
        channel = self.bot.get_channel(self.target_channel_id)
        if not channel or not isinstance(channel, discord.TextChannel):
            if ctx:
                await ctx.send("❌ Could not find clips channel or it is not a text channel.")
            else:
                logger.error("Could not find clips channel or it is not a text channel.")
            return 0, 0

        db = get_database()

        # 1. Enforce only 1 batch job (and 1 upload pass) at a time
        if not dryrun and self._batch_in_progress:
            msg = "⏳ A clip batch upload is already in progress. Skipping overlapping run."
            if ctx:
                await ctx.send(msg)
            else:
                logger.info(msg)
            return 0, 0

        if not dryrun and db.trivia.has_pending_batch():
            msg = "⏳ A clip batch job is currently PENDING/PROCESSING. Aborting new batch creation."
            if ctx:
                await ctx.send(msg)
            else:
                logger.info(msg)
            return 0, 0

        # Load state
        state_file = "data/clip_scan_state.json"
        os.makedirs("data", exist_ok=True)
        last_scanned_id = None
        if resume_from_state and os.path.exists(state_file):
            try:
                with open(state_file, 'r') as f:
                    state = json.load(f)
                    last_scanned_id = state.get("last_scanned_message_id")
            except Exception as e:
                logger.error(f"Error reading clip scan state: {e}")

        before_obj = discord.Object(id=last_scanned_id) if last_scanned_id else None

        if ctx:
            if last_scanned_id:
                await ctx.send(f"🔍 Resuming scan. Scanning up to {search_limit} older messages in <#{self.target_channel_id}>...")
            else:
                await ctx.send(f"🔍 Scanning the most recent {search_limit} messages in <#{self.target_channel_id}> for clips...")

        found_count = 0
        total_unprocessed = 0
        clips_to_queue = []
        seen_urls: set[str] = set()
        oldest_message_id = None
        messages_scanned = 0

        async for message in channel.history(limit=search_limit, before=before_obj):
            messages_scanned += 1
            oldest_message_id = message.id
            if message.author.bot:
                continue

            match = self.url_pattern.search(message.content)
            if match:
                clip_url = match.group(0)
                found_count += 1
                canonical_url = canonicalize_clip_url(clip_url)
                if canonical_url in seen_urls:
                    continue
                seen_urls.add(canonical_url)

                if not db.trivia.clip_lore_exists(canonical_url):
                    total_unprocessed += 1
                    if len(clips_to_queue) < max_process:
                        clips_to_queue.append((message, clip_url, canonical_url))
                else:
                    # Clip already processed in DB - ensure recent clips have the ✅ reaction
                    # (skip old backlog to avoid notification spam)
                    if db.trivia.is_clip_completed(canonical_url) and _is_recent_message(message):
                        has_tick = any(str(r.emoji) == "✅" for r in message.reactions)
                        if not has_tick:
                            try:
                                await message.add_reaction("✅")
                                await message.remove_reaction("👀", self.bot.user)  # type: ignore
                                await message.remove_reaction("❌", self.bot.user)  # type: ignore
                            except Exception:
                                pass

        # Auto-loop: If resuming from state returned 0 messages, we hit the beginning of the channel history
        if resume_from_state and last_scanned_id and messages_scanned == 0:
            logger.info("Reached beginning of channel history (0 messages older than last scanned ID). Resetting scan state to top.")
            if os.path.exists(state_file):
                try:
                    os.remove(state_file)
                except Exception as e:
                    logger.error(f"Error removing clip scan state file: {e}")
            if not _is_retry:
                if ctx:
                    await ctx.send("🔄 Reached the beginning of channel history. Looping back to the most recent message...")
                return await self.process_backlog_batch(
                    search_limit=search_limit,
                    max_process=max_process,
                    ctx=ctx,
                    dryrun=dryrun,
                    resume_from_state=True,
                    _is_retry=True
                )

        queued_count = len(clips_to_queue)
        if queued_count == 0:
            if ctx:
                await ctx.send("✅ No unprocessed clips found in this scan segment.")
            if resume_from_state:
                if messages_scanned < search_limit:
                    # Reached the end of channel history - reset state for next cycle
                    logger.info("No clips queued and reached beginning of channel history. Resetting clip scan state.")
                    if os.path.exists(state_file):
                        try:
                            os.remove(state_file)
                        except Exception as e:
                            logger.error(f"Error removing clip scan state file: {e}")
                elif oldest_message_id:
                    with open(state_file, 'w') as f:
                        json.dump({"last_scanned_message_id": oldest_message_id}, f)
            return found_count, 0

        if dryrun:
            msg = f"🏜️ **DRY RUN COMPLETE** 🏜️\nFound **{found_count}** total clip URLs in the scan range.\nQueued **{queued_count}** clips that need processing.\n\n"
            if queued_count > 0:
                msg += "**Clips that would be processed in this batch:**\n"
                for m, curl, canon in clips_to_queue[:10]:
                    msg += f"- <{canon}>\n"
                if queued_count > 10:
                    msg += f"...and {queued_count - 10} more.\n"

                # Mock JSONL preview for the first clip
                first_msg, first_curl, first_canon = clips_to_queue[0]
                mock_jsonl = {
                    "request": {
                        "contents": [
                            {"role": "user", "parts": [
                                {"fileData": {"fileUri": "https://generativelanguage.googleapis.com/v1beta/files/mockfile123", "mimeType": "video/mp4"}},
                                {"text": TRIVIA_PROMPT[:50] + "..."}
                            ]}
                        ]
                    },
                    "id": f"{first_canon}|{first_msg.id}"
                }
                msg += f"\n**JSONL Preview (Line 1):**\n```json\n{json.dumps(mock_jsonl, indent=2)}\n```\n"

            if ctx:
                await ctx.send(msg)
            return found_count, queued_count

        # Create batch job
        import asyncio

        from ..handlers.ai_handler import gemini_batch_client

        if not gemini_batch_client:
            msg = "❌ gemini_batch_client is not initialized. Cannot create batch."
            logger.error(msg)
            if ctx:
                await ctx.send(msg)
            else:
                scan_type = "Historical Backlog" if resume_from_state else "Recent Clips"
                await self._notify_jam(f"🚨 **Automated Clip Scan Alert ({scan_type})**\n{msg}")
            return found_count, 0

        if ctx:
            await ctx.send(f"🎬 Downloading and uploading {queued_count} clips for Batch processing...")

        played_games = db.games.get_all_played_games()
        game_titles = [str(g.get('canonical_name')) for g in played_games if g.get('canonical_name')]
        prompt = TRIVIA_PROMPT
        if game_titles:
            game_list_str = ", ".join(game_titles)
            prompt += f"\n\nCRITICAL INSTRUCTION FOR 'game_title': Whenever possible, match the game to one of our known played games: [{game_list_str}]. Only use a new name if it definitely does not match any game in this list."

        os.makedirs("temp", exist_ok=True)
        jsonl_lines = []
        uploaded_files = []
        submitted_clips = []
        failure_reasons: Counter = Counter()
        retry_queued_count = 0
        benched_count = 0
        self._batch_in_progress = True

        try:
            for idx, (msg, curl, canonical_url) in enumerate(clips_to_queue):
                # Acknowledge visually only on recent clips (skip old backlog to avoid notification spam)
                if _is_recent_message(msg):
                    try:
                        await msg.add_reaction("👀")
                    except Exception:
                        pass

                file_id = f"clip_{msg.id}"
                local_filename = f"temp/{file_id}.mp4"

                try:
                    # Download
                    logger.info(f"Downloading clip {idx+1}/{queued_count}: {curl}")
                    download_result, download_error = await asyncio.to_thread(
                        self.parser._download_video_with_error, curl, local_filename
                    )
                    if not download_result or not os.path.exists(local_filename):
                        logger.error(f"Failed to download video from {curl}")
                        category, is_transient_api = classify_clip_error(download_error)
                        failure_reasons[category] += 1
                        if not is_transient_api:
                            recorded_status = db.trivia.record_clip_failure(
                                canonical_url, category, original_url=curl
                            )
                            if recorded_status == 'BENCHED':
                                benched_count += 1
                            else:
                                retry_queued_count += 1
                        if _is_recent_message(msg):
                            try:
                                await msg.add_reaction("❌")
                            except Exception:
                                pass
                        continue

                    # Upload to Files API (isolated per-clip so one failure doesn't abort the batch)
                    logger.info(f"Uploading clip {idx+1} to Gemini Files API")
                    uploaded_file = await asyncio.to_thread(
                        gemini_batch_client.files.upload,
                        file=local_filename,
                        config={'mime_type': 'video/mp4'}
                    )
                    uploaded_files.append(uploaded_file)

                    # Append to JSONL (Gemini Developer Batch API uses "key" for custom request IDs)
                    jsonl_obj = {"key": f"{canonical_url}|{msg.id}", "request": {"contents": [{"role": "user", "parts": [
                        {"fileData": {"fileUri": uploaded_file.uri, "mimeType": "video/mp4"}}, {"text": prompt}]}]}, }
                    jsonl_lines.append(json.dumps(jsonl_obj))
                    submitted_clips.append((msg, curl, canonical_url))
                except Exception as clip_err:
                    logger.error(f"Skipping clip {idx+1}/{queued_count} ({curl}) due to upload error: {clip_err}")
                    category, is_transient_api = classify_clip_error(str(clip_err))
                    failure_reasons[category] += 1
                    if not is_transient_api:
                        recorded_status = db.trivia.record_clip_failure(
                            canonical_url, category, original_url=curl
                        )
                        if recorded_status == 'BENCHED':
                            benched_count += 1
                        else:
                            retry_queued_count += 1
                finally:
                    if os.path.exists(local_filename):
                        try:
                            os.remove(local_filename)
                        except Exception:
                            pass

            if not jsonl_lines:
                failure_breakdown = _format_failure_summary(failure_reasons, retry_queued_count, benched_count)
                fail_msg = (
                    f"❌ **All {queued_count} clip(s) failed to download or upload.**\n"
                    f"{failure_breakdown}\n\n"
                    f"*Use `!benched_clips` to inspect or `!unbench_clips [filter]` to re-queue later.*"
                )
                if ctx:
                    await ctx.send(fail_msg)
                else:
                    scan_type = "Historical Backlog" if resume_from_state else "Recent Clips"
                    await self._notify_jam(f"🚨 **Automated Clip Scan Alert ({scan_type})**\n{fail_msg}")
                return found_count, 0

            # Create JSONL file
            jsonl_path = "temp/batch_requests.jsonl"
            with open(jsonl_path, "w") as f:
                f.write("\n".join(jsonl_lines))

            # Upload JSONL file
            jsonl_upload = await asyncio.to_thread(
                gemini_batch_client.files.upload,
                file=jsonl_path,
                config={'mime_type': 'application/jsonl'}
            )
            uploaded_files.append(jsonl_upload)

            # Start batch
            from ..config import GEMINI_BATCH_MODEL
            logger.info("Submitting batch job...")
            batch_job = await asyncio.to_thread(
                gemini_batch_client.batches.create,
                model=GEMINI_BATCH_MODEL,
                src=jsonl_upload.name
            )
            job_id = batch_job.name

            # Add ONLY actually-submitted clips to DB
            for msg, curl, canonical_url in submitted_clips:
                db.trivia.add_pending_batch_clip(canonical_url, "Batch Pending Video")
                db.trivia.update_clip_batch_job(canonical_url, job_id)

            msg = f"🚀 Batch Job {job_id} successfully submitted with {len(jsonl_lines)} clips!"
            remaining = total_unprocessed - len(jsonl_lines) - benched_count
            if remaining > 0:
                msg += f"\n📊 There are at least **{remaining}** more unprocessed clips in the current scan range."
            else:
                msg += f"\n✅ All clips in the current scan range have been processed."

            if failure_reasons:
                total_failed = sum(failure_reasons.values())
                failure_breakdown = _format_failure_summary(failure_reasons, retry_queued_count, benched_count)
                msg += f"\n\n⚠️ **Download/Upload Warnings ({total_failed} clip(s) failed):**\n{failure_breakdown}"

            logger.info(msg)
            if ctx:
                await ctx.send(msg)
            else:
                scan_type = "Historical Backlog" if resume_from_state else "Recent Clips"
                await self._notify_jam(f"🤖 **Automated Clip Scan ({scan_type})**\n{msg}")

            if os.path.exists(jsonl_path):
                os.remove(jsonl_path)

            # Update state
            if resume_from_state:
                if messages_scanned < search_limit:
                    # Reached the end of channel history - reset state for next cycle
                    logger.info("Batch submitted and reached beginning of channel history. Resetting clip scan state.")
                    if os.path.exists(state_file):
                        try:
                            os.remove(state_file)
                        except Exception as e:
                            logger.error(f"Error removing clip scan state file: {e}")
                elif oldest_message_id:
                    with open(state_file, 'w') as f:
                        json.dump({"last_scanned_message_id": oldest_message_id}, f)

            return found_count, len(jsonl_lines)

        except Exception as e:
            logger.error(f"Batch processing error: {e}")
            for uf in uploaded_files:
                try:
                    await asyncio.to_thread(gemini_batch_client.files.delete, name=uf.name)
                except Exception:
                    pass
            if ctx:
                await ctx.send(f"❌ Error creating batch: {str(e)[:200]}")
            else:
                try:
                    jam = await self.bot.fetch_user(JAM_USER_ID)
                    if jam:
                        await jam.send(
                            f"❌ **Automated Clip Batch Failed**\n"
                            f"Uploaded {len(submitted_clips)} clip(s) before error — rolled back uploaded files.\n"
                            f"**Error:** `{str(e)[:300]}`"
                        )
                except Exception as dm_err:
                    logger.error(f"Failed to DM JAM about batch failure: {dm_err}")
            return found_count, 0
        finally:
            self._batch_in_progress = False

    @commands.command(name="scan_clips")
    async def scan_clips(self, ctx, limit: int = 20):
        """[Admin] Scans the clips channel history for unprocessed clips backwards through time."""
        if ctx.author.id not in [JAM_USER_ID, JONESY_USER_ID]:
            await ctx.send("❌ Unauthorized.")
            return

        await self.process_backlog_batch(search_limit=2000, max_process=limit, ctx=ctx)

    @commands.command(name="scan_clips_dryrun")
    async def scan_clips_dryrun(self, ctx, limit: int = 20):
        """[Admin] Performs a dry run of the clip backlog scan without actually downloading or submitting to Gemini."""
        if ctx.author.id not in [JAM_USER_ID, JONESY_USER_ID]:
            await ctx.send("❌ Unauthorized.")
            return

        await self.process_backlog_batch(search_limit=2000, max_process=limit, ctx=ctx, dryrun=True)

    @commands.command(name="process_clips_live")
    async def process_clips_live(self, ctx, limit: int = 25):
        """[Admin] Actively processes unprocessed clips using the main live Gemini API client (promo credit)."""
        if ctx.author.id not in [JAM_USER_ID, JONESY_USER_ID]:
            await ctx.send("❌ Unauthorized.")
            return

        if limit < 1 or limit > 500:
            await ctx.send("❌ Please choose a limit between **1** and **500** clips per run (e.g. `!process_clips_live 100`).")
            return

        if self._live_processing_in_progress:
            await ctx.send("⏳ **Live clip processing is already running.** Please wait for the current run to finish.")
            return

        channel = self.bot.get_channel(self.target_channel_id)
        if not channel or not isinstance(channel, discord.TextChannel):
            await ctx.send("❌ Could not find clips channel.")
            return

        db = get_database()
        import time as _time

        self._live_processing_in_progress = True
        try:
            start_time = _time.monotonic()
            status_msg = await ctx.send(
                f"🎬 **Live Clip Processing Started**\n"
                f"Scanning <#{self.target_channel_id}> for up to **{limit}** unprocessed clip(s) using the main Gemini Live API..."
            )

            clips_to_process = []
            seen_urls: set[str] = set()
            total_unprocessed = 0

            async for message in channel.history(limit=5000):
                if message.author.bot:
                    continue
                match = self.url_pattern.search(message.content)
                if not match:
                    continue

                clip_url = match.group(0)
                canonical_url = canonicalize_clip_url(clip_url)
                if canonical_url in seen_urls:
                    continue
                seen_urls.add(canonical_url)

                if not db.trivia.clip_lore_exists(canonical_url):
                    total_unprocessed += 1
                    if len(clips_to_process) < limit:
                        clips_to_process.append((message, clip_url, canonical_url))

            if not clips_to_process:
                await status_msg.edit(content="✅ **No unprocessed clips found** in the last 5,000 messages!")
                return

            completed = 0
            unprocessable = 0
            failed = 0
            consecutive_failures = 0
            MAX_CONSECUTIVE_FAILURES = 10
            stopped_early = False
            processed_so_far = 0
            failure_reasons: Counter = Counter()
            retry_queued_count = 0
            benched_count = 0

            for idx, (msg, clip_url, canonical_url) in enumerate(clips_to_process, start=1):
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    stopped_early = True
                    break

                processed_so_far = idx
                try:
                    ok = await self.parser.process_clip(clip_url, msg, is_batch=False)
                    if ok and db.trivia.is_clip_completed(canonical_url):
                        completed += 1
                        consecutive_failures = 0
                        # Only react on recent clips (<24h) so old backlog runs don't spam clip posters
                        if _is_recent_message(msg):
                            try:
                                await msg.add_reaction("✅")
                                if self.bot.user:
                                    await msg.remove_reaction("👀", self.bot.user)
                                    await msg.remove_reaction("❌", self.bot.user)
                            except Exception:
                                pass
                    elif ok:
                        unprocessable += 1
                        consecutive_failures = 0
                        if _is_recent_message(msg):
                            try:
                                await msg.add_reaction("❌")
                                if self.bot.user:
                                    await msg.remove_reaction("👀", self.bot.user)
                            except Exception:
                                pass
                    else:
                        failed += 1
                        consecutive_failures += 1
                        category, is_transient_api = classify_clip_error(self.parser.last_error)
                        failure_reasons[category] += 1
                        if not is_transient_api:
                            recorded_status = db.trivia.record_clip_failure(
                                canonical_url, category, original_url=clip_url
                            )
                            if recorded_status == 'BENCHED':
                                benched_count += 1
                            else:
                                retry_queued_count += 1
                except Exception as clip_err:
                    logger.error(f"Live clip processing error for {clip_url}: {clip_err}")
                    failed += 1
                    consecutive_failures += 1
                    category, is_transient_api = classify_clip_error(str(clip_err))
                    failure_reasons[category] += 1
                    if not is_transient_api:
                        recorded_status = db.trivia.record_clip_failure(
                            canonical_url, category, original_url=clip_url
                        )
                        if recorded_status == 'BENCHED':
                            benched_count += 1
                        else:
                            retry_queued_count += 1

                # Update progress every 5 clips
                if idx % 5 == 0 and idx < len(clips_to_process):
                    elapsed = int(_time.monotonic() - start_time)
                    try:
                        await status_msg.edit(
                            content=(
                                f"🎬 **Live Clip Processing In Progress...** ({idx}/{len(clips_to_process)})\n"
                                f"• ✅ Completed: **{completed}** | ⚠️ Unprocessable: **{unprocessable}** | ❌ Failed: **{failed}**\n"
                                f"• Elapsed: **{elapsed}s**"
                            )
                        )
                    except Exception:
                        pass

                # Brief pause so Ash stays responsive to live Discord chat
                if idx < len(clips_to_process):
                    await asyncio.sleep(1.5)

            elapsed_total = _time.monotonic() - start_time
            mins, secs = divmod(int(elapsed_total), 60)
            avg_sec = elapsed_total / max(1, processed_so_far)
            remaining = max(0, total_unprocessed - completed - unprocessable - benched_count)
            circuit_note = (
                f"\n⚠️ **Stopped early:** Hit {MAX_CONSECUTIVE_FAILURES} consecutive failures.\n"
                if stopped_early else ""
            )
            failure_section = ""
            if failure_reasons:
                failure_section = "\n\n📋 **Failure Breakdown:**\n" + _format_failure_summary(
                    failure_reasons, retry_queued_count, benched_count
                )

            await status_msg.edit(
                content=(
                    f"✅ **Live Clip Processing Complete**\n\n"
                    f"• **Processed:** {processed_so_far} clip(s) in **{mins}m {secs}s** (~{avg_sec:.1f}s/clip)\n"
                    f"• ✅ **Completed:** {completed}\n"
                    f"• ⚠️ **Unprocessable (dud):** {unprocessable}\n"
                    f"• ❌ **Failed:** {failed}\n"
                    f"• 📊 **Remaining unprocessed (in last 5,000 msgs):** {remaining}"
                    f"{circuit_note}{failure_section}\n\n"
                    f"*Token usage has been logged and will appear in tomorrow's 08:00 Daily System Report.*"
                )
            )
        finally:
            self._live_processing_in_progress = False

    @commands.command(name="benched_clips")
    async def benched_clips(self, ctx):
        """[Admin] View counts and failure reasons for benched or retry-pending clips."""
        if ctx.author.id not in [JAM_USER_ID, JONESY_USER_ID]:
            await ctx.send("❌ Unauthorized.")
            return

        db = get_database()
        summary = db.trivia.get_benched_clips_summary()
        benched = summary.get("benched", 0)
        retry_pending = summary.get("retry_pending", 0)
        reasons = summary.get("reasons", {})

        if benched == 0 and retry_pending == 0:
            await ctx.send("✅ There are currently **0** benched or retry-pending clips.")
            return

        lines = [
            "📋 **Benched & Retry-Pending Clips**",
            f"• 🪑 **Benched (ignored):** {benched}",
            f"• 🔁 **Retry Pending (1 retry left):** {retry_pending}",
        ]
        if reasons:
            lines.append("\n**Reasons:**")
            for reason, count in reasons.items():
                lines.append(f"  • {count}× {reason}")
        lines.append("\n*Use `!unbench_clips all` (or `!unbench_clips youtube` / `!unbench_clips twitch`) to re-queue them.*")
        await ctx.send("\n".join(lines))

    @commands.command(name="unbench_clips")
    async def unbench_clips(self, ctx, url_filter: str = "all"):
        """[Admin] Re-queue benched/retry-pending clips (filter: all, youtube, twitch, or substring)."""
        if ctx.author.id not in [JAM_USER_ID, JONESY_USER_ID]:
            await ctx.send("❌ Unauthorized.")
            return

        db = get_database()
        cleared = db.trivia.unbench_clips(url_filter=url_filter)
        filter_label = "all benched/retry-pending" if url_filter.lower() == "all" else f"matching `{url_filter}`"
        await ctx.send(f"♻️ Cleared **{cleared}** clip(s) ({filter_label}). They will be picked up on the next scan.")

    @commands.command(name="reset_clips")
    async def reset_clips(self, ctx):
        """[Admin] Deletes all clip lore from the database so they can be re-processed."""
        if ctx.author.id not in [JAM_USER_ID, JONESY_USER_ID]:
            await ctx.send("❌ Unauthorized.")
            return

        db = get_database()
        try:
            conn = db.get_connection()
            cursor = conn.cursor()  # type: ignore
            cursor.execute("DELETE FROM clip_lore")
            deleted_count = cursor.rowcount
            conn.commit()  # type: ignore
            conn.close()  # type: ignore

            await ctx.send(f"✅ **Database Reset:** Successfully deleted **{deleted_count}** processed clips from the database.\n"
                           f"They will be picked up as 'new' clips and re-processed using the strict formatting rules on the next scan!")
        except Exception as e:
            logger.error(f"Error resetting clips: {e}")
            await ctx.send(f"❌ Error resetting clips: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(ClipTriviaCog(bot))
