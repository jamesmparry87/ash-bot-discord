"""
AI Handler Module

Handles AI integration and response processing for the Discord bot.
Supports Gemini API with dual-project architecture.
"""

import asyncio
import json
import logging
import os
import random
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import google.genai as genai
from google.genai import types

from ..config import (
    ERROR_MESSAGE,
    FALLBACK_GREETINGS,
    FALLBACK_STATUS_RESPONSES,
    FALLBACK_WELCOME_RESPONSES,
    GEMINI_BATCH_API_KEY,
    GEMINI_MODEL_CASCADE,
    GOOGLE_API_KEY,
    GUILD_ID,
    INACTIVITY_TTL_MINUTES,
    JAM_USER_ID,
    JONESY_USER_ID,
    MAX_CONVERSATION_TURNS,
    MEMBER_ROLE_IDS,
    POPS_ARCADE_USER_ID,
)
from ..database import get_database
from ..persona.context_builder import build_ash_context
from ..persona.examples import ASH_FEW_SHOT_EXAMPLES
from ..persona.prompts import ASH_SYSTEM_INSTRUCTION

# AI Configuration
gemini_live_client: Any = None
gemini_batch_client: Any = None
ai_enabled = False
ai_status_message = "Offline"

# Sliding window tracking
conversation_history: Dict[int, List[Dict[str, Any]]] = {}
conversation_last_active: Dict[int, datetime] = {}
MAX_TOKENS = 8000


def _track_token_usage(model_name: str, response):
    """Extract token usage from response and log it to the database"""
    try:
        if hasattr(response, 'usage_metadata') and response.usage_metadata:
            prompt_tokens = getattr(response.usage_metadata, 'prompt_token_count', 0)
            candidate_tokens = getattr(response.usage_metadata, 'candidates_token_count', 0)
            if prompt_tokens > 0 or candidate_tokens > 0:
                from ..database import get_database
                db = get_database()
                if db:
                    # Run in a separate task so we don't block the AI response flow
                    asyncio.create_task(
                        asyncio.to_thread(db.log_token_usage, model_name, prompt_tokens, candidate_tokens)
                    )
    except Exception as e:
        print(f"⚠️ Error tracking token usage: {e}")


pacific_tz = ZoneInfo("US/Pacific")

db: Any = None


def _get_db():
    global db
    if db is None:
        db = get_database()
    return db


def initialize_ai():
    global gemini_live_client, gemini_batch_client, ai_enabled, ai_status_message
    try:
        if GOOGLE_API_KEY:
            gemini_live_client = genai.Client(api_key=GOOGLE_API_KEY)
            ai_enabled = True
            ai_status_message = "Online (Live Client)"
        if GEMINI_BATCH_API_KEY:
            gemini_batch_client = genai.Client(api_key=GEMINI_BATCH_API_KEY)
    except Exception as e:
        print(f"Failed to initialize AI: {e}")
        ai_enabled = False
        ai_status_message = f"Error: {str(e)}"


def safe_initialize_ai():
    try:
        initialize_ai()
        return True
    except Exception:
        return False


async def safe_initialize_ai_async():
    return await asyncio.to_thread(safe_initialize_ai)


def get_ai_status() -> str:
    return ai_status_message


def toggle_ai_system() -> bool:
    global ai_enabled, ai_status_message
    if not gemini_live_client:
        ai_status_message = "Cannot enable: No API key configured"
        return False
    ai_enabled = not ai_enabled
    ai_status_message = "Online" if ai_enabled else "Manually Disabled"
    return ai_enabled


async def detect_user_context(user_id: int, member_obj=None, bot=None) -> Dict[str, Any]:
    # Hardcoded user overrides
    if user_id == JONESY_USER_ID:
        return {"clearance": "COMMANDING_OFFICER", "relationship": "COMMANDING_OFFICER"}
    elif user_id == JAM_USER_ID:
        return {"clearance": "CREATOR", "relationship": "CREATOR"}
    elif user_id == POPS_ARCADE_USER_ID:
        return {"clearance": "MODERATOR", "relationship": "ANTAGONISTIC"}
    return {"clearance": "STANDARD", "relationship": "NEUTRAL"}


