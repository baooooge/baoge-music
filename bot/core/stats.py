import asyncio
import contextlib
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional


class PlayStatsManager:
    """Thread-safe, non-blocking SQLite store for monthly and all-time music charts."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path:
            self.db_path = db_path
        else:
            data_dir = "/app/data" if os.path.exists("/app/data") else "data"
            self.db_path = os.path.join(data_dir, "play_stats.db")
        self._lock = threading.Lock()
        self._initialized = False
        self._last_error_log = 0.0

    def _log_error_throttled(self, msg: str, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._last_error_log >= 60.0:
            self._last_error_log = now
            logging.getLogger("discord.stats").warning("%s: %s", msg, exc)

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        for attempt in range(2):
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                break
            except sqlite3.OperationalError:
                if attempt == 0:
                    time.sleep(0.1)
                else:
                    raise
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS play_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                track_key TEXT NOT NULL,
                title TEXT NOT NULL,
                uploader TEXT NOT NULL,
                webpage_url TEXT NOT NULL,
                month_key TEXT NOT NULL,
                played_at INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_play_guild_month ON play_history (guild_id, month_key);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_play_month_track ON play_history (month_key, track_key);"
        )
        conn.commit()
        self._initialized = True

    def _record_sync(
        self,
        guild_id: int,
        user_id: int,
        track_key: str,
        title: str,
        uploader: str,
        webpage_url: str,
        month_key: str,
        played_at: int,
    ) -> None:
        with self._lock:
            for attempt in range(2):
                try:
                    with contextlib.closing(self._connect()) as conn:
                        with conn:
                            self._ensure_schema(conn)
                            conn.execute(
                                """
                                INSERT INTO play_history (
                                    guild_id, user_id, track_key, title, uploader, webpage_url, month_key, played_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (guild_id, user_id, track_key, title, uploader, webpage_url, month_key, played_at),
                            )
                    return
                except sqlite3.OperationalError as e:
                    if attempt == 0 and "no such table" in str(e).lower():
                        self._initialized = False
                        continue
                    raise

    async def record_play(
        self,
        guild_id: int,
        user_id: int,
        track_id: str,
        title: str,
        uploader: str,
        webpage_url: str,
        month_key: Optional[str] = None,
        played_at: Optional[int] = None,
    ) -> None:
        clean_title = (title or "").strip()[:200]
        clean_id = (str(track_id or "")).strip()
        track_key = clean_id if clean_id else clean_title.lower()
        if not track_key or not clean_title:
            return
        clean_uploader = (uploader or "Unknown").strip()[:120] or "Unknown"
        clean_url = (webpage_url or "").strip()[:500]
        m_key = month_key or time.strftime("%Y-%m")
        ts = int(played_at if played_at is not None else time.time())
        try:
            await asyncio.to_thread(
                self._record_sync,
                int(guild_id),
                int(user_id or 0),
                track_key,
                clean_title,
                clean_uploader,
                clean_url,
                m_key,
                ts,
            )
        except Exception as e:
            self._log_error_throttled("play_stats record_play failed", e)

    def _query_top_sync(
        self,
        guild_id: int,
        scope: str,
        month_key: str,
        track_limit: int,
        requester_limit: int,
    ) -> Dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                try:
                    with contextlib.closing(self._connect()) as conn:
                        self._ensure_schema(conn)
                        if scope == "guild_all":
                            where_sql = "guild_id = ?"
                            params: tuple[Any, ...] = (int(guild_id),)
                        elif scope == "global_month":
                            where_sql = "month_key = ?"
                            params = (month_key,)
                        else:
                            scope = "guild_month"
                            where_sql = "guild_id = ? AND month_key = ?"
                            params = (int(guild_id), month_key)

                        total_row = conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM play_history WHERE {where_sql}",
                            params,
                        ).fetchone()
                        total_plays = int(total_row["cnt"] if total_row else 0)

                        track_rows = conn.execute(
                            f"""
                            SELECT
                                agg.track_key,
                                agg.play_count,
                                ph.title,
                                ph.uploader,
                                ph.webpage_url
                            FROM (
                                SELECT
                                    track_key,
                                    COUNT(*) AS play_count,
                                    MAX(id) AS latest_id,
                                    MAX(played_at) AS last_played
                                FROM play_history
                                WHERE {where_sql}
                                GROUP BY track_key
                                ORDER BY play_count DESC, last_played DESC
                                LIMIT ?
                            ) AS agg
                            JOIN play_history AS ph ON ph.id = agg.latest_id
                            ORDER BY agg.play_count DESC, agg.last_played DESC
                            """,
                            (*params, int(track_limit)),
                        ).fetchall()

                        tracks: List[Dict[str, Any]] = [
                            {
                                "track_key": row["track_key"],
                                "count": int(row["play_count"]),
                                "title": row["title"],
                                "uploader": row["uploader"],
                                "webpage_url": row["webpage_url"],
                            }
                            for row in track_rows
                        ]

                        requesters: List[Dict[str, Any]] = []
                        if scope in ("guild_month", "guild_all"):
                            req_rows = conn.execute(
                                f"""
                                SELECT user_id, COUNT(*) AS play_count
                                FROM play_history
                                WHERE {where_sql} AND user_id > 0
                                GROUP BY user_id
                                ORDER BY play_count DESC, MAX(played_at) DESC
                                LIMIT ?
                                """,
                                (*params, int(requester_limit)),
                            ).fetchall()
                            requesters = [
                                {"user_id": int(row["user_id"]), "count": int(row["play_count"])}
                                for row in req_rows
                            ]

                        return {
                            "scope": scope,
                            "month_key": month_key,
                            "total_plays": total_plays,
                            "tracks": tracks,
                            "requesters": requesters,
                        }
                except sqlite3.OperationalError as e:
                    if attempt == 0 and "no such table" in str(e).lower():
                        self._initialized = False
                        continue
                    raise

    async def get_top_stats(
        self,
        guild_id: int,
        scope: str = "guild_month",
        month_key: Optional[str] = None,
        track_limit: int = 10,
        requester_limit: int = 3,
    ) -> Dict[str, Any]:
        m_key = month_key or time.strftime("%Y-%m")
        try:
            return await asyncio.to_thread(
                self._query_top_sync,
                int(guild_id),
                scope,
                m_key,
                track_limit,
                requester_limit,
            )
        except Exception as e:
            self._log_error_throttled("play_stats get_top_stats failed", e)
            return {
                "scope": scope,
                "month_key": m_key,
                "total_plays": 0,
                "tracks": [],
                "requesters": [],
            }
