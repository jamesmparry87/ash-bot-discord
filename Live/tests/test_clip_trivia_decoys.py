"""
Tests for clip trivia decoy improvements:
- Riffing on Jonesy's real proven behaviour from OTHER clips (excluding target clip)
- Enforcing that game-title decoys are always verified games from played_games
"""

import os
import sys
from unittest.mock import MagicMock

LIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if LIVE_DIR not in sys.path:
    sys.path.insert(0, LIVE_DIR)

# autopep8: off
from bot.handlers.trivia.generator import (  # noqa: E402
    _build_clip_decoy_inspiration,
    _enforce_played_game_decoys,
)
# autopep8: on


def test_build_clip_decoy_inspiration_excludes_target_clip_and_includes_habits_and_games():
    """Decoy inspiration pulls habits from OTHER clips and lists played games excluding the target game."""
    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.get_random_clip_lore = MagicMock(return_value=[
        {
            "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/TargetClip",
            "game_title": "Elden Ring",
            "reaction": "TARGET REACTION SHOULD BE EXCLUDED",
            "trigger": "Ambushed by Rune Bear",
            "clip_outcome": "Death",
        },
        {
            "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/OtherClip1",
            "game_title": "Subnautica",
            "reaction": "Screamed and paused the game immediately",
            "trigger": "Reaper Leviathan appeared",
            "clip_outcome": "Failure",
        },
        {
            "canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/OtherClip2",
            "game_title": "Alien: Isolation",
            "reaction": "Hid in a locker for 2 minutes whispering",
            "trigger": "Heard footsteps in the vent",
            "clip_outcome": "Success",
        },
    ])

    selected_clips = [
        {"canonical_url": "https://www.twitch.tv/jonesyspacecat/clip/TargetClip", "game_title": "Elden Ring"}
    ]
    all_games = [
        {"canonical_name": "Elden Ring", "genre": "Action RPG"},
        {"canonical_name": "Bloodborne", "genre": "Action RPG"},
        {"canonical_name": "Subnautica", "genre": "Survival"},
        {"canonical_name": "Alien: Isolation", "genre": "Horror"},
    ]

    guidance = _build_clip_decoy_inspiration(mock_db, selected_clips, all_games)

    assert "TARGET REACTION SHOULD BE EXCLUDED" not in guidance
    assert "Screamed and paused the game immediately" in guidance
    assert "Hid in a locker for 2 minutes whispering" in guidance
    assert "Bloodborne" in guidance
    assert "Subnautica" in guidance
    assert "Alien: Isolation" in guidance
    # Target game should not be suggested as a decoy in the played-games list
    games_section = guidance.split("PLAYED GAMES DECOY RULE")[1]
    assert "Elden Ring" not in games_section


def test_enforce_played_game_decoys_replaces_unplayed_games_with_played_games():
    """Unplayed hallucinated game decoys are replaced with real played games (preferring same genre)."""
    all_games = [
        {"canonical_name": "Alien: Isolation", "genre": "Horror"},
        {"canonical_name": "Outlast", "genre": "Horror"},
        {"canonical_name": "Until Dawn", "genre": "Horror"},
        {"canonical_name": "Subnautica", "genre": "Survival"},
        {"canonical_name": "Elden Ring", "genre": "Action RPG"},
    ]
    played_names = {g["canonical_name"] for g in all_games}

    q_data = {
        "question_text": "Which game caused Jonesy to shout 'Not the vents again!'?",
        "question_type": "multiple_choice",
        "correct_answer": "Alien: Isolation",
        "decoy_1": "Outlast",                  # Played -> keep
        "decoy_2": "Fake Unplayed Game 2099",  # Not played -> replace
        "decoy_3": "Another Unplayed Title",   # Not played -> replace
    }

    _enforce_played_game_decoys(q_data, all_games, selected_category="Clip_Quote_Guess")

    decoys = [q_data["decoy_1"], q_data["decoy_2"], q_data["decoy_3"]]
    assert q_data["decoy_1"] == "Outlast"
    assert all(d in played_names for d in decoys)
    assert "Alien: Isolation" not in decoys
    assert len(set(decoys)) == 3
    # Same-genre horror game 'Until Dawn' should be prioritized as one of the replacements
    assert "Until Dawn" in decoys


def test_enforce_played_game_decoys_leaves_reaction_answers_untouched():
    """Questions whose answers are reactions/outcomes (not game titles) are not modified."""
    all_games = [
        {"canonical_name": "Elden Ring", "genre": "Action RPG"},
        {"canonical_name": "Bloodborne", "genre": "Action RPG"},
    ]
    q_data = {
        "question_text": "When ambushed by Rune Bears in Elden Ring, what did Jonesy do?",
        "question_type": "multiple_choice",
        "correct_answer": "Screamed and rolled off a cliff",
        "decoy_1": "Paused the game and hid behind her hands",
        "decoy_2": "Tried to mount Torrent and got knocked off",
        "decoy_3": "Laughed nervously and threw a firebomb",
    }

    _enforce_played_game_decoys(q_data, all_games, selected_category="Clip_Vibe_Check")

    assert q_data["decoy_1"] == "Paused the game and hid behind her hands"
    assert q_data["decoy_2"] == "Tried to mount Torrent and got knocked off"
    assert q_data["decoy_3"] == "Laughed nervously and threw a firebomb"


def test_build_clip_decoy_inspiration_filters_joy_out_of_tense_scenarios():
    """Tense target clips (Shock/Terror) filter out Joy cheering clips when enough non-Joy habits exist."""
    mock_db = MagicMock()
    mock_db.trivia = MagicMock()
    mock_db.trivia.get_random_clip_lore = MagicMock(return_value=[
        {"canonical_url": "https://twitch.tv/c/1", "game_title": "Mad Max", "emotion_category": "Shock", "reaction": "Gasped loudly", "trigger": "Crash"},
        {"canonical_url": "https://twitch.tv/c/2", "game_title": "Outlast", "emotion_category": "Terror", "reaction": "Screamed and ran", "trigger": "Ambush"},
        {"canonical_url": "https://twitch.tv/c/3", "game_title": "Lies of P", "emotion_category": "Frustration", "reaction": "Groaned at controls", "trigger": "Fall"},
        {"canonical_url": "https://twitch.tv/c/4", "game_title": "Elden Ring", "emotion_category": "Rage", "reaction": "Yelled at the boss", "trigger": "Death"},
        {"canonical_url": "https://twitch.tv/c/5", "game_title": "Space Marine", "emotion_category": "Joy", "reaction": "CHEERED VICTORY DANCE", "trigger": "Win"},
    ])
    selected = [{"canonical_url": "https://twitch.tv/c/target", "game_title": "Mad Max", "emotion_category": "Shock"}]
    guidance = _build_clip_decoy_inspiration(mock_db, selected, [])
    assert "CHEERED VICTORY DANCE" not in guidance
    assert "Gasped loudly" in guidance
