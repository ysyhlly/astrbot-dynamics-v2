"""Persistence helpers for Core autonomy cycles, outcomes, quota and runtime state."""

from __future__ import annotations

import time
from typing import Any

_CYCLES_SQL = (
    "SELECT c.*,o.outcome AS observed_outcome,o.detail_json AS observed_detail "
    "FROM autonomy_cycles c LEFT JOIN autonomy_outcomes o ON c.cycle_id=o.cycle_id "
)

_FINISH_FIELDS = (
    "action", "reason", "intent_id", "umo", "draft_text", "llm_calls", "tokens_in", "tokens_out", "latency_ms",
    "finished_at", "state_json", "candidates_json", "decision_json",
)


class AutonomyRepository:
    """Thin SQL layer over CoreSessionStore (shares the chat_dynamics.db connection)."""

    def __init__(self, store: Any) -> None:
        self.store = store

    # ---- cycles ---------------------------------------------------------

    def insert_cycle(
        self, *, cycle_id: str, persona_id: str, started_at: float, mode: str, trigger: str = "scheduled",
        state: dict[str, Any] | None = None, candidates: list[Any] | None = None,
    ) -> None:
        self.store.execute(
            "INSERT INTO autonomy_cycles(cycle_id, persona_id, started_at, trigger, mode, state_json, candidates_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (cycle_id, persona_id, float(started_at), trigger, mode, self.store.dumps_json(state or {}),
             self.store.dumps_json(candidates or []), float(started_at)),
        )

    def finish_cycle(self, cycle_id: str, **fields: Any) -> None:
        keys = [k for k in fields if k in _FINISH_FIELDS]
        if not keys:
            return
        sets = ", ".join(f"{k} = ?" for k in keys)
        vals: list[Any] = []
        for k in keys:
            v = fields[k]
            if k in ("state_json", "candidates_json", "decision_json") and not isinstance(v, str):
                v = self.store.dumps_json(v)
            vals.append(v)
        vals.append(str(cycle_id))
        self.store.execute(f"UPDATE autonomy_cycles SET {sets} WHERE cycle_id = ?", vals)

    def get_cycle(self, cycle_id: str) -> dict[str, Any] | None:
        row = self.store.fetchone(_CYCLES_SQL + "WHERE c.cycle_id = ?", (str(cycle_id),))
        return self._hydrate(row) if row else None

    def _hydrate(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for col in ("state_json", "candidates_json", "decision_json"):
            out[col[:-5] if col.endswith("_json") else col] = self.store.loads_json(out.pop(col, "{}"), {} if col != "candidates_json" else [])
        outcome = out.pop("observed_outcome", None)
        detail = self.store.loads_json(out.pop("observed_detail", None) or "{}", {})
        if outcome:
            legacy = outcome == "replied" and "last_activity" in detail
            out["feedback"] = {
                "outcome": "legacy" if legacy else outcome, "signal": str(detail.get("signal") or ""),
                "delay_seconds": detail.get("delay_seconds"), "receipts": len(detail.get("platform_msg_ids") or []),
            }
        return out

    def list_cycles(self, persona_id: str = "", *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        lim, off = max(1, min(200, int(limit))), max(0, int(offset))
        where, args = ("WHERE persona_id = ?", [str(persona_id)]) if persona_id else ("", [])
        total = int((self.store.fetchone(f"SELECT COUNT(*) AS cnt FROM autonomy_cycles {where}", args) or {}).get("cnt", 0))
        rows = self.store.fetchall(
            _CYCLES_SQL + f"{where} ORDER BY c.created_at DESC, c.rowid DESC LIMIT ? OFFSET ?",
            [*args, lim, off],
        )
        return {"items": [self._hydrate(r) for r in rows], "total": total, "limit": lim, "offset": off}

    def label_cycle(self, cycle_id: str, label: str, note: str = "") -> dict[str, Any] | None:
        self.store.execute(
            "UPDATE autonomy_cycles SET label = ?, label_note = ? WHERE cycle_id = ?",
            (str(label or "")[:40], str(note or "")[:500], str(cycle_id)),
        )
        return self.get_cycle(cycle_id)

    def export_cycles(self, persona_id: str = "", *, limit: int = 500, mode: str = "") -> list[dict[str, Any]]:
        where = "WHERE 1=1 "
        args: list[Any] = []
        if persona_id:
            where += "AND c.persona_id = ? "
            args.append(str(persona_id))
        if mode in {"shadow", "live"}:
            where += "AND c.mode = ? "
            args.append(mode)
        rows = self.store.fetchall(
            _CYCLES_SQL + where + "ORDER BY c.created_at DESC LIMIT ?", [*args, max(1, min(2000, int(limit)))],
        )
        return [self._hydrate(r) for r in rows]

    def prune_cycles(self, *, retention_days: int = 30, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(1, int(retention_days)) * 86400.0
        cur = self.store.execute("DELETE FROM autonomy_cycles WHERE created_at < ?", (cutoff,))
        return int(cur.rowcount or 0)

    # ---- quota ----------------------------------------------------------

    def last_send_at(self, umo: str) -> float:
        row = self.store.fetchone("SELECT MAX(last_attempt_at) AS ts FROM autonomy_quota WHERE umo = ?", (umo,))
        return float((row or {}).get("ts") or 0.0)

    def quota(self, umo: str, day: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM autonomy_quota WHERE umo = ? AND day = ?", (str(umo), str(day)))
        if row:
            return row
        return {"umo": str(umo), "day": str(day), "sent": 0, "attempts": 0, "ignore_streak": 0, "last_attempt_at": 0.0}

    def bump_quota(self, umo: str, day: str, *, sent: int = 0, attempts: int = 0, now: float,
                   ignore_streak: int | None = None, last_attempt_at: float | None = None) -> dict[str, Any]:
        q = self.quota(umo, day)
        new_sent = int(q.get("sent") or 0) + int(sent)
        new_attempts = int(q.get("attempts") or 0) + int(attempts)
        streak = int(q.get("ignore_streak") or 0) if ignore_streak is None else max(0, int(ignore_streak))
        last = max(float(q.get("last_attempt_at") or 0.0), float(last_attempt_at if last_attempt_at is not None else (now if attempts else 0.0)))
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_quota(umo, day, sent, attempts, ignore_streak, last_attempt_at) VALUES (?, ?, ?, ?, ?, ?)",
            (str(umo), str(day), new_sent, new_attempts, streak, last),
        )
        return self.quota(umo, day)

    # ---- group profiles (M2) -------------------------------------------

    def get_group_profile(self, umo: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT profile_json, updated_at FROM autonomy_group_profile WHERE umo = ?", (str(umo),))
        if not row:
            return {"umo": str(umo), "updated_at": 0.0}
        data = self.store.loads_json(row.get("profile_json"), {})
        out = dict(data) if isinstance(data, dict) else {}
        out["umo"] = str(umo)
        out["updated_at"] = float(row.get("updated_at") or 0.0)
        return out

    def save_group_profile(self, umo: str, profile: dict[str, Any], *, now: float) -> None:
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_group_profile(umo, profile_json, updated_at) VALUES (?, ?, ?)",
            (str(umo), self.store.dumps_json(profile), float(now)),
        )

    def list_group_profiles(self) -> list[dict[str, Any]]:
        rows = self.store.fetchall("SELECT umo, profile_json, updated_at FROM autonomy_group_profile ORDER BY updated_at DESC")
        out: list[dict[str, Any]] = []
        for row in rows:
            data = self.store.loads_json(row.get("profile_json"), {})
            item = dict(data) if isinstance(data, dict) else {}
            item["umo"] = str(row.get("umo") or "")
            item["updated_at"] = float(row.get("updated_at") or 0.0)
            out.append(item)
        return out

    # ---- runtime --------------------------------------------------------

    def runtime(self, persona_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM autonomy_runtime WHERE persona_id = ?", (str(persona_id),))
        return row or {"persona_id": str(persona_id), "next_due_at": 0.0, "last_cycle_at": 0.0, "updated_at": 0.0}

    def set_runtime(self, persona_id: str, *, next_due_at: float, last_cycle_at: float = 0.0, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_runtime(persona_id, next_due_at, last_cycle_at, updated_at) VALUES (?, ?, ?, ?)",
            (str(persona_id), float(next_due_at), float(last_cycle_at), ts),
        )

    # ---- outcomes -------------------------------------------------------

    def add_outcome(self, cycle_id: str, umo: str, intent_id: str, sent_at: float, window_ends_at: float, *,
                    detail: dict[str, Any] | None = None) -> None:
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_outcomes(cycle_id, umo, intent_id, sent_at, window_ends_at, outcome, outcome_at, detail_json) "
            "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
            (str(cycle_id), str(umo), str(intent_id or ""), float(sent_at), float(window_ends_at), self.store.dumps_json(detail or {})),
        )

    def pending_outcomes_for_umo(self, umo: str) -> list[dict[str, Any]]:
        return self.store.fetchall(
            "SELECT * FROM autonomy_outcomes WHERE umo = ? AND outcome = 'pending' ORDER BY sent_at DESC",
            (str(umo),),
        )

    def due_outcomes(self, now: float) -> list[dict[str, Any]]:
        return self.store.fetchall(
            "SELECT * FROM autonomy_outcomes WHERE outcome = 'pending' AND window_ends_at <= ? ORDER BY window_ends_at ASC",
            (float(now),),
        )

    def finish_outcome(self, cycle_id: str, outcome: str, *, now: float | None = None, detail: dict[str, Any] | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        cur = self.store.execute(
            "UPDATE autonomy_outcomes SET outcome = ?, outcome_at = ?, detail_json = ? WHERE cycle_id = ? AND outcome = 'pending'",
            (str(outcome), ts, self.store.dumps_json(detail or {}), str(cycle_id)),
        )
        return bool(cur.rowcount)
