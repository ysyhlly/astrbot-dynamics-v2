"""WAL-mode SQLite TTL cache store for game_wiki."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import SQLiteStore

WIKI_CACHE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS wiki_cache (
    cache_key TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_wiki_cache_game ON wiki_cache(game_id);
CREATE INDEX IF NOT EXISTS idx_wiki_cache_expires ON wiki_cache(expires_at);
"""


class WikiCacheStore(SQLiteStore):
    """Persistent SQLite TTL cache for Wiki search results, parsed pages, and Spire Codex catalogs."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path, schema_version=1)

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        _ = current_version
        conn.executescript(WIKI_CACHE_SCHEMA_SQL)

    def get_json(self, cache_key: str, *, allow_stale: bool = False) -> tuple[Any | None, bool]:
        """Return ``(payload, is_fresh)`` for ``cache_key``."""
        now = time.time()
        with self._lock:
            conn = self._ensure()
            row = conn.execute(
                "SELECT payload_json, expires_at FROM wiki_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None, False
            is_fresh = float(row["expires_at"]) > now
            if not is_fresh and not allow_stale:
                return None, False
            try:
                payload = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                return None, False
            conn.execute("UPDATE wiki_cache SET hits = hits + 1 WHERE cache_key = ?", (cache_key,))
            conn.commit()
            return payload, is_fresh

    def set_json(
        self,
        cache_key: str,
        *,
        game_id: str,
        source_id: str,
        kind: str,
        payload: Any,
        ttl_seconds: float,
    ) -> None:
        now = time.time()
        expires_at = now + max(60.0, float(ttl_seconds))
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.execute(
            "INSERT INTO wiki_cache(cache_key, game_id, source_id, kind, payload_json, fetched_at, expires_at, hits) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "game_id=excluded.game_id, source_id=excluded.source_id, kind=excluded.kind, "
            "payload_json=excluded.payload_json, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
            (cache_key, game_id, source_id, kind, encoded, now, expires_at),
        )

    def prune_expired(self) -> int:
        now = time.time()
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM wiki_cache WHERE expires_at <= ?", (now,))
            return int(cur.rowcount or 0)

    def clear_all(self, *, game_id: str = "") -> int:
        gid = str(game_id or "").strip().lower()
        with self.transaction() as conn:
            if gid:
                cur = conn.execute("DELETE FROM wiki_cache WHERE game_id = ?", (gid,))
            else:
                cur = conn.execute("DELETE FROM wiki_cache")
            return int(cur.rowcount or 0)

    def stats(self) -> dict[str, Any]:
        now = time.time()
        row = self.fetchone(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) AS active, "
            "COALESCE(SUM(hits), 0) AS total_hits, "
            "COALESCE(SUM(LENGTH(payload_json)), 0) AS total_bytes "
            "FROM wiki_cache",
            (now,),
        )
        by_game_rows = self.fetchall(
            "SELECT game_id, COUNT(*) AS entries, COALESCE(SUM(hits), 0) AS hits "
            "FROM wiki_cache GROUP BY game_id ORDER BY entries DESC"
        )
        return {
            "total_entries": int(row["total"] or 0) if row else 0,
            "active_entries": int(row["active"] or 0) if row else 0,
            "total_hits": int(row["total_hits"] or 0) if row else 0,
            "size_kb": round(float(row["total_bytes"] or 0) / 1024.0, 1) if row else 0.0,
            "by_game": {str(r["game_id"]): {"entries": int(r["entries"]), "hits": int(r["hits"])} for r in by_game_rows},
        }
