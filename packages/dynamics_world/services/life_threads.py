"""M3 persistent life threads: cross-day activities, interests and their evidence trail."""

from __future__ import annotations

import time
import uuid
from typing import Any

STATUSES = ("active", "paused", "completed", "dropped")
_MAX_ENTRIES = 40


class LifeThreadService:
    """Stores what the persona is *still* thinking about / reading / making across days."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def _row(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        progress = self.store.loads_json(data.pop("progress_json", "{}"), {})
        refs = self.store.loads_json(data.pop("source_refs_json", "[]"), [])
        data["progress"] = progress if isinstance(progress, dict) else {"entries": []}
        if not isinstance(data["progress"].get("entries"), list):
            data["progress"] = {"entries": []}
        data["source_refs"] = refs if isinstance(refs, list) else []
        return data

    @staticmethod
    def effective_heat(thread: dict[str, Any], *, now: float, half_life_days: float = 14.0) -> float:
        """Heat after half-life decay since the last real advance (read-only view)."""
        base_ts = float(thread.get("last_advanced_at") or thread.get("created_at") or now)
        days = max(0.0, (float(now) - base_ts) / 86400.0)
        try:
            heat = float(thread.get("heat") or 1.0)
        except (TypeError, ValueError):
            heat = 1.0
        try:
            half = max(1.0, float(half_life_days))
        except (TypeError, ValueError):
            half = 14.0
        return round(max(0.0, heat * (0.5 ** (days / half))), 4)

    def decay(self, persona_id: str = "", *, now: float | None = None, half_life_days: float = 14.0,
              pause_below: float = 0.25) -> dict[str, Any]:
        """Passively let un-reinforced active threads fade; pause those under the threshold."""
        ts = time.time() if now is None else float(now)
        sql = "SELECT * FROM life_threads WHERE status = 'active' AND origin != 'self_goal'"
        args: list[Any] = []
        if persona_id:
            sql += " AND persona_id = ?"
            args.append(str(persona_id))
        rows = [d for r in self.store.fetchall(sql, args) if (d := self._row(r)) is not None]
        paused: list[str] = []
        for row in rows:
            if self.effective_heat(row, now=ts, half_life_days=half_life_days) < float(pause_below):
                tid = str(row["thread_id"])
                self.set_status(tid, "paused", now=ts, note="热度自然衰减，先放一放")
                paused.append(tid)
        return {"checked": len(rows), "paused": len(paused), "paused_ids": paused}

    def get(self, thread_id: str) -> dict[str, Any] | None:
        return self._row(self.store.fetchone("SELECT * FROM life_threads WHERE thread_id = ?", (str(thread_id),)))

    def list_threads(self, persona_id: str, *, status: str = "", limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM life_threads WHERE persona_id = ? AND origin != 'self_goal'"
        args: list[Any] = [str(persona_id)]
        if str(status or "").strip():
            sql += " AND status = ?"
            args.append(str(status).strip())
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(max(1, min(200, int(limit))))
        return [d for r in self.store.fetchall(sql, args) if (d := self._row(r)) is not None]

    def _find_active(self, persona_id: str, title: str) -> dict[str, Any] | None:
        row = self.store.fetchone(
            "SELECT * FROM life_threads WHERE persona_id = ? AND title = ? AND origin != 'self_goal' AND status IN ('active', 'paused') "
            "ORDER BY updated_at DESC LIMIT 1", (str(persona_id), str(title)[:80]),
        )
        return self._row(row)

    def create(self, persona_id: str, *, title: str, kind: str = "curiosity", origin: str = "",
               source_refs: list[str] | None = None, note: str = "", now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clean_title = str(title or "").strip()[:80]
        if not clean_title:
            raise ValueError("life thread title cannot be empty")
        existing = self._find_active(persona_id, clean_title)
        if existing is not None:
            return existing
        thread_id = f"thr_{uuid.uuid4().hex[:12]}"
        refs = [str(x)[:120] for x in (source_refs or []) if str(x).strip()][:10]
        self.store.execute(
            "INSERT INTO life_threads(thread_id, persona_id, title, kind, status, progress_json, note, source_refs_json, "
            "origin, heat, created_at, updated_at, last_advanced_at) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, 1.0, ?, ?, 0)",
            (thread_id, str(persona_id), clean_title, str(kind or "curiosity")[:30],
             self.store.dumps_json({"entries": []}), str(note or "")[:500], self.store.dumps_json(refs),
             str(origin or "")[:80], ts, ts),
        )
        return self.get(thread_id) or {}

    def advance(self, thread_id: str, *, stage: str = "note", note: str = "", evidence_ref: str = "",
                heat_delta: float = 0.0, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        row = self.get(thread_id)
        if row is None:
            return None
        if str(row.get("status") or "") in {"completed", "dropped"}:
            raise ValueError(f"life thread is {row.get('status')}")
        entries = list((row.get("progress") or {}).get("entries") or [])
        if evidence_ref and any(str(e.get("evidence_ref") or "") == str(evidence_ref) for e in entries):
            return row
        entries.append({"at": float(ts), "stage": str(stage or "note")[:40],
                        "note": str(note or "")[:300], "evidence_ref": str(evidence_ref or "")[:120]})
        entries = entries[-_MAX_ENTRIES:]
        new_heat = max(0.0, min(5.0, float(row.get("heat") or 1.0) + float(heat_delta)))
        self.store.execute(
            "UPDATE life_threads SET progress_json = ?, heat = ?, updated_at = ?, last_advanced_at = ? WHERE thread_id = ?",
            (self.store.dumps_json({"entries": entries}), new_heat, ts, ts, str(thread_id)),
        )
        return self.get(thread_id)

    def set_status(self, thread_id: str, status: str, *, now: float | None = None, note: str = "") -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        if status not in STATUSES:
            raise ValueError(f"Unsupported life thread status: {status}")
        row = self.get(thread_id)
        if row is None:
            return None
        entries = list((row.get("progress") or {}).get("entries") or [])
        if note:
            entries.append({"at": float(ts), "stage": f"status:{status}", "note": str(note)[:300], "evidence_ref": ""})
        self.store.execute(
            "UPDATE life_threads SET status = ?, note = CASE WHEN ? != '' THEN ? ELSE note END, "
            "progress_json = ?, updated_at = ? WHERE thread_id = ?",
            (status, str(note or ""), str(note or "")[:500], self.store.dumps_json({"entries": entries[-_MAX_ENTRIES:]}),
             ts, str(thread_id)),
        )
        return self.get(thread_id)

    def enroll_from_reading(self, persona_id: str, *, topic: str, note: Any, now: float | None = None) -> dict[str, Any] | None:
        """Turn an approved Horizons reading into a persistent reading thread (evidence-linked)."""
        ts = time.time() if now is None else float(now)
        title = str(topic or getattr(note, "title", "") or "").strip()[:80]
        if not title:
            return None
        note_id = str(getattr(note, "note_id", "") or "")
        watch_mode = str(getattr(note, "watch_mode", "") or "metadata_only")
        digest = str(getattr(note, "digest", "") or getattr(note, "title", "") or "")[:300]
        existing = self._find_active(persona_id, title)
        if existing is None:
            existing = self.create(persona_id, title=title, kind="reading", origin="horizons",
                                   source_refs=[note_id] if note_id else [], note=digest, now=ts)
        return self.advance(existing["thread_id"], stage=f"reading:{watch_mode}", note=digest,
                             evidence_ref=note_id, heat_delta=0.25, now=ts)
