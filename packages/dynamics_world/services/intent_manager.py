"""Unified autonomy intent ledger over the existing outreach_intents table."""

from __future__ import annotations

import json
import math
import time
import uuid
from typing import Any

from chat_dynamics.sdk.growth import group_id, group_scope

DEFAULT_TTL_SECONDS = 7200.0
STALE_CLAIM_SECONDS = 300.0
MAX_FAIL_COUNT = 3


def _row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    try:
        out["target_umos"] = json.loads(out.get("target_umos_json") or "[]")
    except (TypeError, ValueError):
        out["target_umos"] = []
    try:
        out["payload"] = json.loads(out.get("payload_json") or "{}")
    except (TypeError, ValueError):
        out["payload"] = {}
    if not isinstance(out["target_umos"], list):
        out["target_umos"] = []
    if not isinstance(out["payload"], dict):
        out["payload"] = {}
    return out


class IntentManager:
    """State machine / queries for the single autonomy intent ledger (World DB v6)."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def create(
        self,
        persona_id: str,
        *,
        target_umo: str = "",
        topic: str = "",
        draft_text: str = "",
        kind: str = "musing",
        source: str = "manual",
        source_ref: str = "",
        audience_scope: str = "",
        target_umos: list[str] | None = None,
        payload: dict[str, Any] | None = None,
        heat: float = 0.5,
        dedupe_key: str = "",
        expires_at: float | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clean_pid = str(persona_id or "").strip() or "default"
        tgts = [str(x).strip() for x in (target_umos or ([target_umo] if target_umo else [])) if str(x).strip()]
        clean_topic = str(topic or "").strip()[:160]
        clean_draft = str(draft_text or "").strip()[:600]
        clean_dedupe = str(dedupe_key or "").strip()[:200]
        if not clean_topic and not clean_draft:
            raise ValueError("Intent 至少需要 topic 或 draft_text 之一。")
        if clean_dedupe:
            existing = self.store.fetchone(
                "SELECT * FROM outreach_intents WHERE persona_id = ? AND dedupe_key = ? LIMIT 1",
                (clean_pid, clean_dedupe),
            )
            if existing is not None:
                return _row(existing) or {}
        expiry = float(expires_at) if expires_at is not None else (ts + max(60.0, float(ttl_seconds)) if ttl_seconds else 0.0)
        intent_id = f"out_{uuid.uuid4().hex[:12]}"
        scope = str(audience_scope or "").strip()
        if not scope:
            scope = f"umo:{tgts[0]}" if tgts else "free"
        row = {
            "intent_id": intent_id, "persona_id": clean_pid, "target_umo": tgts[0] if tgts else "",
            "topic": clean_topic, "draft_text": clean_draft, "status": "pending", "source_event_id": str(source_ref or ""),
            "created_at": ts, "expires_at": expiry, "kind": str(kind or "musing")[:40], "source": str(source or "manual")[:40],
            "source_ref": str(source_ref or "")[:200], "audience_scope": scope[:120],
            "target_umos_json": json.dumps(tgts, ensure_ascii=False), "payload_json": json.dumps(payload or {}, ensure_ascii=False),
            "heat": max(0.0, min(1.0, float(heat))), "dedupe_key": clean_dedupe, "updated_at": ts,
            "defer_count": 0, "next_consider_after": 0.0, "last_considered_at": 0.0, "drop_reason": "",
            "claimed_at": 0.0, "claimed_by": "", "sent_at": 0.0, "sent_umo": "", "fail_count": 0,
        }
        cols = list(row)
        self.store.execute(
            f"INSERT INTO outreach_intents ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [row[c] for c in cols],
        )
        return _row(self.get(intent_id)) or {}

    def get(self, intent_id: str) -> dict[str, Any] | None:
        return _row(self.store.fetchone("SELECT * FROM outreach_intents WHERE intent_id = ?", (str(intent_id or ""),)))

    def list(
        self, persona_id: str, *, statuses: list[str] | tuple[str, ...] | None = None,
        limit: int = 100, include_expired: bool = False, now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        sql = "SELECT * FROM outreach_intents WHERE persona_id = ?"
        args: list[Any] = [str(persona_id or "")]
        if statuses:
            clean = [str(s) for s in statuses if str(s).strip()]
            if clean:
                sql += " AND status IN (" + ",".join("?" for _ in clean) + ")"
                args.extend(clean)
        if not include_expired:
            sql += " AND (expires_at = 0 OR expires_at > ?)"
            args.append(ts)
        sql += " ORDER BY coalesce(nullif(next_consider_after, 0), created_at) DESC, created_at DESC LIMIT ?"
        args.append(max(1, min(500, int(limit))))
        return [d for r in self.store.fetchall(sql, args) if (d := _row(r)) is not None]

    def claim(self, intent_id: str, claimed_by: str, *, now: float | None = None,
              claimed_umo: str = "") -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        cur = self.store.execute(
            "UPDATE outreach_intents SET status = 'claimed', claimed_by = ?, claimed_at = ?, claimed_umo = ?, "
            "last_considered_at = ?, updated_at = ? WHERE intent_id = ? AND status IN ('pending', 'deferred') "
            "AND (expires_at = 0 OR expires_at > ?) AND (next_consider_after = 0 OR next_consider_after <= ?)",
            (str(claimed_by or ""), ts, claimed_umo, ts, ts, str(intent_id or ""), ts, ts),
        )
        if cur.rowcount <= 0:
            return None
        return self.get(intent_id)

    def release(self, intent_id: str, *, failed: bool = False, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        row = self.get(intent_id)
        if row is None or row["status"] != "claimed":
            return None
        fails = int(row.get("fail_count") or 0) + (1 if failed else 0)
        status = "dropped" if fails >= MAX_FAIL_COUNT else "pending"
        reason = "send_failed_x3" if fails >= MAX_FAIL_COUNT else str(row.get("drop_reason") or "")
        self.store.execute(
            "UPDATE outreach_intents SET status = ?, claimed_by = '', claimed_umo = '', claimed_at = 0, fail_count = ?, "
            "drop_reason = ?, updated_at = ? WHERE intent_id = ? AND status = 'claimed' AND claimed_by = ?",
            (status, fails, reason, ts, str(intent_id or ""), row["claimed_by"]),
        )
        return self.get(intent_id)

    def defer(self, intent_id: str, until: float, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        cur = self.store.execute(
            "UPDATE outreach_intents SET status = 'deferred', next_consider_after = ?, defer_count = defer_count + 1, "
            "claimed_by = '', claimed_umo = '', claimed_at = 0, last_considered_at = ?, updated_at = ? "
            "WHERE intent_id = ? AND status IN ('pending', 'deferred', 'claimed')",
            (max(ts + 60.0, float(until)), ts, ts, str(intent_id or "")),
        )
        return self.get(intent_id) if cur.rowcount > 0 else None

    def drop(self, intent_id: str, reason: str = "", *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        cur = self.store.execute(
            "UPDATE outreach_intents SET status = 'dropped', drop_reason = ?, claimed_by = '', claimed_umo = '', claimed_at = 0, "
            "updated_at = ? WHERE intent_id = ? AND status IN ('pending', 'deferred', 'claimed')",
            (str(reason or "")[:200], ts, str(intent_id or "")),
        )
        return self.get(intent_id) if cur.rowcount > 0 else None

    def mark_sent(self, intent_id: str, umo: str, *, now: float | None = None, claimed_by: str = "",
                  sent_at: float | None = None) -> dict[str, Any] | None:
        """Only Core's authenticated delivery receipt can settle a recovered or closed lease."""
        ts = time.time() if now is None else float(now)
        if sent_at is not None:
            if not claimed_by or not math.isfinite(sent_at) or sent_at <= 0 or not group_scope(umo):
                return None
            with self.store.transaction() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                item = self.get(intent_id)
                if not item:
                    return None
                if item["status"] == "sent":
                    return item if item["sent_umo"] == umo else None
                if (item["status"] == "claimed" and item["claimed_by"] != claimed_by
                        and item["claimed_at"] > ts - STALE_CLAIM_SECONDS):
                    return None
                gid = group_id(umo)
                targets = item["target_umos"] or ([item["target_umo"]] if item["target_umo"] else [])
                # A subscription change can narrow a multi-room audience after
                # the first bubble. Only the verified original room may settle it.
                original_room = item["claimed_umo"] if item["claimed_by"] == claimed_by else ""
                if original_room and original_room != umo:
                    return None
                if targets and not (umo in targets or gid in targets or original_room == umo):
                    return None
                if item["audience_scope"] not in {"", "free", f"umo:{umo}", f"group:{gid}"}:
                    return None
                # The platform confirmed delivery before the acknowledgement was
                # lost. Recording that fact never grants a new lease or sends text.
                conn.execute(
                    "UPDATE outreach_intents SET status='sent',sent_at=?,sent_umo=?,claimed_by='',claimed_umo='',"
                    "claimed_at=0,updated_at=? WHERE intent_id=?",
                    (sent_at, umo, ts, intent_id),
                )
                return self.get(intent_id)
        cur = self.store.execute(
            "UPDATE outreach_intents SET status = 'sent', sent_at = ?, sent_umo = ?, claimed_by = '', claimed_umo = '', claimed_at = 0, "
            "updated_at = ? WHERE intent_id = ? AND status = 'claimed' AND (?='' OR claimed_by=?)",
            (ts, str(umo or ""), ts, str(intent_id or ""), claimed_by, claimed_by),
        )
        return self.get(intent_id) if cur.rowcount > 0 else None

    def expire_due(self, persona_id: str, *, now: float | None = None, delivered: tuple[str, ...] = ()) -> int:
        ts = time.time() if now is None else float(now)
        cur = self.store.execute(
            "UPDATE outreach_intents SET status = 'expired', updated_at = ? WHERE persona_id = ? "
            "AND status IN ('pending', 'deferred', 'claimed') AND expires_at > 0 AND expires_at <= ? "
            "AND intent_id NOT IN (SELECT value FROM json_each(?))",
            (ts, str(persona_id or ""), ts, json.dumps(delivered)),
        )
        return int(cur.rowcount or 0)

    def recover_stale_claims(self, *, now: float | None = None, lease_seconds: float = STALE_CLAIM_SECONDS,
                             persona_id: str = "", delivered: tuple[str, ...] = ()) -> int:
        ts = time.time() if now is None else float(now)
        # One conditional write cannot race a sent acknowledgement back to pending.
        cur = self.store.execute(
            "UPDATE outreach_intents SET status=CASE WHEN fail_count+1>=? THEN 'dropped' ELSE 'pending' END, "
            "claimed_by='',claimed_umo='',claimed_at=0,fail_count=fail_count+1, "
            "drop_reason=CASE WHEN fail_count+1>=? THEN 'claim_lease_expired' ELSE drop_reason END,updated_at=? "
            "WHERE status='claimed' AND claimed_at>0 AND claimed_at<=? AND (?='' OR persona_id=?) "
            "AND intent_id NOT IN (SELECT value FROM json_each(?))",
            (MAX_FAIL_COUNT, MAX_FAIL_COUNT, ts, ts - max(1.0, float(lease_seconds)), persona_id, persona_id,
             json.dumps(delivered)),
        )
        return int(cur.rowcount)
