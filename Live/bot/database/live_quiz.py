"""
Live Quiz Database Module - Packs & Live Session Persistence

Manages PostgreSQL storage for:
- quiz_packs: Pre-generated quiz packs (JSONB)
- quiz_live_sessions: Persistent live quiz state (JSONB) for restart-safe hosting
"""

import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class LiveQuizDatabase:
    """Database operations for the Mod & Creator Live Quiz system."""

    def __init__(self, db_manager):
        self.db = db_manager

    # =========================================================================
    # QUIZ PACKS CRUD
    # =========================================================================

    def save_pack(
        self,
        pack_id: str,
        title: str,
        pack_data: Dict[str, Any],
        created_by: Optional[int] = None,
    ) -> bool:
        """Insert or update a quiz pack (JSONB)."""
        conn = self.db.get_connection()
        if not conn:
            return False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO quiz_packs (pack_id, title, pack_data, created_by, updated_at)
                    VALUES (%s, %s, %s::jsonb, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (pack_id) DO UPDATE SET
                        title = EXCLUDED.title,
                        pack_data = EXCLUDED.pack_data,
                        created_by = COALESCE(EXCLUDED.created_by, quiz_packs.created_by),
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (pack_id, title, json.dumps(pack_data), created_by),
                )
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to save quiz pack '{pack_id}': {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    def get_pack(self, pack_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single quiz pack by pack_id."""
        conn = self.db.get_connection()
        if not conn:
            return None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT pack_id, title, pack_data, created_by, created_at, updated_at
                    FROM quiz_packs
                    WHERE pack_id = %s
                    """,
                    (pack_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                result = dict(row)
                if isinstance(result.get("pack_data"), str):
                    result["pack_data"] = json.loads(result["pack_data"])
                return result
        except Exception as e:
            logger.error(f"Failed to fetch quiz pack '{pack_id}': {e}")
            return None
        finally:
            conn.close()

    def list_packs(self) -> List[Dict[str, Any]]:
        """List all stored quiz packs (metadata only, no spoiler content)."""
        conn = self.db.get_connection()
        if not conn:
            return []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT pack_id, title,
                           COALESCE(jsonb_array_length(pack_data->'questions'), 0) AS question_count,
                           created_by, created_at, updated_at
                    FROM quiz_packs
                    ORDER BY updated_at DESC
                    """
                )
                return [dict(r) for r in cur.fetchall()]
        except Exception as e:
            logger.error(f"Failed to list quiz packs: {e}")
            return []
        finally:
            conn.close()

    def delete_pack(self, pack_id: str) -> bool:
        """Delete a quiz pack by pack_id."""
        conn = self.db.get_connection()
        if not conn:
            return False
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM quiz_packs WHERE pack_id = %s", (pack_id,))
                deleted = cur.rowcount > 0
                conn.commit()
                return deleted
        except Exception as e:
            logger.error(f"Failed to delete quiz pack '{pack_id}': {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    # =========================================================================
    # LIVE QUIZ SESSIONS CRUD
    # =========================================================================

    def create_session(
        self,
        session_id: str,
        pack_id: str,
        channel_id: int,
        guild_id: Optional[int],
        state_data: Dict[str, Any],
    ) -> bool:
        """Create a new active live quiz session in Postgres."""
        conn = self.db.get_connection()
        if not conn:
            return False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO quiz_live_sessions
                        (session_id, pack_id, guild_id, channel_id, status, state_data, updated_at)
                    VALUES (%s, %s, %s, %s, 'active', %s::jsonb, CURRENT_TIMESTAMP)
                    """,
                    (session_id, pack_id, guild_id, channel_id, json.dumps(state_data)),
                )
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to create live quiz session '{session_id}': {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    def get_active_session(self, channel_id: int) -> Optional[Dict[str, Any]]:
        """Get the currently active live quiz session for a channel (or DM)."""
        conn = self.db.get_connection()
        if not conn:
            return None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, pack_id, guild_id, channel_id, status,
                           state_data, created_at, updated_at
                    FROM quiz_live_sessions
                    WHERE channel_id = %s AND status = 'active'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (channel_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                result = dict(row)
                if isinstance(result.get("state_data"), str):
                    result["state_data"] = json.loads(result["state_data"])
                return result
        except Exception as e:
            logger.error(f"Failed to fetch active quiz session for channel {channel_id}: {e}")
            return None
        finally:
            conn.close()

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Get a live quiz session by its session_id."""
        conn = self.db.get_connection()
        if not conn:
            return None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, pack_id, guild_id, channel_id, status,
                           state_data, created_at, updated_at
                    FROM quiz_live_sessions
                    WHERE session_id = %s
                    """,
                    (session_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                result = dict(row)
                if isinstance(result.get("state_data"), str):
                    result["state_data"] = json.loads(result["state_data"])
                return result
        except Exception as e:
            logger.error(f"Failed to fetch quiz session '{session_id}': {e}")
            return None
        finally:
            conn.close()

    def update_session_state(
        self,
        session_id: str,
        state_data: Dict[str, Any],
        status: Optional[str] = None,
    ) -> bool:
        """Persist updated live session state (and optional status change)."""
        conn = self.db.get_connection()
        if not conn:
            return False
        try:
            with conn.cursor() as cur:
                if status:
                    cur.execute(
                        """
                        UPDATE quiz_live_sessions
                        SET state_data = %s::jsonb,
                            status = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE session_id = %s
                        """,
                        (json.dumps(state_data), status, session_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE quiz_live_sessions
                        SET state_data = %s::jsonb,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE session_id = %s
                        """,
                        (json.dumps(state_data), session_id),
                    )
                updated = cur.rowcount > 0
                conn.commit()
                return updated
        except Exception as e:
            logger.error(f"Failed to update quiz session '{session_id}': {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    def list_active_sessions(self) -> List[Dict[str, Any]]:
        """List all currently active live quiz sessions (used on bot startup recovery)."""
        conn = self.db.get_connection()
        if not conn:
            return []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, pack_id, guild_id, channel_id, status,
                           state_data, created_at, updated_at
                    FROM quiz_live_sessions
                    WHERE status = 'active'
                    ORDER BY created_at DESC
                    """
                )
                rows = []
                for r in cur.fetchall():
                    item = dict(r)
                    if isinstance(item.get("state_data"), str):
                        item["state_data"] = json.loads(item["state_data"])
                    rows.append(item)
                return rows
        except Exception as e:
            logger.error(f"Failed to list active quiz sessions: {e}")
            return []
        finally:
            conn.close()
