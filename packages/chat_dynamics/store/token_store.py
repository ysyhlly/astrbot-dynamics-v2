"""Lightweight SQLite Token Usage store & aggregation queries (30-day rolling retention)."""

from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any

from ..sdk import SQLiteStore

_RETENTION_SECONDS = 30 * 86400.0
_RANGE_WINDOWS: dict[str, float | None] = {"24h": 86400.0, "7d": 7 * 86400.0, "30d": 30 * 86400.0, "all": None}
_DEFAULT_TITLES = {
    "chat_dynamics": "群间核心",
    "dynamics_memory": "群间记忆",
    "dynamics_world": "群间世界",
    "visual_media": "视觉工坊",
    "core": "群间核心",
}


class TokenUsageStore:
    """Stores per-call LLM/Rerank/Embed token usage inside `chat_dynamics.db` (WAL SQLite)."""

    def __init__(self, store_or_path: SQLiteStore | str | Path) -> None:
        if isinstance(store_or_path, SQLiteStore):
            self._store, self._owns_store = store_or_path, False
        else:
            self._store = SQLiteStore(store_or_path, schema_version=1)
            self._store.init()
            self._owns_store = True
        self._writes_since_prune = 0
        with self._store.transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS token_usage_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plugin_id TEXT NOT NULL DEFAULT 'chat_dynamics',
                    call_type TEXT NOT NULL DEFAULT 'chat',
                    provider_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    umo TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    estimated INTEGER NOT NULL DEFAULT 1,
                    ok INTEGER NOT NULL DEFAULT 1,
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_token_created ON token_usage_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_token_plugin ON token_usage_log(plugin_id, created_at DESC);
                """
            )

    def record(self, rec: Any) -> None:
        """Persist one TokenUsageRecord (dataclass or mapping); auto-prunes rows older than 30 days."""
        g = rec.get if isinstance(rec, dict) else lambda k, d=None: getattr(rec, k, d)
        now = float(g("created_at", 0.0) or time.time())
        p_tok, c_tok = max(0, int(g("prompt_tokens", 0) or 0)), max(0, int(g("completion_tokens", 0) or 0))
        t_tok = max(p_tok + c_tok, int(g("total_tokens", 0) or 0))
        self._writes_since_prune += 1
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO token_usage_log(
                    plugin_id, call_type, provider_id, model, umo,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, estimated, ok, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(g("plugin_id", "chat_dynamics") or "chat_dynamics")[:64],
                    str(g("call_type", "chat") or "chat")[:16],
                    str(g("provider_id", "") or "")[:128],
                    str(g("model", "") or "")[:128],
                    str(g("umo", "") or "")[:160],
                    p_tok, c_tok, t_tok,
                    max(0, int(g("latency_ms", 0) or 0)),
                    1 if bool(g("estimated", True)) else 0,
                    1 if bool(g("ok", True)) else 0,
                    str(g("error", "") or "")[:200],
                    now,
                ),
            )
            if self._writes_since_prune >= 50:
                conn.execute("DELETE FROM token_usage_log WHERE created_at < ?", (now - _RETENTION_SECONDS,))
                self._writes_since_prune = 0

    def today_summary(self, *, now: float | None = None) -> dict[str, int]:
        dt = datetime.datetime.fromtimestamp(time.time() if now is None else float(now))
        start = datetime.datetime(dt.year, dt.month, dt.day).timestamp()
        row = self._store.fetchone(
            "SELECT COALESCE(SUM(total_tokens), 0) AS tok, COUNT(*) AS cnt FROM token_usage_log WHERE created_at >= ?",
            (start,),
        )
        return {"today_tokens": int((row or {}).get("tok", 0)), "today_calls": int((row or {}).get("cnt", 0))}

    def query_stats(
        self,
        *,
        range_key: str = "24h",
        plugin_id: str = "",
        umo: str = "",
        plugin_titles: dict[str, str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        rk = range_key if range_key in _RANGE_WINDOWS else "24h"
        clauses, params = [], []
        if (window := _RANGE_WINDOWS[rk]) is not None:
            clauses.append("created_at >= ?")
            params.append(cur - window)
        if plugin_id:
            clauses.append("plugin_id = ?")
            params.append(plugin_id.strip())
        if umo:
            clauses.append("umo = ?")
            params.append(umo.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._store.fetchall(f"SELECT * FROM token_usage_log {where} ORDER BY created_at DESC LIMIT 5000", params)
        today, titles = self.today_summary(now=cur), {**_DEFAULT_TITLES, **(plugin_titles or {})}

        tot_p = sum(int(r["prompt_tokens"]) for r in rows)
        tot_c = sum(int(r["completion_tokens"]) for r in rows)
        tot_t = sum(int(r["total_tokens"]) for r in rows)
        tot_calls = len(rows)
        plug_agg: dict[str, dict[str, Any]] = {}
        model_agg: dict[tuple[str, str, str], dict[str, Any]] = {}
        umo_agg: dict[str, dict[str, Any]] = {}
        for r in rows:
            pid = str(r["plugin_id"] or "chat_dynamics")
            pa = plug_agg.setdefault(pid, {"plugin_id": pid, "title": titles.get(pid, pid), "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
            pa["calls"] += 1
            pa["prompt_tokens"] += int(r["prompt_tokens"])
            pa["completion_tokens"] += int(r["completion_tokens"])
            pa["total_tokens"] += int(r["total_tokens"])

            mkey = (str(r["provider_id"] or ""), str(r["model"] or ""), str(r["call_type"] or "chat"))
            ma = model_agg.setdefault(mkey, {"provider_id": mkey[0], "model": mkey[1] or mkey[0] or "default", "call_type": mkey[2], "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
            ma["calls"] += 1
            ma["prompt_tokens"] += int(r["prompt_tokens"])
            ma["completion_tokens"] += int(r["completion_tokens"])
            ma["total_tokens"] += int(r["total_tokens"])

            if u := str(r["umo"] or "").strip():
                ua = umo_agg.setdefault(u, {"umo": u, "calls": 0, "total_tokens": 0})
                ua["calls"] += 1
                ua["total_tokens"] += int(r["total_tokens"])

        by_plugin = sorted(plug_agg.values(), key=lambda x: x["total_tokens"], reverse=True)
        for item in by_plugin:
            item["share_pct"] = round((item["total_tokens"] / tot_t) * 100.0, 1) if tot_t else 0.0
        return {
            "range": rk,
            "summary": {
                "total_tokens": tot_t, "prompt_tokens": tot_p, "completion_tokens": tot_c,
                "total_calls": tot_calls, "error_calls": sum(1 for r in rows if not r["ok"]),
                "avg_latency_ms": round(sum(int(r["latency_ms"]) for r in rows) / tot_calls, 1) if tot_calls else 0.0,
                "today_tokens": today["today_tokens"], "today_calls": today["today_calls"],
                "estimated_calls": sum(1 for r in rows if r["estimated"]),
            },
            "by_plugin": by_plugin,
            "by_model": sorted(model_agg.values(), key=lambda x: x["total_tokens"], reverse=True),
            "by_umo": sorted(umo_agg.values(), key=lambda x: x["total_tokens"], reverse=True)[:15],
            "series": self._build_series(rows, rk, cur),
            "recent": [
                {
                    "id": int(r["id"]), "plugin_id": r["plugin_id"], "call_type": r["call_type"],
                    "provider_id": r["provider_id"], "model": r["model"], "umo": r["umo"],
                    "prompt_tokens": int(r["prompt_tokens"]), "completion_tokens": int(r["completion_tokens"]),
                    "total_tokens": int(r["total_tokens"]), "latency_ms": int(r["latency_ms"]),
                    "estimated": bool(r["estimated"]), "ok": bool(r["ok"]), "error": r["error"],
                    "created_at": float(r["created_at"]),
                }
                for r in rows[:30]
            ],
        }

    @staticmethod
    def _build_series(rows: list[dict[str, Any]], rk: str, now: float) -> list[dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        if rk == "24h":
            base = datetime.datetime.fromtimestamp(now).replace(minute=0, second=0, microsecond=0)
            for off in range(23, -1, -1):
                dt = base - datetime.timedelta(hours=off)
                k = dt.strftime("%Y-%m-%d %H")
                buckets[k] = {"bucket": k, "label": dt.strftime("%H:00"), "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}
            fmt = "%Y-%m-%d %H"
        else:
            days, base_d = (7 if rk == "7d" else 30), datetime.date.fromtimestamp(now)
            for off in range(days - 1, -1, -1):
                d = base_d - datetime.timedelta(days=off)
                k = d.isoformat()
                buckets[k] = {"bucket": k, "label": d.strftime("%m-%d"), "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}
            fmt = "%Y-%m-%d"
        for r in rows:
            if (b := buckets.get(datetime.datetime.fromtimestamp(float(r["created_at"])).strftime(fmt))) is not None:
                b["prompt_tokens"] += int(r["prompt_tokens"])
                b["completion_tokens"] += int(r["completion_tokens"])
                b["total_tokens"] += int(r["total_tokens"])
                b["calls"] += 1
        return list(buckets.values())

    def reset(self) -> int:
        with self._store.transaction() as conn:
            return int(conn.execute("DELETE FROM token_usage_log").rowcount or 0)

    def close(self) -> None:
        if self._owns_store:
            self._store.close()
