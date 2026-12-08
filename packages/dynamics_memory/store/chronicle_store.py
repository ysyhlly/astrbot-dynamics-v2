"""Chronicle & instant privacy storage operating on the shared UnifiedMemoryStore."""

from __future__ import annotations

import time
from typing import Any

from ..models import BiographyResult, ChronicleEvent, ChronicleVolume, CultureEntry
from .memory_store import UnifiedMemoryStore


class ChronicleStore:
    """Repository facade over chronicle_* and privacy_* tables in UnifiedMemoryStore."""

    def __init__(self, store: UnifiedMemoryStore) -> None:
        self.store = store

    # ---- Instant Privacy Hiding -------------------------------------------

    def privacy_revision(self, umo: str) -> int:
        row = self.store.fetchone("SELECT revision FROM privacy_meta WHERE umo = ?", (umo,))
        return int(row["revision"]) if row else 0

    def is_hidden(self, umo: str, target_type: str, target_id: str) -> bool:
        row = self.store.fetchone(
            "SELECT 1 AS ok FROM privacy_hides WHERE umo = ? AND target_type = ? AND target_id = ?",
            (umo, target_type, str(target_id)),
        )
        return row is not None

    def hidden_pairs(self, umo: str, target_type: str) -> set[tuple[str, str]]:
        if umo:
            rows = self.store.fetchall(
                "SELECT umo, target_id FROM privacy_hides WHERE umo = ? AND target_type = ?",
                (umo, target_type),
            )
        else:
            rows = self.store.fetchall(
                "SELECT umo, target_id FROM privacy_hides WHERE target_type = ?",
                (target_type,),
            )
        return {(str(r["umo"]), str(r["target_id"])) for r in rows}

    def hidden_ids(self, umo: str, target_type: str) -> set[str]:
        return {tid for _, tid in self.hidden_pairs(umo, target_type)}

    def list_privacy_hides(self, umo: str = "") -> list[dict[str, Any]]:
        if umo:
            return self.store.fetchall(
                "SELECT * FROM privacy_hides WHERE umo = ? ORDER BY created_at DESC", (umo,)
            )
        return self.store.fetchall("SELECT * FROM privacy_hides ORDER BY created_at DESC LIMIT 200")

    def hide_target(
        self,
        umo: str,
        target_type: str,
        target_id: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> int:
        """Instantly hide a member, event, or culture item and invalidate cached chronicle artifacts."""
        if target_type not in {"member", "event", "culture"}:
            raise ValueError(f"Unsupported privacy target_type: {target_type}")
        now = time.time()
        tid = str(target_id)
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO privacy_hides(umo, target_type, target_id, actor, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (umo, target_type, tid, actor, note, now),
            )
            if target_type == "member":
                conn.execute("UPDATE evidence SET hidden = 1 WHERE umo = ? AND sender_id = ?", (umo, tid))
                conn.execute(
                    """
                    UPDATE memories SET status = 'hidden'
                    WHERE umo = ? AND status = 'active' AND EXISTS (
                        SELECT 1 FROM json_each(memories.evidence_ids_json) je
                        JOIN evidence e ON e.id = CAST(je.value AS INTEGER)
                        WHERE e.umo = memories.umo AND e.sender_id = ?
                    )
                    """,
                    (umo, tid),
                )
                conn.execute("DELETE FROM chronicle_biographies WHERE umo = ? AND member_id = ?", (umo, tid))
                conn.execute(
                    "UPDATE learning_traits SET status = 'hidden' WHERE umo = ? AND member_id = ? AND status = 'active'",
                    (umo, tid),
                )
                conn.execute(
                    "UPDATE expression_lessons SET status = 'hidden' WHERE umo = ? AND member_id = ? AND status = 'active'",
                    (umo, tid),
                )
            elif target_type == "event":
                conn.execute("UPDATE chronicle_events SET status = 'hidden' WHERE umo = ? AND id = ?", (umo, int(tid)))
            elif target_type == "culture":
                conn.execute("UPDATE chronicle_culture SET status = 'hidden' WHERE umo = ? AND id = ?", (umo, int(tid)))
            # Bump privacy revision and invalidate cached volumes/biographies immediately
            row = conn.execute("SELECT revision FROM privacy_meta WHERE umo = ?", (umo,)).fetchone()
            new_rev = (int(row["revision"]) if row else 0) + 1
            conn.execute(
                "INSERT OR REPLACE INTO privacy_meta(umo, revision, updated_at) VALUES (?, ?, ?)",
                (umo, new_rev, now),
            )
            conn.execute("DELETE FROM chronicle_biographies WHERE umo = ? AND privacy_revision < ?", (umo, new_rev))
            conn.execute("DELETE FROM chronicle_volumes WHERE umo = ? AND privacy_revision < ?", (umo, new_rev))
        return new_rev

    def unhide_target(self, umo: str, target_type: str, target_id: str) -> int:
        now = time.time()
        tid = str(target_id)
        with self.store.transaction() as conn:
            conn.execute(
                "DELETE FROM privacy_hides WHERE umo = ? AND target_type = ? AND target_id = ?",
                (umo, target_type, tid),
            )
            if target_type == "member":
                conn.execute("UPDATE evidence SET hidden = 0 WHERE umo = ? AND sender_id = ?", (umo, tid))
                conn.execute(
                    "UPDATE learning_traits SET status = 'active' WHERE umo = ? AND member_id = ? AND status = 'hidden'",
                    (umo, tid),
                )
                conn.execute(
                    "UPDATE expression_lessons SET status = 'active' WHERE umo = ? AND member_id = ? AND status = 'hidden'",
                    (umo, tid),
                )
                conn.execute(
                    """
                    UPDATE memories SET status = 'active'
                    WHERE umo = ? AND status = 'hidden' AND NOT EXISTS (
                        SELECT 1 FROM json_each(memories.evidence_ids_json) je
                        JOIN evidence e ON e.id = CAST(je.value AS INTEGER)
                        WHERE e.umo = memories.umo AND e.hidden = 1
                    )
                    """,
                    (umo,),
                )
            elif target_type == "event":
                conn.execute("UPDATE chronicle_events SET status = 'admitted' WHERE umo = ? AND id = ? AND status = 'hidden'", (umo, int(tid)))
            elif target_type == "culture":
                conn.execute("UPDATE chronicle_culture SET status = 'approved' WHERE umo = ? AND id = ? AND status = 'hidden'", (umo, int(tid)))
            row = conn.execute("SELECT revision FROM privacy_meta WHERE umo = ?", (umo,)).fetchone()
            new_rev = (int(row["revision"]) if row else 0) + 1
            conn.execute(
                "INSERT OR REPLACE INTO privacy_meta(umo, revision, updated_at) VALUES (?, ?, ?)",
                (umo, new_rev, now),
            )
        return new_rev

    # ---- Chronicle Events -------------------------------------------------

    def add_event(self, event: ChronicleEvent) -> ChronicleEvent:
        now = time.time()
        event.created_at = event.created_at or now
        event.event_at = event.event_at or now
        with self.store.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO chronicle_events(
                    umo, kind, title, detail, importance, positive, risk, corroborated,
                    participants_json, evidence_ids_json, status, event_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.umo,
                    event.kind,
                    event.title,
                    event.detail,
                    int(event.importance),
                    1 if event.positive else 0,
                    1 if event.risk else 0,
                    1 if event.corroborated else 0,
                    self.store.dumps_json(event.participants),
                    self.store.dumps_json([int(i) for i in event.evidence_ids]),
                    event.status,
                    float(event.event_at),
                    float(event.created_at),
                ),
            )
            event.id = int(cur.lastrowid or 0)
        return event

    def get_event(self, event_id: int) -> ChronicleEvent | None:
        row = self.store.fetchone("SELECT * FROM chronicle_events WHERE id = ?", (int(event_id),))
        return self._row_to_event(row) if row else None

    def set_event_status(self, event_id: int, status: str) -> None:
        self.store.execute("UPDATE chronicle_events SET status = ? WHERE id = ?", (status, int(event_id)))

    def update_event(self, event_id: int, **fields: Any) -> ChronicleEvent | None:
        allowed = {"kind", "title", "detail", "importance", "positive", "risk", "corroborated", "status"}
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k in {"positive", "risk", "corroborated"}:
                if isinstance(v, str):
                    v = 1 if v.strip().lower() in {"1", "true", "yes", "on"} else 0
                else:
                    v = 1 if v else 0
            elif k == "importance":
                try:
                    v = max(1, min(3, int(v)))
                except (TypeError, ValueError):
                    continue
            sets.append(f"{k} = ?")
            params.append(v)
        if sets:
            params.append(int(event_id))
            self.store.execute(f"UPDATE chronicle_events SET {', '.join(sets)} WHERE id = ?", params)
        return self.get_event(event_id)

    def delete_event(self, event_id: int) -> bool:
        return bool(self.store.execute("DELETE FROM chronicle_events WHERE id = ?", (int(event_id),)).rowcount)

    def list_events(
        self,
        umo: str = "",
        *,
        status: str = "admitted",
        member_id: str = "",
        since: float = 0.0,
        limit: int = 100,
    ) -> list[ChronicleEvent]:
        hidden_events = self.hidden_pairs(umo, "event")
        hidden_members = self.hidden_pairs(umo, "member")
        clauses: list[str] = []
        params: list[Any] = []
        if umo:
            clauses.append("umo = ?")
            params.append(umo)
        if status and str(status).strip().lower() != "all":
            clauses.append("status = ?")
            params.append(str(status).strip())
        if since > 0:
            clauses.append("event_at >= ?")
            params.append(float(since))
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.store.fetchall(
            f"SELECT * FROM chronicle_events {where}ORDER BY event_at DESC, id DESC LIMIT ?",
            params,
        )
        out: list[ChronicleEvent] = []
        for r in rows:
            ev = self._row_to_event(r)
            if (ev.umo, str(ev.id)) in hidden_events:
                continue
            raw_parts = [p for p in ev.participants if isinstance(p, dict)]
            had_participants = bool(raw_parts)
            ev.participants = [p for p in raw_parts if (ev.umo, str(p.get("uid", ""))) not in hidden_members]
            if had_participants and not ev.participants:
                continue
            if member_id and not any(str(p.get("uid", "")) == member_id for p in ev.participants):
                continue
            out.append(ev)
        return out

    # ---- Group Culture / Memes --------------------------------------------

    def upsert_culture(self, entry: CultureEntry) -> CultureEntry:
        now = time.time()
        entry.updated_at = now
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM chronicle_culture WHERE umo = ? AND name = ?",
                (entry.umo, entry.name),
            ).fetchone()
            if existing is not None:
                old = self._row_to_culture(dict(existing))
                merged_aliases = list(dict.fromkeys([*old.aliases, *entry.aliases]))
                merged_subjects = list(dict.fromkeys([*old.subjects, *entry.subjects]))
                merged_eids = list(dict.fromkeys([*old.evidence_ids, *entry.evidence_ids]))
                merged_timeline = [*old.timeline, *entry.timeline][-20:]
                indep = max(old.independent_count, entry.independent_count)
                status = old.status if old.status in {"hidden", "rejected", "approved"} else entry.status
                conn.execute(
                    """
                    UPDATE chronicle_culture
                    SET kind = ?, meaning = ?, usage = ?, aliases_json = ?, origin_json = ?,
                        timeline_json = ?, subjects_json = ?, evidence_ids_json = ?,
                        independent_count = ?, risk = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        entry.kind,
                        entry.meaning,
                        entry.usage or old.usage,
                        self.store.dumps_json(merged_aliases),
                        self.store.dumps_json(entry.origin) if entry.origin is not None else existing["origin_json"],
                        self.store.dumps_json(merged_timeline),
                        self.store.dumps_json(merged_subjects),
                        self.store.dumps_json(merged_eids),
                        indep,
                        1 if (old.risk or entry.risk) else 0,
                        status,
                        now,
                        old.id,
                    ),
                )
                entry.id, entry.aliases, entry.subjects, entry.evidence_ids, entry.status = (
                    old.id, merged_aliases, merged_subjects, merged_eids, status,
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO chronicle_culture(
                        umo, name, kind, meaning, usage, aliases_json, origin_json, timeline_json,
                        subjects_json, evidence_ids_json, independent_count, risk, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.umo,
                        entry.name,
                        entry.kind,
                        entry.meaning,
                        entry.usage,
                        self.store.dumps_json(entry.aliases),
                        self.store.dumps_json(entry.origin) if entry.origin is not None else None,
                        self.store.dumps_json(entry.timeline),
                        self.store.dumps_json(entry.subjects),
                        self.store.dumps_json([int(i) for i in entry.evidence_ids]),
                        int(entry.independent_count),
                        1 if entry.risk else 0,
                        entry.status,
                        now,
                    ),
                )
                entry.id = int(cur.lastrowid or 0)
        return entry

    def set_culture_status(self, culture_id: int, status: str) -> None:
        self.store.execute(
            "UPDATE chronicle_culture SET status = ?, updated_at = ? WHERE id = ?",
            (status, time.time(), int(culture_id)),
        )

    def get_culture(self, culture_id: int) -> CultureEntry | None:
        row = self.store.fetchone("SELECT * FROM chronicle_culture WHERE id = ?", (int(culture_id),))
        return self._row_to_culture(row) if row else None

    def update_culture(self, culture_id: int, **fields: Any) -> CultureEntry | None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        for k in ("name", "kind", "meaning", "usage", "status"):
            if fields.get(k) is not None:
                sets.append(f"{k} = ?")
                params.append(str(fields[k]).strip())
        if fields.get("aliases") is not None:
            raw_aliases = fields["aliases"]
            if not isinstance(raw_aliases, (list, tuple)):
                raise ValueError("'aliases' must be a list of strings.")
            sets.append("aliases_json = ?")
            params.append(self.store.dumps_json([str(a).strip() for a in raw_aliases if str(a or "").strip()][:10]))
        if fields.get("subjects") is not None:
            raw_subjects = fields["subjects"]
            if not isinstance(raw_subjects, (list, tuple)):
                raise ValueError("'subjects' must be a list of strings.")
            sets.append("subjects_json = ?")
            params.append(self.store.dumps_json([str(s).strip() for s in raw_subjects if str(s or "").strip()][:20]))
        if fields.get("risk") is not None:
            raw_risk = fields["risk"]
            risk_int = (1 if raw_risk.strip().lower() in {"1", "true", "yes", "on"} else 0) if isinstance(raw_risk, str) else (1 if raw_risk else 0)
            sets.append("risk = ?")
            params.append(risk_int)
        params.append(int(culture_id))
        self.store.execute(f"UPDATE chronicle_culture SET {', '.join(sets)} WHERE id = ?", params)
        return self.get_culture(culture_id)

    def delete_culture(self, culture_id: int) -> bool:
        return bool(self.store.execute("DELETE FROM chronicle_culture WHERE id = ?", (int(culture_id),)).rowcount)

    def list_culture(self, umo: str = "", *, status: str = "approved", kind: str = "", limit: int = 100) -> list[CultureEntry]:
        hidden_culture = self.hidden_pairs(umo, "culture")
        hidden_members = self.hidden_pairs(umo, "member")
        clauses: list[str] = []
        params: list[Any] = []
        if umo:
            clauses.append("umo = ?")
            params.append(umo)
        if status and str(status).strip().lower() != "all":
            clauses.append("status = ?")
            params.append(str(status).strip())
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.store.fetchall(
            f"SELECT * FROM chronicle_culture {where}ORDER BY updated_at DESC, id DESC LIMIT ?",
            params,
        )
        out: list[CultureEntry] = []
        for r in rows:
            item = self._row_to_culture(r)
            if (item.umo, str(item.id)) in hidden_culture:
                continue
            item.subjects = [s for s in item.subjects if (item.umo, str(s)) not in hidden_members]
            out.append(item)
        return out

    # ---- Biographies & Volumes --------------------------------------------

    def save_biography(self, bio: BiographyResult) -> None:
        self.store.execute(
            """
            INSERT INTO chronicle_biographies(
                umo, member_id, member_name, tier, points, event_count, span_days,
                style, content, privacy_revision, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(umo, member_id, style) DO UPDATE SET
                member_name=excluded.member_name, tier=excluded.tier, points=excluded.points,
                event_count=excluded.event_count, span_days=excluded.span_days,
                content=excluded.content, privacy_revision=excluded.privacy_revision,
                updated_at=excluded.updated_at
            """,
            (
                bio.umo, bio.member_id, bio.member_name, bio.tier, int(bio.points),
                int(bio.event_count), float(bio.span_days), bio.style, bio.content,
                int(bio.privacy_revision), time.time(),
            ),
        )

    def get_cached_biography(self, umo: str, member_id: str, style: str, privacy_rev: int) -> BiographyResult | None:
        row = self.store.fetchone(
            "SELECT * FROM chronicle_biographies WHERE umo = ? AND member_id = ? AND style = ? AND privacy_revision = ?",
            (umo, member_id, style, int(privacy_rev)),
        )
        if not row:
            return None
        return BiographyResult(
            umo=str(row["umo"]),
            member_id=str(row["member_id"]),
            member_name=str(row["member_name"]),
            tier=str(row["tier"]),
            points=int(row["points"]),
            event_count=int(row["event_count"]),
            span_days=float(row["span_days"]),
            style=str(row["style"]),
            content=str(row["content"]),
            hidden=False,
            privacy_revision=int(row["privacy_revision"]),
        )

    def list_biographies(self, umo: str = "") -> list[dict[str, Any]]:
        hidden_members = self.hidden_pairs(umo, "member")
        if umo:
            rev = self.privacy_revision(umo)
            rows = self.store.fetchall(
                "SELECT * FROM chronicle_biographies WHERE umo = ? AND privacy_revision = ? ORDER BY points DESC, updated_at DESC",
                (umo, rev),
            )
            return [r for r in rows if (str(r["umo"]), str(r["member_id"])) not in hidden_members]
        rows = self.store.fetchall("SELECT * FROM chronicle_biographies ORDER BY points DESC, updated_at DESC LIMIT 100")
        return [r for r in rows if (str(r["umo"]), str(r["member_id"])) not in hidden_members]

    def save_volume(self, vol: ChronicleVolume) -> ChronicleVolume:
        with self.store.transaction() as conn:
            if vol.volume_no <= 0:
                row = conn.execute("SELECT COALESCE(MAX(volume_no), 0) AS mx FROM chronicle_volumes WHERE umo = ?", (vol.umo,)).fetchone()
                vol.volume_no = int(row["mx"]) + 1
            cur = conn.execute(
                """
                INSERT INTO chronicle_volumes(
                    umo, volume_no, title, period_start, period_end, style,
                    content, event_ids_json, privacy_revision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    vol.umo, vol.volume_no, vol.title, float(vol.period_start), float(vol.period_end),
                    vol.style, vol.content, self.store.dumps_json([int(i) for i in vol.event_ids]),
                    int(vol.privacy_revision), float(vol.created_at),
                ),
            )
            vol.id = int(cur.lastrowid or 0)
        return vol

    def get_volume(self, volume_id: int) -> ChronicleVolume | None:
        row = self.store.fetchone("SELECT * FROM chronicle_volumes WHERE id = ?", (int(volume_id),))
        return self._row_to_volume(row) if row else None

    def update_volume(
        self, volume_id: int, *, title: str | None = None, content: str | None = None, style: str | None = None
    ) -> ChronicleVolume | None:
        sets: list[str] = []
        params: list[Any] = []
        if title is not None:
            sets.append("title = ?")
            params.append(title.strip()[:120])
        if content is not None:
            sets.append("content = ?")
            params.append(content)
        if style is not None:
            sets.append("style = ?")
            params.append(style.strip())
        if sets:
            params.append(int(volume_id))
            self.store.execute(f"UPDATE chronicle_volumes SET {', '.join(sets)} WHERE id = ?", params)
        return self.get_volume(volume_id)

    def delete_volume(self, volume_id: int) -> bool:
        return bool(self.store.execute("DELETE FROM chronicle_volumes WHERE id = ?", (int(volume_id),)).rowcount)

    def list_volumes(self, umo: str = "", *, limit: int = 20) -> list[ChronicleVolume]:
        if umo:
            rows = self.store.fetchall(
                "SELECT * FROM chronicle_volumes WHERE umo = ? ORDER BY volume_no DESC LIMIT ?",
                (umo, max(1, int(limit))),
            )
        else:
            rows = self.store.fetchall(
                "SELECT * FROM chronicle_volumes ORDER BY created_at DESC, volume_no DESC LIMIT ?",
                (max(1, int(limit)),),
            )
        return [self._row_to_volume(r) for r in rows]

    # ---- Decoders ---------------------------------------------------------

    def _row_to_event(self, row: dict[str, Any]) -> ChronicleEvent:
        return ChronicleEvent(
            id=int(row["id"]),
            umo=str(row["umo"]),
            kind=str(row["kind"]),
            title=str(row["title"]),
            detail=str(row["detail"]),
            importance=int(row["importance"]),
            positive=bool(row["positive"]),
            risk=bool(row["risk"]),
            corroborated=bool(row["corroborated"]),
            participants=self.store.loads_json(row["participants_json"], []),
            evidence_ids=[int(i) for i in self.store.loads_json(row["evidence_ids_json"], [])],
            status=str(row["status"]),
            event_at=float(row["event_at"]),
            created_at=float(row["created_at"]),
        )

    def _row_to_culture(self, row: dict[str, Any]) -> CultureEntry:
        return CultureEntry(
            id=int(row["id"]),
            umo=str(row["umo"]),
            name=str(row["name"]),
            kind=str(row["kind"]),
            meaning=str(row["meaning"]),
            usage=str(row["usage"]),
            aliases=self.store.loads_json(row["aliases_json"], []),
            origin=self.store.loads_json(row["origin_json"], None),
            timeline=self.store.loads_json(row["timeline_json"], []),
            subjects=self.store.loads_json(row["subjects_json"], []),
            evidence_ids=[int(i) for i in self.store.loads_json(row["evidence_ids_json"], [])],
            independent_count=int(row["independent_count"]),
            risk=bool(row["risk"]),
            status=str(row["status"]),
            updated_at=float(row["updated_at"]),
        )

    def _row_to_volume(self, row: dict[str, Any]) -> ChronicleVolume:
        return ChronicleVolume(
            id=int(row["id"]),
            umo=str(row["umo"]),
            volume_no=int(row["volume_no"]),
            title=str(row["title"]),
            period_start=float(row["period_start"]),
            period_end=float(row["period_end"]),
            style=str(row["style"]),
            content=str(row["content"]),
            event_ids=[int(i) for i in self.store.loads_json(row["event_ids_json"], [])],
            privacy_revision=int(row["privacy_revision"]),
            created_at=float(row["created_at"]),
        )
