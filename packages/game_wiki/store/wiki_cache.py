"""WAL-mode SQLite TTL cache store for game_wiki."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import SQLiteStore

from .cache_keys import CacheKey, SourceKeys

STALE_GRACE_SECONDS = 2 * 3600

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
CREATE TABLE IF NOT EXISTS wiki_miss (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    query TEXT NOT NULL,
    variants_json TEXT NOT NULL DEFAULT '[]',
    sources_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wiki_miss_created ON wiki_miss(created_at);
CREATE INDEX IF NOT EXISTS idx_wiki_miss_game ON wiki_miss(game_id);
"""


class WikiCacheStore(SQLiteStore):
    """Persistent SQLite TTL cache for Wiki search results, parsed pages, and Spire Codex catalogs."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path, schema_version=2)

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        _ = current_version
        conn.executescript(WIKI_CACHE_SCHEMA_SQL)

    def get_json(self, cache_key: str | CacheKey, *, allow_stale: bool = False) -> tuple[Any | None, bool]:
        """Return ``(payload, is_fresh)`` for ``cache_key``."""
        if isinstance(cache_key, CacheKey):
            payload, fresh = self._read_json(cache_key.value, allow_stale)
            if payload is not None or not cache_key.legacy:
                return payload, fresh
            return self._read_json(cache_key.legacy, allow_stale, cache_key)
        return self._read_json(cache_key, allow_stale)

    def _read_json(self, cache_key: str, allow_stale: bool, owner: CacheKey | None = None) -> tuple[Any | None, bool]:
        now = time.time()
        with self._lock:
            conn = self._ensure()
            row = conn.execute(
                "SELECT payload_json, expires_at, game_id, source_id FROM wiki_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None or (owner and (row["game_id"], row["source_id"]) != (owner.game_id, owner.source_id)):
                return None, False
            is_fresh = float(row["expires_at"]) > now
            if not is_fresh and (not allow_stale or float(row["expires_at"]) <= now - STALE_GRACE_SECONDS):
                return None, False
            try:
                payload = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                return None, False
            if owner and not owner.owns_legacy_payload(payload):
                return None, False
            conn.execute("UPDATE wiki_cache SET hits = hits + 1 WHERE cache_key = ?", (cache_key,))
            conn.commit()
            return payload, is_fresh

    def invalidate_source(self, keys: SourceKeys) -> None:
        """Discard the removed endpoint without invalidating unrelated sources."""
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM wiki_cache WHERE cache_key >= ? AND cache_key < ?",
                (keys.scope + ":", keys.scope + ";"),
            )
            if keys.builtin:
                conn.execute(
                    "DELETE FROM wiki_cache WHERE game_id=? AND source_id=? AND cache_key NOT LIKE 'wiki3:%'",
                    (keys.game_id, keys.source_id),
                )

    @staticmethod
    def _replace_page(conn: sqlite3.Connection, key: CacheKey, payload: dict[str, Any]) -> bool:
        """Keep a late response from rolling back the cached revision."""
        # The revision belongs to the whole article, including its named and
        # numeric sections. Scoped keys escape separators in titles and sections.
        prefix = key.value.rpartition(":sec=")[0]
        revision = str(payload.get("revid") or "")
        if revision.isdecimal():
            rows = conn.execute(
                "SELECT cache_key, payload_json FROM wiki_cache WHERE cache_key >= ? AND cache_key < ? AND kind='page'",
                (prefix + ":sec=", prefix + ":sec>"),
            )
            superseded = []
            for row in rows:
                previous = WikiCacheStore.loads_json(row["payload_json"], {})
                old = str(previous.get("revid") or "") if isinstance(previous, dict) else ""
                if old.isdecimal() and int(old) > int(revision):
                    return False
                if old != revision and row["cache_key"] != key.value:
                    superseded.append((row["cache_key"],))
            conn.executemany("DELETE FROM wiki_cache WHERE cache_key=?", superseded)
        for page_key in (key.value, key.legacy):
            if not page_key:
                continue
            prefix = page_key.rpartition(":max=")[0]
            conn.execute(
                "DELETE FROM wiki_cache WHERE cache_key >= ? AND cache_key < ? "
                "AND game_id=? AND source_id=? AND kind='page' AND cache_key != ?",
                (prefix + ":max=", prefix + ":max>", key.game_id, key.source_id, key.value),
            )
        return True

    def set_json(
        self,
        cache_key: str | CacheKey,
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
        with self.transaction() as conn:
            if isinstance(cache_key, CacheKey):
                if kind == "page" and isinstance(payload, dict) and payload.get("ok"):
                    if not self._replace_page(conn, cache_key, payload):
                        return
                elif cache_key.legacy:
                    conn.execute("DELETE FROM wiki_cache WHERE cache_key=? AND game_id=? AND source_id=?",
                                 (cache_key.legacy, game_id, source_id))
                cache_key = cache_key.value
            conn.execute(
                "INSERT INTO wiki_cache(cache_key, game_id, source_id, kind, payload_json, fetched_at, expires_at, hits) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(cache_key) DO UPDATE SET "
                "game_id=excluded.game_id, source_id=excluded.source_id, kind=excluded.kind, "
                "payload_json=excluded.payload_json, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
                (cache_key, game_id, source_id, kind, encoded, now, expires_at),
            )

    def get_page(
        self, key: str | CacheKey, *, allow_stale: bool = False, preview: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Use an exact entry or a complete article indexed under another character budget."""
        if isinstance(key, CacheKey):
            page, fresh = self._read_page(key.value, allow_stale, preview)
            if page is not None or not key.legacy:
                return page, fresh
            return self._read_page(key.legacy, allow_stale, preview, key)
        return self._read_page(key, allow_stale, preview)

    def _read_page(
        self, key: str, allow_stale: bool, preview: bool, owner: CacheKey | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        exact, fresh = self._read_json(key, allow_stale, owner)
        prefix, _, budget = key.rpartition(":max=")
        cap = int(budget)
        if not isinstance(exact, dict) or not exact.get("ok"):
            exact = None
        elif isinstance(body := exact.get("content_markdown"), str) and len(body) > cap:
            exact.update(content_markdown=body[:cap].rstrip(), truncated=True)
        if exact and fresh:
            return exact, True
        start = prefix + ":max="
        # Binary range on the primary key, with no LIKE wildcards from article titles.
        rows = self.fetchall(
            "SELECT cache_key FROM wiki_cache WHERE cache_key >= ? AND cache_key < ? "
            "AND kind='page' AND expires_at > ? ORDER BY expires_at DESC LIMIT 16",
            (start, prefix + ":max>", time.time() - (STALE_GRACE_SECONDS if allow_stale else 0)),
        )
        for row in rows:
            other = row["cache_key"]
            if other == key or not other[len(start):].isdigit():
                continue
            page, valid = self._read_json(other, allow_stale, owner)
            if not isinstance(page, dict) or not page.get("ok") or (page.get("truncated") and not preview):
                continue
            body = page.get("content_markdown")
            if not isinstance(body, str) or not body:
                continue
            if len(body) > cap:
                page.update(content_markdown=body[:cap].rstrip(), truncated=True)
            return page, valid
        return exact, False

    def prune_expired(self, *, grace_seconds: float = 0) -> int:
        now = time.time() - max(0, grace_seconds)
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
        miss_row = self.fetchone(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN created_at > ? THEN 1 ELSE 0 END) AS recent "
            "FROM wiki_miss",
            (now - 86400.0,),
        )
        return {
            "total_entries": int(row["total"] or 0) if row else 0,
            "active_entries": int(row["active"] or 0) if row else 0,
            "total_hits": int(row["total_hits"] or 0) if row else 0,
            "size_kb": round(float(row["total_bytes"] or 0) / 1024.0, 1) if row else 0.0,
            "by_game": {str(r["game_id"]): {"entries": int(r["entries"]), "hits": int(r["hits"])} for r in by_game_rows},
            "miss_total": int(miss_row["total"] or 0) if miss_row else 0,
            "miss_last_24h": int(miss_row["recent"] or 0) if miss_row else 0,
        }

    def record_miss(
        self,
        *,
        game_id: str,
        query: str,
        variants: list[str] | tuple[str, ...] = (),
        sources: list[str] | tuple[str, ...] = (),
        reason: str = "",
    ) -> int:
        """Persist one zero-hit query so misses stay observable after cache pruning."""
        payload_variants = json.dumps([str(v) for v in variants], ensure_ascii=False, separators=(",", ":"))
        payload_sources = json.dumps([str(s) for s in sources], ensure_ascii=False, separators=(",", ":"))
        cur = self.execute(
            "INSERT INTO wiki_miss(game_id, query, variants_json, sources_json, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(game_id or ""), str(query or ""), payload_variants, payload_sources, str(reason or "")[:200], time.time()),
        )
        return int(getattr(cur, "lastrowid", 0) or 0)

    def recent_misses(self, *, limit: int = 50, game_id: str = "") -> list[dict[str, Any]]:
        """Return newest zero-hit queries (newest first)."""
        cap = max(1, min(int(limit or 50), 500))
        gid = str(game_id or "").strip().lower()
        sql = "SELECT id, game_id, query, variants_json, sources_json, reason, created_at FROM wiki_miss"
        params: list[Any] = []
        if gid:
            sql += " WHERE game_id = ?"
            params.append(gid)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(cap)
        rows = self.fetchall(sql, tuple(params))
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                variants = json.loads(str(r["variants_json"] or "[]"))
            except json.JSONDecodeError:
                variants = []
            try:
                sources = json.loads(str(r["sources_json"] or "[]"))
            except json.JSONDecodeError:
                sources = []
            out.append(
                {
                    "id": int(r["id"]),
                    "game_id": str(r["game_id"]),
                    "query": str(r["query"]),
                    "variants": variants if isinstance(variants, list) else [],
                    "sources": sources if isinstance(sources, list) else [],
                    "reason": str(r["reason"] or ""),
                    "created_at": float(r["created_at"] or 0.0),
                }
            )
        return out

    def clear_misses(self) -> int:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM wiki_miss")
            return int(cur.rowcount or 0)