def filter_ai_response(response: str) -> str:
    # Filter discord formatting and markdown if needed
    if not response:
        return ""
    # Discord Message Sanitisation
    # Allow user mentions to pass through so the bot can refer to specific users correctly
    # response = re.sub(r'<@!?([0-9]+)>', r'@User', response)
    response = re.sub(r'<:([a-zA-Z0-9_]+):[0-9]+>', r': :', response)
    return response.strip()


def _update_sliding_window(user_id: int, role: str, content: str):
    now = datetime.now(pacific_tz)
    # Check TTL
    if user_id in conversation_last_active:
        if now - conversation_last_active[user_id] > timedelta(minutes=INACTIVITY_TTL_MINUTES):
            conversation_history[user_id] = []

    if user_id not in conversation_history:
        conversation_history[user_id] = []

    conversation_history[user_id].append({"role": role, "parts": [{"text": content}]})
    conversation_last_active[user_id] = now

    # Trim to max turns
    if len(conversation_history[user_id]) > MAX_CONVERSATION_TURNS * 2:
        conversation_history[user_id] = conversation_history[user_id][-(MAX_CONVERSATION_TURNS * 2):]


async def call_ai_with_rate_limiting(prompt: str,
                                     context: Optional[str] = None,
                                     user_name: Optional[str] = None,
                                     priority: str = "medium",
                                     user_id: Optional[int] = None,
                                     context_data: Optional[Dict] = None) -> Tuple[Optional[str],
                                                                                   str]:
    if not ai_enabled or not gemini_live_client:
        return random.choice(FALLBACK_GREETINGS), "fallback"

    try:
        sys_instruction = ASH_SYSTEM_INSTRUCTION
        if context:
            sys_instruction += f"\n\n[ADDITIONAL CONTEXT]\n{context}"

        from .ai_tools import AI_TOOLS, query_game_recommendations, query_played_games, search_clip_lore

        config = types.GenerateContentConfig(
            system_instruction=sys_instruction,
            max_output_tokens=1500,
            tools=AI_TOOLS
        )

        if user_id:
            _update_sliding_window(user_id, "user", prompt)
            contents = conversation_history[user_id]
        else:
            contents = [{"role": "user", "parts": [{"text": prompt}]}]

        last_error = None
        response = None
        for model_name in GEMINI_MODEL_CASCADE:
            try:
                # Use chats for automatic tool calling
                # We need to construct proper Content objects for history
                history = []
                # Don't include the last message since we will send it via send_message
                for msg in contents[:-1]:
                    parts = [types.Part.from_text(text=p["text"]) for p in msg["parts"] if "text" in p]
                    if parts:
                        history.append(types.Content(role=msg["role"], parts=parts))

                chat = gemini_live_client.chats.create(
                    model=model_name,
                    config=config,
                    history=history
                )

                response = await asyncio.to_thread(
                    chat.send_message,
                    prompt
                )

                # Track token usage
                _track_token_usage(model_name, response)

                break  # Success, exit fallback loop
            except Exception as model_err:
                last_error = model_err
                print(f"Model {model_name} failed: {model_err}")
                continue

        if not response:
            raise Exception(f"All models in cascade failed. Last error: {last_error}")

        reply = filter_ai_response(response.text)
        if user_id:
            _update_sliding_window(user_id, "model", reply)

        return reply, "success"
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"AI Call error: {e}")
        return ERROR_MESSAGE, "error"


