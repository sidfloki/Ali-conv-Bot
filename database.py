"""Thread-safe SQLite persistence layer for users, settings, and TTS history."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from config import Config, normalize_channel


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


class Database:
    """Manages SQLite persistence with a re-entrant lock for multi-thread safety."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.db_path = Path(config.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self._seed_defaults()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    is_banned INTEGER NOT NULL DEFAULT 0,
                    selected_voice_id TEXT NOT NULL DEFAULT '',
                    selected_voice_name TEXT NOT NULL DEFAULT '',
                    selected_model_id TEXT NOT NULL DEFAULT 'eleven_multilingual_v2',
                    stability REAL NOT NULL DEFAULT 0.5,
                    similarity_boost REAL NOT NULL DEFAULT 0.75,
                    style REAL NOT NULL DEFAULT 0.0,
                    use_speaker_boost INTEGER NOT NULL DEFAULT 1,
                    total_conversions INTEGER NOT NULL DEFAULT 0,
                    total_characters INTEGER NOT NULL DEFAULT 0,
                    joined_at TEXT NOT NULL,
                    last_active_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    voice_id TEXT NOT NULL,
                    voice_name TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL,
                    text_preview TEXT NOT NULL,
                    char_count INTEGER NOT NULL DEFAULT 0,
                    chunks_count INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'success',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_conversions_user_created
                    ON conversions (user_id, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_users_last_active
                    ON users (last_active_at DESC);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_states (
                    user_id INTEGER PRIMARY KEY,
                    state TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _seed_defaults(self) -> None:
        now = _iso_now()
        defaults = {
            "required_channel": self.config.required_channel,
            "forced_sub_enabled": "1" if self.config.forced_sub_enabled else "0",
            "db_admin_ids": json.dumps([]),
        }
        with self._session() as conn:
            for key, value in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, now),
                )

    def ping(self) -> bool:
        try:
            with self._session() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    # --- Settings & Admins ---

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._session() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = _iso_now()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def get_required_channel_info(self) -> Tuple[str | int, str, str]:
        """Return (api_chat_id, public_url, display_label)."""
        raw = self.get_setting("required_channel", self.config.required_channel) or self.config.required_channel
        chat_id, url = normalize_channel(raw, self.config.required_channel_url)
        label = str(chat_id)
        return chat_id, url, label

    def set_required_channel(self, raw_channel: str) -> Tuple[str | int, str]:
        chat_id, url = normalize_channel(raw_channel, self.config.required_channel_url)
        self.set_setting("required_channel", str(chat_id))
        return chat_id, url

    def is_forced_sub_enabled(self) -> bool:
        val = self.get_setting("forced_sub_enabled", "1" if self.config.forced_sub_enabled else "0")
        return val in ("1", "true", "True", "yes", "on")

    def set_forced_sub_enabled(self, enabled: bool) -> None:
        self.set_setting("forced_sub_enabled", "1" if enabled else "0")

    def get_db_admin_ids(self) -> List[int]:
        raw = self.get_setting("db_admin_ids", "[]") or "[]"
        try:
            data = json.loads(raw)
            return [int(x) for x in data if str(x).lstrip("-").isdigit()]
        except Exception:
            return []

    def get_all_admin_ids(self) -> List[int]:
        combined = list(dict.fromkeys([*self.config.admin_ids, *self.get_db_admin_ids()]))
        return combined

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.get_all_admin_ids()

    def add_admin_id(self, user_id: int) -> List[int]:
        with self._lock:
            db_admins = self.get_db_admin_ids()
            if user_id not in db_admins:
                db_admins.append(user_id)
                self.set_setting("db_admin_ids", json.dumps(db_admins))
            return self.get_all_admin_ids()

    def remove_admin_id(self, user_id: int) -> List[int]:
        with self._lock:
            db_admins = [uid for uid in self.get_db_admin_ids() if uid != user_id]
            self.set_setting("db_admin_ids", json.dumps(db_admins))
            return self.get_all_admin_ids()

    # --- Users ---

    def upsert_user(
        self,
        user_id: int,
        username: str = "",
        first_name: str = "",
        last_name: str = "",
    ) -> Dict[str, Any]:
        now = _iso_now()
        clean_username = (username or "").lstrip("@")
        clean_first = first_name or ""
        clean_last = last_name or ""
        with self._session() as conn:
            existing = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO users (
                        user_id, username, first_name, last_name,
                        selected_voice_id, selected_model_id, joined_at, last_active_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        clean_username,
                        clean_first,
                        clean_last,
                        self.config.default_voice_id,
                        self.config.default_model_id,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE users
                    SET username = ?, first_name = ?, last_name = ?, last_active_at = ?
                    WHERE user_id = ?
                    """,
                    (clean_username, clean_first, clean_last, now, user_id),
                )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row)

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def find_user_by_identifier(self, identifier: str) -> Optional[Dict[str, Any]]:
        raw = (identifier or "").strip()
        if not raw:
            return None
        with self._session() as conn:
            if raw.lstrip("-").isdigit():
                row = conn.execute("SELECT * FROM users WHERE user_id = ?", (int(raw),)).fetchone()
                if row:
                    return dict(row)
            uname = raw.lstrip("@").lower()
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = ?", (uname,)
            ).fetchone()
            return dict(row) if row else None

    def set_user_voice(self, user_id: int, voice_id: str, voice_name: str) -> None:
        with self._session() as conn:
            conn.execute(
                "UPDATE users SET selected_voice_id = ?, selected_voice_name = ? WHERE user_id = ?",
                (voice_id, voice_name, user_id),
            )

    def set_user_model(self, user_id: int, model_id: str) -> None:
        with self._session() as conn:
            conn.execute(
                "UPDATE users SET selected_model_id = ? WHERE user_id = ?",
                (model_id, user_id),
            )

    def update_voice_settings(
        self,
        user_id: int,
        *,
        stability: Optional[float] = None,
        similarity_boost: Optional[float] = None,
        style: Optional[float] = None,
        use_speaker_boost: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not row:
                return None

            def _clamp(val: float) -> float:
                return round(max(0.0, min(1.0, float(val))), 2)

            new_stability = _clamp(stability) if stability is not None else row["stability"]
            new_similarity = (
                _clamp(similarity_boost) if similarity_boost is not None else row["similarity_boost"]
            )
            new_style = _clamp(style) if style is not None else row["style"]
            new_boost = (
                (1 if use_speaker_boost else 0)
                if use_speaker_boost is not None
                else row["use_speaker_boost"]
            )

            conn.execute(
                """
                UPDATE users
                SET stability = ?, similarity_boost = ?, style = ?, use_speaker_boost = ?
                WHERE user_id = ?
                """,
                (new_stability, new_similarity, new_style, new_boost, user_id),
            )
            updated = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(updated)

    def reset_voice_settings(self, user_id: int) -> Optional[Dict[str, Any]]:
        return self.update_voice_settings(
            user_id,
            stability=0.5,
            similarity_boost=0.75,
            style=0.0,
            use_speaker_boost=True,
        )

    def set_user_banned(self, user_id: int, banned: bool) -> bool:
        with self._session() as conn:
            cur = conn.execute(
                "UPDATE users SET is_banned = ? WHERE user_id = ?",
                (1 if banned else 0, user_id),
            )
            return cur.rowcount > 0

    def get_all_user_ids(self, exclude_banned: bool = True) -> List[int]:
        with self._session() as conn:
            if exclude_banned:
                rows = conn.execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()
            else:
                rows = conn.execute("SELECT user_id FROM users").fetchall()
            return [int(r["user_id"]) for r in rows]

    def get_recent_users(self, limit: int = 15) -> List[Dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY last_active_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Conversions & Stats ---

    def record_conversion(
        self,
        *,
        user_id: int,
        voice_id: str,
        voice_name: str,
        model_id: str,
        text_preview: str,
        char_count: int,
        chunks_count: int = 1,
        status: str = "success",
        error_message: str = "",
    ) -> None:
        now = _iso_now()
        clean_preview = " ".join((text_preview or "").split())[:120]
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO conversions (
                    user_id, voice_id, voice_name, model_id,
                    text_preview, char_count, chunks_count, status, error_message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    voice_id,
                    voice_name,
                    model_id,
                    clean_preview,
                    int(char_count),
                    int(chunks_count),
                    status,
                    error_message[:300],
                    now,
                ),
            )
            if status == "success":
                conn.execute(
                    """
                    UPDATE users
                    SET total_conversions = total_conversions + 1,
                        total_characters = total_characters + ?,
                        last_active_at = ?
                    WHERE user_id = ?
                    """,
                    (int(char_count), now, user_id),
                )

    def get_user_history(self, user_id: int, limit: int = 8) -> List[Dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM conversions
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_conversions(self, limit: int = 15) -> List[Dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT c.*, u.username, u.first_name
                FROM conversions c
                LEFT JOIN users u ON c.user_id = u.user_id
                ORDER BY c.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> Dict[str, Any]:
        now = _utc_now()
        cutoff_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff_7d = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        today_prefix = now.strftime("%Y-%m-%d")

        with self._session() as conn:
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            active_24h = conn.execute(
                "SELECT COUNT(*) FROM users WHERE last_active_at >= ?", (cutoff_24h,)
            ).fetchone()[0]
            active_7d = conn.execute(
                "SELECT COUNT(*) FROM users WHERE last_active_at >= ?", (cutoff_7d,)
            ).fetchone()[0]
            banned_users = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_banned = 1"
            ).fetchone()[0]

            conv_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_ok,
                    COALESCE(SUM(char_count), 0) AS total_chars
                FROM conversions
                WHERE status = 'success'
                """
            ).fetchone()
            failed_conversions = conn.execute(
                "SELECT COUNT(*) FROM conversions WHERE status != 'success'"
            ).fetchone()[0]
            today_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS today_ok,
                    COALESCE(SUM(char_count), 0) AS today_chars
                FROM conversions
                WHERE status = 'success' AND created_at LIKE ?
                """,
                (f"{today_prefix}%",),
            ).fetchone()

        return {
            "total_users": int(total_users),
            "active_24h": int(active_24h),
            "active_7d": int(active_7d),
            "banned_users": int(banned_users),
            "total_conversions": int(conv_row["total_ok"]),
            "failed_conversions": int(failed_conversions),
            "total_characters": int(conv_row["total_chars"]),
            "today_conversions": int(today_row["today_ok"]),
            "today_characters": int(today_row["today_chars"]),
        }

    # --- Interactive Multi-step States ---

    def set_user_state(
        self, user_id: int, state: str, payload: Optional[Dict[str, Any]] = None
    ) -> None:
        now = _iso_now()
        encoded = json.dumps(payload or {})
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO user_states (user_id, state, payload, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    state = excluded.state,
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (user_id, state, encoded, now),
            )

    def get_user_state(self, user_id: int) -> Optional[Tuple[str, Dict[str, Any]]]:
        with self._session() as conn:
            row = conn.execute(
                "SELECT state, payload FROM user_states WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not row:
                return None
            try:
                payload = json.loads(row["payload"]) if row["payload"] else {}
            except Exception:
                payload = {}
            return row["state"], payload

    def clear_user_state(self, user_id: int) -> None:
        with self._session() as conn:
            conn.execute("DELETE FROM user_states WHERE user_id = ?", (user_id,))
