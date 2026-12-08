"""SQLite persistence for sticker delivery receipts and effectiveness/reaction feedback."""

from __future__ import annotations

import time
from typing import Any

from ..defaults import scopes_match
from .visual_store import VisualStore


class StickerFeedbackStore:
    """Tracks Core-delivered sticker receipts (`platform_msg_ids`) and post-send reaction signals."""

    def __init__(self, store: VisualStore) -> None:
        self.store = store

    def ensure_tables(self) -> None:
        with self.store.transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sticker_delivery_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    umo TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    sticker_id TEXT NOT NULL,
                    platform_msg_ids_json TEXT NOT NULL DEFAULT '[]',
                    delivery_mode TEXT NOT NULL DEFAULT 'core_pacer',
                    delivery_status TEXT NOT NULL DEFAULT 'sent',
                    reaction_score REAL NOT NULL DEFAULT 0.0,
                    outcome_label TEXT NOT NULL DEFAULT 'delivered',
                    outcome_meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_stk_fb_sticker ON sticker_delivery_feedback(sticker_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_stk_fb_scope ON sticker_delivery_feedback(scope_key, created_at DESC);
                """
            )

    def _row_to_dict(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "scope_key": str(row["scope_key"] or ""),
            "umo": str(row["umo"] or ""),
            "persona_id": str(row["persona_id"] or ""),
            "sticker_id": str(row["sticker_id"] or ""),
            "platform_msg_ids": list(self.store.loads_json(row["platform_msg_ids_json"], [])),
            "delivery_mode": str(row["delivery_mode"] or "core_pacer"),
            "delivery_status": str(row["delivery_status"] or "sent"),
            "reaction_score": float(row["reaction_score"] or 0.0),
            "outcome_label": str(row["outcome_label"] or ""),
            "outcome_meta": dict(self.store.loads_json(row["outcome_meta_json"], {})),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def record_delivery(
        self,
        scope_key: str,
        sticker_id: str,
        *,
        umo: str = "",
        persona_id: str = "",
        platform_msg_ids: list[str] | None = None,
        delivery_mode: str = "core_pacer",
        delivery_status: str = "sent",
        reaction_score: float = 0.0,
        outcome_label: str = "delivered",
        outcome_meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        msg_ids = [str(m).strip() for m in (platform_msg_ids or []) if str(m).strip()]
        cur = self.store.execute(
            """
            INSERT INTO sticker_delivery_feedback (
                scope_key, umo, persona_id, sticker_id, platform_msg_ids_json,
                delivery_mode, delivery_status, reaction_score, outcome_label,
                outcome_meta_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(scope_key or umo or "").strip(),
                str(umo or "").strip(),
                str(persona_id or "").strip(),
                str(sticker_id or "").strip(),
                self.store.dumps_json(msg_ids),
                str(delivery_mode or "core_pacer").strip(),
                str(delivery_status or "sent").strip(),
                float(reaction_score),
                str(outcome_label or "delivered").strip(),
                self.store.dumps_json(dict(outcome_meta or {})),
                ts,
                ts,
            ),
        )
        row = self.store.fetchone("SELECT * FROM sticker_delivery_feedback WHERE id = ?", (cur.lastrowid,))
        assert row is not None
        return self._row_to_dict(row)

    def record_reaction_feedback(
        self,
        scope_key: str,
        *,
        sticker_id: str = "",
        reply_to_msg_id: str = "",
        reaction_score: float = 0.0,
        outcome_label: str = "",
        outcome_meta: dict[str, Any] | None = None,
        window_seconds: float = 180.0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Attach reaction/effectiveness feedback to the matching recent delivered sticker."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(10.0, float(window_seconds))
        rows = self.store.fetchall(
            "SELECT * FROM sticker_delivery_feedback WHERE created_at >= ? ORDER BY created_at DESC, id DESC LIMIT 30",
            (cutoff,),
        )
        target_row: dict[str, Any] | None = None
        clean_reply = str(reply_to_msg_id or "").strip()
        clean_sid = str(sticker_id or "").strip()
        for row in rows:
            if scope_key and not scopes_match(str(row.get("scope_key") or ""), scope_key):
                continue
            if str(row.get("delivery_status") or "") != "sent":
                continue
            msg_ids = [str(m).strip() for m in self.store.loads_json(row["platform_msg_ids_json"], []) if str(m).strip()]
            if clean_reply and clean_reply in msg_ids:
                target_row = row
                break
            if clean_sid and str(row.get("sticker_id") or "") == clean_sid:
                target_row = row
                break
            if not clean_reply and not clean_sid and target_row is None:
                target_row = row
        if target_row is None:
            return None
        merged_meta = dict(self.store.loads_json(target_row["outcome_meta_json"], {}))
        if outcome_meta:
            merged_meta.update(outcome_meta)
        new_score = max(-2.0, min(2.0, float(target_row["reaction_score"] or 0.0) + float(reaction_score)))
        new_label = str(outcome_label or target_row["outcome_label"] or "delivered").strip()
        self.store.execute(
            """
            UPDATE sticker_delivery_feedback
            SET reaction_score = ?, outcome_label = ?, outcome_meta_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_score, new_label, self.store.dumps_json(merged_meta), ts, int(target_row["id"])),
        )
        updated = self.store.fetchone("SELECT * FROM sticker_delivery_feedback WHERE id = ?", (int(target_row["id"]),))
        return self._row_to_dict(updated) if updated else None

    def get_sticker_effectiveness(self, sticker_id: str) -> dict[str, Any]:
        rows = self.store.fetchall(
            "SELECT * FROM sticker_delivery_feedback WHERE sticker_id = ? ORDER BY created_at DESC LIMIT 200",
            (str(sticker_id or "").strip(),),
        )
        items = [self._row_to_dict(r) for r in rows]
        sent = len(items)
        confirmed = sum(1 for r in items if r["delivery_status"] == "sent")
        cancelled = sum(1 for r in items if r["delivery_status"] == "cancelled")
        positive = sum(1 for r in items if r["reaction_score"] > 0.0)
        negative = sum(1 for r in items if r["reaction_score"] < 0.0)
        avg_score = round(sum(r["reaction_score"] for r in items) / sent, 4) if sent else 0.0
        latest = items[0] if items else None
        return {
            "sticker_id": sticker_id,
            "sent_count": sent,
            "confirmed_count": confirmed,
            "cancelled_count": cancelled,
            "positive_count": positive,
            "negative_count": negative,
            "avg_score": avg_score,
            "last_platform_msg_ids": latest["platform_msg_ids"] if latest else [],
            "last_outcome": latest["outcome_label"] if latest else "",
        }

    def list_recent_feedback(self, *, scope_key: str = "", sticker_id: str = "", limit: int = 30) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if sticker_id:
            clauses.append("sticker_id = ?")
            params.append(sticker_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.store.fetchall(
            f"SELECT * FROM sticker_delivery_feedback{where} ORDER BY created_at DESC, id DESC LIMIT ?",
            [*params, max(1, min(int(limit), 200))],
        )
        out = [self._row_to_dict(r) for r in rows]
        if scope_key:
            out = [r for r in out if scopes_match(r["scope_key"], scope_key)]
        return out[: max(1, int(limit))]