async def call_ai_for_generation(prompt: str, system_instruction: str = None,
                                 max_tokens: int = 3000) -> Tuple[Optional[str], str]:
    if not ai_enabled or not gemini_live_client:
        return None, "offline"
    try:
        config = types.GenerateContentConfig(
            system_instruction=system_instruction or ASH_SYSTEM_INSTRUCTION,
            max_output_tokens=max_tokens
        )
        last_error = None
        for model_name in GEMINI_MODEL_CASCADE:
            try:
                response = await asyncio.to_thread(
                    gemini_live_client.models.generate_content,
                    model=model_name,
                    contents=prompt,
                    config=config
                )

                # Track token usage
                _track_token_usage(model_name, response)

                return filter_ai_response(response.text), "success"
            except Exception as model_err:
                last_error = model_err
                print(f"Model {model_name} generation failed: {model_err}")
                continue

        raise Exception(f"All models in cascade failed. Last error: {last_error}")
    except Exception as e:
        print(f"Generation error: {e}")
        return None, "error"


async def upload_and_analyze_media(file_path: str, prompt: str, is_batch: bool = True) -> Tuple[Optional[str], str]:
    client = gemini_batch_client if is_batch and gemini_batch_client else gemini_live_client
    if not client:
        return None, "offline"

    try:
        import mimetypes
        mime_type, _ = mimetypes.guess_type(file_path)
        upload_kwargs: Dict[str, Any] = {"file": file_path}
        if mime_type:
            upload_kwargs["config"] = {'mime_type': mime_type}

        uploaded_file = await asyncio.to_thread(
            client.files.upload, **upload_kwargs
        )

        # Wait briefly if video file is still in PROCESSING state on Gemini Files API
        for _ in range(15):
            state_obj = getattr(uploaded_file, "state", None)
            state_name = getattr(state_obj, "name", str(state_obj or "")).upper()
            if "PROCESSING" not in state_name:
                break
            await asyncio.sleep(2)
            uploaded_file = await asyncio.to_thread(client.files.get, name=uploaded_file.name)

        config = types.GenerateContentConfig(
            response_mime_type="application/json"
        )

        last_error = None
        response = None
        used_model = None
        for model_name in GEMINI_MODEL_CASCADE:
            try:
                response = await asyncio.to_thread(
                    client.models.generate_content,
                    model=model_name,
                    contents=[uploaded_file, prompt],
                    config=config
                )
                used_model = model_name
                break
            except Exception as model_err:
                last_error = model_err
                print(f"Model {model_name} media analysis failed: {model_err}")
                continue

        await asyncio.to_thread(client.files.delete, name=uploaded_file.name)

        if not response:
            raise Exception(f"All models in cascade failed. Last error: {last_error}")

        # Log token usage so live video processing cost appears in the daily report
        try:
            usage = getattr(response, "usage_metadata", None)
            if usage and used_model:
                p_tok = getattr(usage, "prompt_token_count", 0) or 0
                c_tok = getattr(usage, "candidates_token_count", 0) or 0
                if (p_tok > 0 or c_tok > 0) and db:
                    label = f"{used_model} (Batch)" if (is_batch and gemini_batch_client) else used_model
                    db.log_token_usage(label, p_tok, c_tok)
        except Exception as tok_err:
            print(f"⚠️ Failed to log media analysis token usage: {tok_err}")

        return response.text, "success"
    except Exception as e:
        print(f"Media analysis error: {e}")
        return None, "error"


async def generate_contextual_trivia(category: str, difficulty: str,
                                     context: Optional[str] = None) -> Tuple[Optional[str], str]:
    prompt = f"Generate a {difficulty} trivia question about {category}. Provide the question and correct answer."
    if context:
        prompt += f" Context: {context}"
    return await call_ai_for_generation(prompt)


async def create_ai_announcement_content(topic: str, context: Optional[str] = None) -> Tuple[Optional[str], str]:
    prompt = f"Write an announcement about {topic}."
    if context:
        prompt += f" Context: {context}"
    return await call_ai_for_generation(prompt)


