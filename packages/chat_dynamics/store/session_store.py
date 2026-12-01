"""WAL-mode SQLite store for Core sessions, slot selections, config, and decisions."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from ..defaults import DEFAULT_DECISION_LOG_MAX
from ..sdk import SQLiteStore


class CoreSessionStore(SQLiteStore):
    """Lightweight WAL SQLite store for UMO session metadata and Core runtime state."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_decision_rows: int = DEFAULT_DECISION_LOG_MAX,
        max_audit_rows: int = 500,
    ) -> None:
        super().__init__(db_path, schema_version=2)
        self._max_decision_rows = max(50, int(max_decision_rows))
        self._max_audit_rows = max(50, int(max_audit_rows))

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        if current_version < 1:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    umo TEXT PRIMARY KEY,
                    group_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    vibe_mode TEXT NOT NULL DEFAULT 'chill_fade',
                    cooldown_until REAL NOT NULL DEFAULT 0.0,
                    last_activity REAL NOT NULL DEFAULT 0.0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    reply_count INTEGER NOT NULL DEFAULT 0,
                    state_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_activity ON sessions(last_activity DESC);

                CREATE TABLE IF NOT EXISTS slot_selections (
                    slot_id TEXT PRIMARY KEY,
                    active_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS core_kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS decision_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    umo TEXT NOT NULL,
                    msg_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    should_reply INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_decision_log_umo ON decision_log(umo, created_at DESC);
                """
            )
        if current_version < 2:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS admin_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL DEFAULT 'admin',
                    domain TEXT NOT NULL DEFAULT 'core',
                    action TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_created ON admin_audit_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_domain ON admin_audit_log(domain, created_at DESC);
                """
            )

    def upsert_session(
        self,
        umo: str,
        *,
        group_id: str,
        persona_id: str,
        vibe_mode: str,
        cooldown_until: float,
        last_activity: float,
        turn_count: int,
        reply_count: int,
        state: dict[str, Any] | None = None,
    ) -> None:
        self.execute(
            """
            INSERT INTO sessions(
                umo, group_id, persona_id, vibe_mode, cooldown_until,
                last_activity, turn_count, reply_count, state_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(umo) DO UPDATE SET
                group_id = excluded.group_id,
                persona_id = excluded.persona_id,
                vibe_mode = excluded.vibe_mode,
                cooldown_until = excluded.cooldown_until,
                last_activity = excluded.last_activity,
                turn_count = excluded.turn_count,
                reply_count = excluded.reply_count,
                state_json = excluded.state_json
            """,
            (
                umo,
                group_id,
                persona_id,
                vibe_mode,
                float(cooldown_until),
                float(last_activity),
                int(turn_count),
                int(reply_count),
                self.dumps_json(state or {}),
            ),
        )

    def get_session(self, umo: str) -> dict[str, Any] | None:
        row = self.fetchone("SELECT * FROM sessions WHERE umo = ?", (umo,))
        if row is None:
            return None
        row["state"] = self.loads_json(row.pop("state_json", "{}"), {})
        return row

    def list_sessions(self, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        page = self.paginate("sessions", order_by="last_activity DESC", limit=limit, offset=offset)
        for item in page["items"]:
            item["state"] = self.loads_json(item.pop("state_json", "{}"), {})
        return page

    def delete_session(self, umo: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE umo = ?", (umo,))
            conn.execute("DELETE FROM decision_log WHERE umo = ?", (umo,))

    def save_slot_selection(self, slot_id: str, active: str | list[str]) -> None:
        self.execute(
            "INSERT OR REPLACE INTO slot_selections(slot_id, active_json, updated_at) VALUES (?, ?, ?)",
            (slot_id, self.dumps_json(active), time.time()),
        )

    def load_slot_selections(self) -> dict[str, str | list[str]]:
        rows = self.fetchall("SELECT slot_id, active_json FROM slot_selections")
        out: dict[str, str | list[str]] = {}
        for row in rows:
            val = self.loads_json(row["active_json"])
            if isinstance(val, str) or (isinstance(val, list) and all(isinstance(x, str) for x in val)):
                out[str(row["slot_id"])] = val
        return out

    def save_config_override(self, config_dict: dict[str, Any]) -> None:
        self.execute(
            "INSERT OR REPLACE INTO core_kv(key, value_json, updated_at) VALUES ('config_override', ?, ?)",
            (self.dumps_json(config_dict), time.time()),
        )

    def load_config_override(self) -> dict[str, Any]:
        val = self.get_kv("config_override", {})
        return val if isinstance(val, dict) else {}

    def set_kv(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT OR REPLACE INTO core_kv(key, value_json, updated_at) VALUES (?, ?, ?)",
            (str(key), self.dumps_json(value), time.time()),
        )

    def get_kv(self, key: str, default: Any = None) -> Any:
        row = self.fetchone("SELECT value_json FROM core_kv WHERE key = ?", (str(key),))
        if row is None:
            return default
        return self.loads_json(row["value_json"], default)

    def record_decision(
        self,
        *,
        umo: str,
        msg_id: str,
        user_id: str,
        should_reply: bool,
        action: str,
        reason: str,
        backend: str,
        confidence: float,
        created_at: float | None = None,
    ) -> None:
        ts = time.time() if created_at is None else float(created_at)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO decision_log(
                    umo, msg_id, user_id, should_reply, action, reason, backend, confidence, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (umo, msg_id, user_id, int(bool(should_reply)), action, reason, backend, float(confidence), ts),
            )
            conn.execute(
                """
                DELETE FROM decision_log
                WHERE id NOT IN (
                    SELECT id FROM decision_log ORDER BY id DESC LIMIT ?
                )
                """,
                (self._max_decision_rows,),
            )

    def recent_decisions(self, *, umo: str = "", action: str = "", limit: int = 30) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if umo:
            clauses.append("umo = ?")
            params.append(umo)
        if action:
            clauses.append("action = ?")
            params.append(action)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetchall(
            f"SELECT * FROM decision_log {where} ORDER BY id DESC LIMIT ?",
            (*params, lim),
        )
        for row in rows:
            row["should_reply"] = bool(row["should_reply"])
        return rows

    def record_audit(
        self,
        *,
        actor: str = "admin",
        domain: str = "core",
        action: str,
        detail: Any = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if created_at is None else float(created_at)
        clean_actor = str(actor or "admin").strip()[:64] or "admin"
        clean_domain = str(domain or "core").strip()[:32] or "core"
        clean_action = str(action or "").strip()[:120]
        if not clean_action:
            raise ValueError("'action' 不能为空。")
        detail_obj = detail if detail is not None else {}
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO admin_audit_log(actor, domain, action, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (clean_actor, clean_domain, clean_action, self.dumps_json(detail_obj), ts),
            )
            row_id = int(cur.lastrowid or 0)
            conn.execute(
                """
                DELETE FROM admin_audit_log
                WHERE id NOT IN (
                    SELECT id FROM admin_audit_log ORDER BY id DESC LIMIT ?
                )
                """,
                (self._max_audit_rows,),
            )
        return {
            "id": row_id,
            "actor": clean_actor,
            "domain": clean_domain,
            "action": clean_action,
            "detail": detail_obj,
            "created_at": ts,
        }

    def list_audit(self, *, domain: str = "", limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        if domain:
            rows = self.fetchall(
                "SELECT * FROM admin_audit_log WHERE domain = ? ORDER BY id DESC LIMIT ?",
                (str(domain).strip(), lim),
            )
        else:
            rows = self.fetchall(
                "SELECT * FROM admin_audit_log ORDER BY id DESC LIMIT ?",
                (lim,),
            )
        for row in rows:
            row["detail"] = self.loads_json(row.pop("detail_json", "{}"), {})
        return rows