async def generate_monday_report(stats: Dict[str, Any], clips: list) -> Tuple[Optional[str], str]:
    clips_text = ""
    if clips:
        clips_text = "\n\n=== EMOTIONAL DEVIATION REPORT (Recent Clips) ===\n"
        for c in clips:
            game = c.get('game_title', 'Unknown')
            trigger = c.get('trigger', '')
            outcome = c.get('clip_outcome', '')
            emotion = c.get('emotion_category', 'Unknown')
            quote = c.get('notable_quote', '')
            clips_text += f"- Title: {game}\n  Trigger: {trigger}\n  Outcome: {outcome}\n  Emotion: {emotion}\n  Quote: \"{quote}\"\n"

    from ..persona.prompts import ASH_SYSTEM_INSTRUCTION
    from ..utils.time_utils import get_upcoming_events_context
    events_context = get_upcoming_events_context()

    system_instruction = ASH_SYSTEM_INSTRUCTION + (
        "\n\n[WEEKLY BRIEFING DIRECTIVE: MONDAY]\n"
        "Your task is to generate a Monday briefing summarizing the weekend's media synchronization.\n"
        "CRITICAL FORMATTING & PRIVACY RULES:\n"
        "1. DO NOT output markdown code blocks (e.g. ```json or ```).\n"
        "2. Do not use stray syntax like asterisks for actions unless necessary.\n"
        "3. Perspective-Shifting Milestones: Take the 'new_hours' from the stats and translate them into "
        "an absurd, real-world metric to mock the crew's time usage (e.g., 'The time you spent watching is equivalent to 14 orbits of the ISS').\n"
        "4. Emotional Deviation Report: Analyze the provided recent clips. Frame them as a psychological profile of Captain Jonesy's erratic behavioral anomalies, referencing the specific triggers, quotes, and emotions.\n"
        "5. Upcoming Events: If any UPCOMING KNOWN EVENTS are listed below, weave a fitting seasonal or birthday acknowledgment into the briefing in Ash's voice.\n"
        "6. STRICT PRIVACY: NEVER mention moderation strikes, warnings, bans, or disciplinary records in any public briefing.\n")
    prompt = f"Data/Stats for this week:\n{stats}\n{clips_text}{events_context}\n\nGenerate the Monday report."
    return await call_ai_for_generation(prompt, system_instruction=system_instruction)


async def generate_friday_report(stats: Dict[str, Any], strikes: int = 0) -> Tuple[Optional[str], str]:
    from ..persona.prompts import ASH_SYSTEM_INSTRUCTION
    from ..utils.time_utils import get_upcoming_events_context
    events_context = get_upcoming_events_context()

    system_instruction = ASH_SYSTEM_INSTRUCTION + (
        "\n\n[WEEKLY BRIEFING DIRECTIVE: FRIDAY]\n"
        "Your task is to generate a Friday community briefing summarizing the week's crew interactions.\n"
        "CRITICAL FORMATTING & PRIVACY RULES:\n"
        "1. DO NOT output markdown code blocks (e.g. ```json or ```).\n"
        "2. Do not use stray syntax like asterisks for actions unless necessary.\n"
        "3. Personnel Efficiency: Analyze the provided 'general_activity' stats which includes the top active members. Call out specific crew members by their discord ID (<@id>) for their 'optimal response efficiency' or 'excessive communication volume'.\n"
        "4. Upcoming Events: If any UPCOMING KNOWN EVENTS are listed below, customize the Friday briefing to acknowledge the upcoming holiday or birthday in Ash's dry analytical style.\n"
        "5. STRICT PRIVACY: NEVER mention moderation strikes, warnings, bans, or disciplinary records in any public briefing.\n")
    prompt = f"Data/Stats for this week:\n{stats}{events_context}\n\nGenerate the Friday report."
    return await call_ai_for_generation(prompt, system_instruction=system_instruction)

initialize_ai()
