"""Unified WAL SQLite store for Persona Clock, Worldbook, Map, Weather, Scenes, and Horizons."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import SQLiteStore

from ..defaults import DEFAULT_QUIET_HOURS, DEFAULT_TIMEZONE
from ..models import (
    CharacterCard,
    CreativeProject,
    DiscussionTopic,
    HorizonCandidate,
    HorizonSource,
    LifeEvent,
    OutreachIntent,
    PersonaClockState,
    ReadingNote,
    StagedInterest,
    WorldBook,
)
from .horizons_store import HorizonsRepository
from .reading_interests import backfill_interest_sources
from .schema import (
    SCHEMA_SQL,
    SCHEMA_V2_SQL,
    SCHEMA_V3_SQL,
    SCHEMA_V4_SQL,
    SCHEMA_V6_SQL,
    SCHEMA_V7_SQL,
    SCHEMA_V8_SQL,
    SCHEMA_V9_SQL,
    SCHEMA_V10_SQL,
    SCHEMA_V12_SQL,
)


class WorldSQLiteStore(SQLiteStore):
    """Single SQLite store backing all Dynamics World & Horizons features."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path, schema_version=12)
        self.init()
        self._horizons = HorizonsRepository(self)

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        if current_version < 1:
            conn.executescript(SCHEMA_SQL)
        if current_version < 2:
            conn.executescript(SCHEMA_V2_SQL)
        if current_version < 3:
            conn.executescript(SCHEMA_V3_SQL)
        if current_version < 4:
            conn.executescript(SCHEMA_V4_SQL)
        if current_version < 5:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(postcards)").fetchall()}
            if "meta_json" not in cols:
                conn.execute("ALTER TABLE postcards ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'")
        # Some v10 exports have the original v1 intent table. Repair its
        # columns before restoring the reading source and audience below.
        if current_version < 12:
            conn.executescript(SCHEMA_V6_SQL)
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(outreach_intents)").fetchall()}
            for col, ddl in (
                ("kind", "TEXT NOT NULL DEFAULT 'discussion'"),
                ("source", "TEXT NOT NULL DEFAULT 'manual'"),
                ("source_ref", "TEXT NOT NULL DEFAULT ''"),
                ("audience_scope", "TEXT NOT NULL DEFAULT ''"),
                ("target_umos_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("payload_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("heat", "REAL NOT NULL DEFAULT 0.5"),
                ("dedupe_key", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "REAL NOT NULL DEFAULT 0"),
                ("defer_count", "INTEGER NOT NULL DEFAULT 0"),
                ("next_consider_after", "REAL NOT NULL DEFAULT 0"),
                ("last_considered_at", "REAL NOT NULL DEFAULT 0"),
                ("drop_reason", "TEXT NOT NULL DEFAULT ''"),
                ("claimed_at", "REAL NOT NULL DEFAULT 0"),
                ("claimed_by", "TEXT NOT NULL DEFAULT ''"),
                ("sent_at", "REAL NOT NULL DEFAULT 0"),
                ("sent_umo", "TEXT NOT NULL DEFAULT ''"),
                ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in cols:
                    conn.execute(f"ALTER TABLE outreach_intents ADD COLUMN {col} {ddl}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_outreach_persona_due ON outreach_intents(persona_id, status, next_consider_after)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_outreach_dedupe ON outreach_intents(persona_id, dedupe_key)")
        if current_version < 7:
            conn.executescript(SCHEMA_V7_SQL)
        if current_version < 8:
            conn.executescript(SCHEMA_V8_SQL)
        if current_version < 9:
            conn.executescript(SCHEMA_V9_SQL)
        if current_version < 10:
            conn.executescript(SCHEMA_V10_SQL)
        if current_version < 12:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(outreach_intents)")}
            if "claimed_umo" not in cols:
                conn.execute("ALTER TABLE outreach_intents ADD COLUMN claimed_umo TEXT NOT NULL DEFAULT ''")
            # The v6 ALTERs left v5 rows with all the new source/audience defaults.
            # Repair those rows even on v6-v10 databases. A lease can have changed
            # updated_at in the meantime, so identify them by the missing bindings.
            conn.execute(
                "UPDATE outreach_intents SET "
                "source=CASE WHEN source_event_id<>'' THEN 'reading' ELSE 'manual' END, "
                "source_ref=source_event_id, "
                "target_umos_json=CASE WHEN trim(target_umo)<>'' THEN json_array(target_umo) ELSE '[]' END, "
                "audience_scope=CASE WHEN instr(target_umo, ':')>0 THEN 'umo:'||target_umo "
                "WHEN trim(target_umo)<>'' THEN 'group:'||target_umo ELSE '' END, "
                "status=CASE WHEN trim(target_umo)='' THEN 'cancelled' ELSE status END, "
                "drop_reason=CASE WHEN trim(target_umo)='' THEN 'missing_legacy_target' ELSE drop_reason END, "
                "claimed_by=CASE WHEN trim(target_umo)='' THEN '' ELSE claimed_by END, "
                "claimed_at=CASE WHEN trim(target_umo)='' THEN 0 ELSE claimed_at END "
                "WHERE status IN ('pending','deferred','claimed') AND (expires_at=0 OR expires_at>?) "
                "AND kind='discussion' AND source='manual' AND source_ref='' "
                "AND audience_scope='' AND target_umos_json='[]' AND dedupe_key=''",
                (time.time(),),
            )
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(horizon_sources)")}
            if "revision" not in cols:
                conn.execute("ALTER TABLE horizon_sources ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            conn.executescript(SCHEMA_V12_SQL)
            if current_version:
                backfill_interest_sources(conn)

    def get_config_overrides(self) -> dict[str, Any]:
        rows = self.fetchall("SELECT key, value_json FROM world_config WHERE key NOT LIKE '\\_%' ESCAPE '\\'")
        return {r["key"]: self.loads_json(r["value_json"], None) for r in rows}

    def save_config_overrides(self, data: dict[str, Any]) -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute("DELETE FROM world_config WHERE key NOT LIKE '\\_%' ESCAPE '\\'")
            conn.executemany(
                "INSERT OR REPLACE INTO world_config VALUES (?, ?, ?)",
                [(str(k), self.dumps_json(v), now) for k, v in data.items() if not str(k).startswith("_")],
            )

    def get_internal_state(self, key: str, default: Any = None) -> Any:
        r = self.fetchone("SELECT value_json FROM world_config WHERE key = ?", (f"_{key}",))
        return self.loads_json(r["value_json"], default) if r else default

    def set_internal_state(self, key: str, value: Any) -> None:
        self.execute("INSERT OR REPLACE INTO world_config VALUES (?, ?, ?)", (f"_{key}", self.dumps_json(value), time.time()))

    # ---- Persona Discovery ----

    def list_personas(self) -> list[str]:
        """Return all distinct non-empty persona_ids present across World & Horizons tables."""
        tables = (
            "persona_clock", "life_events", "character_cards", "world_maps", "room_scenes",
            "creative_projects", "horizon_sources", "horizon_books", "reading_notes",
            "staged_interests", "discussion_topics",
        )
        seen: list[str] = []
        seen_set: set[str] = set()
        for tbl in tables:
            for r in self.fetchall(f"SELECT DISTINCT persona_id FROM {tbl} WHERE persona_id != '' ORDER BY persona_id"):
                pid = str(r["persona_id"] or "").strip()
                if pid and pid not in seen_set:
                    seen_set.add(pid)
                    seen.append(pid)
        non_default = [p for p in seen if p != "default"]
        return non_default + (["default"] if "default" in seen_set else [])

    # ---- Persona Clock & Narrative ----

    def get_clock(
        self, persona_id: str, *, default_tz: str = DEFAULT_TIMEZONE, default_quiet_hours: str = DEFAULT_QUIET_HOURS
    ) -> PersonaClockState:
        row = self.fetchone("SELECT state_json FROM persona_clock WHERE persona_id = ?", (persona_id,))
        data = self.loads_json(row["state_json"], {}) if row else {}
        data.setdefault("persona_id", persona_id)
        data["timezone"] = data.get("timezone") or default_tz
        data["quiet_hours"] = data.get("quiet_hours") or default_quiet_hours
        return PersonaClockState.from_dict(data)

    def save_clock(self, clock: PersonaClockState) -> PersonaClockState:
        clock.updated_at = time.time()
        self.execute(
            "INSERT OR REPLACE INTO persona_clock(persona_id, state_json, updated_at) VALUES (?, ?, ?)",
            (clock.persona_id, self.dumps_json(clock.to_dict(include_plan_versions=True)), clock.updated_at),
        )
        return clock

    def add_life_event(self, event: LifeEvent) -> LifeEvent:
        self.execute(
            "INSERT INTO life_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.event_id, event.persona_id, event.kind, event.title, event.detail,
                event.cause_event_id, event.fact_kind, event.occurred_at, self.dumps_json(event.metadata),
            ),
        )
        return event

    def list_life_events(
        self, persona_id: str, *, kind: str = "", query: str = "", limit: int = 30, offset: int = 0
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM life_events WHERE persona_id = ?"
        params: list[Any] = [persona_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if query:
            like = f"%{query}%"
            sql += " AND (title LIKE ? OR detail LIKE ?)"
            params.extend([like, like])
        sql += " ORDER BY occurred_at DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(limit, 200)), max(0, int(offset))])
        rows = self.fetchall(sql, params)
        for r in rows:
            r["metadata"] = self.loads_json(r.pop("metadata_json", "{}"), {})
        return rows

    def count_life_events(self, persona_id: str, *, kind: str = "", query: str = "") -> int:
        sql = "SELECT COUNT(*) AS cnt FROM life_events WHERE persona_id = ?"
        params: list[Any] = [persona_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if query:
            like = f"%{query}%"
            sql += " AND (title LIKE ? OR detail LIKE ?)"
            params.extend([like, like])
        row = self.fetchone(sql, params)
        return int(row["cnt"]) if row else 0

    def delete_life_event(self, event_id: str) -> bool:
        return self.execute("DELETE FROM life_events WHERE event_id = ?", (event_id,)).rowcount > 0

    def delete_outreach(self, intent_id: str) -> bool:
        return self.execute("DELETE FROM outreach_intents WHERE intent_id = ?", (intent_id,)).rowcount > 0

    def delete_project(self, project_id: str) -> bool:
        return self.execute("DELETE FROM creative_projects WHERE project_id = ?", (project_id,)).rowcount > 0

    def save_postcard(self, item: dict[str, Any]) -> dict[str, Any]:
        file_path = str(item.get("file_path") or "").strip()
        job_id = str(item.get("job_id") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        raw_data_url = str(item.get("data_url") or "")
        # Never persist Base64 PNG/image blobs in SQLite when file_path exists or blob exceeds tiny inline SVG size.
        is_b64_image = raw_data_url.startswith("data:image/") and ";base64," in raw_data_url
        stored_data_url = "" if (file_path or (is_b64_image and len(raw_data_url) > 16_384)) else raw_data_url
        meta = {"file_path": file_path, "job_id": job_id, "prompt": prompt}
        self.execute(
            "INSERT OR REPLACE INTO postcards(postcard_id, persona_id, shot, caption, renderer, mime, data_url, created_at, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["postcard_id"], item["persona_id"], item.get("shot", "auto"), item.get("caption", ""),
                item.get("renderer", "svg_fallback"), item.get("mime", "image/png"),
                stored_data_url, float(item.get("created_at") or time.time()), self.dumps_json(meta),
            ),
        )
        self.execute(
            """DELETE FROM postcards WHERE persona_id = ? AND postcard_id NOT IN (
               SELECT postcard_id FROM postcards WHERE persona_id = ? ORDER BY created_at DESC LIMIT 30)""",
            (item["persona_id"], item["persona_id"]),
        )
        return item

    def list_postcards(self, persona_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.fetchall(
            "SELECT * FROM postcards WHERE persona_id = ? ORDER BY created_at DESC LIMIT ?",
            (persona_id, max(1, min(limit, 50))),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            meta = self.loads_json(r.pop("meta_json", "{}"), {})
            if isinstance(meta, dict):
                r["file_path"] = str(meta.get("file_path") or "")
                r["job_id"] = str(meta.get("job_id") or "")
                r["prompt"] = str(meta.get("prompt") or "")
            out.append(r)
        return out

    def delete_postcard(self, postcard_id: str) -> bool:
        return self.execute("DELETE FROM postcards WHERE postcard_id = ?", (postcard_id,)).rowcount > 0

    def save_outreach(self, intent: OutreachIntent) -> OutreachIntent:
        cols = (
            "intent_id", "persona_id", "target_umo", "topic", "draft_text", "status", "source_event_id",
            "created_at", "expires_at", "kind", "source", "source_ref", "audience_scope", "target_umos_json",
            "payload_json", "heat", "dedupe_key", "updated_at", "defer_count", "next_consider_after",
            "last_considered_at", "drop_reason", "claimed_at", "claimed_by", "sent_at", "sent_umo", "fail_count",
        )
        vals = (
            intent.intent_id, intent.persona_id, intent.target_umo, intent.topic, intent.draft_text, intent.status,
            intent.source_event_id, intent.created_at, intent.expires_at, intent.kind, intent.source, intent.source_ref,
            intent.audience_scope, self.dumps_json(intent.target_umos or []), self.dumps_json(intent.payload or {}),
            float(intent.heat), intent.dedupe_key, float(intent.updated_at or intent.created_at), int(intent.defer_count),
            float(intent.next_consider_after), float(intent.last_considered_at), intent.drop_reason, float(intent.claimed_at),
            intent.claimed_by, float(intent.sent_at), intent.sent_umo, int(intent.fail_count),
        )
        self.execute(
            f"INSERT OR REPLACE INTO outreach_intents ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", vals
        )
        return intent

    def count_recent_outreach(self, persona_id: str, target_umo: str, *, now: float) -> int:
        row = self.fetchone(
            "SELECT COUNT(*) AS cnt FROM outreach_intents WHERE persona_id = ? AND target_umo = ? "
            "AND created_at > ? AND created_at <= ?",
            (persona_id, target_umo, now - 3600.0, now),
        )
        return int(row["cnt"]) if row else 0

    def list_outreach(self, persona_id: str, *, status: str = "") -> list[dict[str, Any]]:
        eff = "" if str(status or "").strip().lower() == "all" else str(status or "").strip()
        if eff:
            return self.fetchall(
                "SELECT * FROM outreach_intents WHERE persona_id = ? AND status = ? ORDER BY created_at DESC LIMIT 50",
                (persona_id, eff),
            )
        return self.fetchall(
            "SELECT * FROM outreach_intents WHERE persona_id = ? ORDER BY created_at DESC LIMIT 50",
            (persona_id,),
        )

    def save_project(self, project: CreativeProject) -> CreativeProject:
        project.updated_at = time.time()
        payload = project.to_dict()
        legacy = self.fetchone("SELECT project_json FROM creative_projects WHERE project_id=? AND persona_id=?",
                               (project.project_id, project.persona_id))
        if legacy:
            payload = {**self.loads_json(legacy["project_json"], {}), **payload}
            if "total_chars" in payload:
                payload["total_chars"] = sum(len(str(c.get("text") or "")) for c in project.chapters or project.parts
                                             if isinstance(c, dict)) or len(project.outline)
        self.execute(
            "INSERT OR REPLACE INTO creative_projects VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                project.project_id, project.persona_id, project.title, project.status,
                project.stage, self.dumps_json(payload), project.updated_at,
            ),
        )
        return project

    def list_projects(self, persona_id: str) -> list[dict[str, Any]]:
        rows = self.fetchall(
            "SELECT project_json FROM creative_projects WHERE persona_id = ? ORDER BY updated_at DESC LIMIT 50",
            (persona_id,),
        )
        return [self.loads_json(r["project_json"], {}) for r in rows]

    def get_project(self, project_id: str) -> CreativeProject | None:
        row = self.fetchone("SELECT project_json FROM creative_projects WHERE project_id = ?", (project_id,))
        if not row:
            return None
        return CreativeProject.from_dict(self.loads_json(row["project_json"], {}))

    # ---- Character Cards & WorldBooks ----

    def save_card(self, card: CharacterCard) -> CharacterCard:
        card.updated_at = time.time()
        self.execute(
            "INSERT OR REPLACE INTO character_cards VALUES (?, ?, ?, ?, ?)",
            (card.id, card.persona_id, card.name, self.dumps_json(card.to_dict()), card.updated_at),
        )
        return card

    def list_cards(self) -> list[CharacterCard]:
        rows = self.fetchall("SELECT card_json FROM character_cards ORDER BY updated_at DESC")
        return [CharacterCard.from_dict(self.loads_json(r["card_json"], {})) for r in rows]

    def get_card(self, card_id: str) -> CharacterCard | None:
        row = self.fetchone("SELECT card_json FROM character_cards WHERE card_id = ?", (card_id,))
        return CharacterCard.from_dict(self.loads_json(row["card_json"], {})) if row else None

    def get_card_by_persona(self, persona_id: str) -> CharacterCard | None:
        row = self.fetchone(
            "SELECT card_json FROM character_cards WHERE persona_id = ? ORDER BY updated_at DESC LIMIT 1",
            (persona_id,),
        )
        return CharacterCard.from_dict(self.loads_json(row["card_json"], {})) if row else None

    def delete_card(self, card_id: str) -> bool:
        return self.execute("DELETE FROM character_cards WHERE card_id = ?", (card_id,)).rowcount > 0

    def save_worldbook(self, book: WorldBook) -> WorldBook:
        book.updated_at = time.time()
        self.execute(
            "INSERT OR REPLACE INTO worldbooks VALUES (?, ?, ?, ?, ?)",
            (book.id, book.name, int(book.enabled), self.dumps_json(book.to_dict()), book.updated_at),
        )
        return book

    def list_worldbooks(self) -> list[WorldBook]:
        rows = self.fetchall("SELECT book_json FROM worldbooks ORDER BY updated_at DESC")
        return [WorldBook.from_dict(self.loads_json(r["book_json"], {})) for r in rows]

    def get_worldbook(self, book_id: str) -> WorldBook | None:
        row = self.fetchone("SELECT book_json FROM worldbooks WHERE book_id = ?", (book_id,))
        return WorldBook.from_dict(self.loads_json(row["book_json"], {})) if row else None

    def delete_worldbook(self, book_id: str) -> bool:
        return self.execute("DELETE FROM worldbooks WHERE book_id = ?", (book_id,)).rowcount > 0

    # ---- Map, Weather, Room Scenes ----

    def get_map(self, persona_id: str) -> dict[str, Any] | None:
        row = self.fetchone("SELECT map_json FROM world_maps WHERE persona_id = ?", (persona_id,))
        return self.loads_json(row["map_json"], None) if row else None

    def save_map(self, persona_id: str, mode: str, revision: int, doc: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        self.execute(
            "INSERT OR REPLACE INTO world_maps VALUES (?, ?, ?, ?, ?)",
            (persona_id, mode, revision, self.dumps_json(doc), now),
        )
        return doc

    def get_weather_record(self, persona_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        row = self.fetchone("SELECT settings_json, snapshot_json FROM weather_cache WHERE persona_id = ?", (persona_id,))
        if not row:
            return {}, None
        return self.loads_json(row["settings_json"], {}), self.loads_json(row["snapshot_json"], None)

    def save_weather_record(self, persona_id: str, settings: dict[str, Any], snapshot: dict[str, Any]) -> None:
        self.execute(
            "INSERT OR REPLACE INTO weather_cache VALUES (?, ?, ?, ?)",
            (persona_id, self.dumps_json(settings), self.dumps_json(snapshot), time.time()),
        )

    def get_scene(self, persona_id: str) -> dict[str, Any] | None:
        row = self.fetchone("SELECT scene_json FROM room_scenes WHERE persona_id = ?", (persona_id,))
        return self.loads_json(row["scene_json"], None) if row else None

    def save_scene(self, persona_id: str, revision: int, state: dict[str, Any]) -> dict[str, Any]:
        self.execute(
            "INSERT OR REPLACE INTO room_scenes VALUES (?, ?, ?, ?)",
            (persona_id, revision, self.dumps_json(state), time.time()),
        )
        return state

    # ---- Horizons (Per-Persona Isolated, delegated to HorizonsRepository) ----

    @contextmanager
    def reading_transaction(self) -> Iterator[None]:
        # The SDK opens nested SAVEPOINTs lazily. Start the enclosing write
        # before any nested repository calls so RELEASE cannot commit early.
        with self.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            yield

    def update_reading_proposal(self, note_id: str, value: dict[str, Any] | None = None) -> dict[str, Any]:
        """Store a pending proposal or consume it in the note's transaction."""
        saved = self.get_internal_state("pending_proposals", {})
        pending = saved if isinstance(saved, dict) else {}
        previous = pending.pop(note_id, None)
        if value is not None:
            pending[note_id] = value
            while len(pending) > 100:
                pending.pop(next(iter(pending)))
        if previous is not None or value is not None:
            self.set_internal_state("pending_proposals", pending)
        return previous if isinstance(previous, dict) else {}

    def save_horizon_source(self, src: HorizonSource) -> HorizonSource:
        return self._horizons.save_horizon_source(src)

    def edit_horizon_source(self, src: HorizonSource) -> HorizonSource | None:
        return self._horizons.edit_horizon_source(src)

    def list_horizon_sources(self, persona_id: str) -> list[HorizonSource]:
        return self._horizons.list_horizon_sources(persona_id)

    def get_horizon_source(self, source_id: str) -> HorizonSource | None:
        return self._horizons.get_horizon_source(source_id)

    def delete_horizon_source(self, source_id: str) -> bool:
        return self._horizons.delete_horizon_source(source_id)

    def poll_snapshot(self, persona_id: str, source_id: str) -> tuple[HorizonSource, int] | None:
        return self._horizons.poll_snapshot(persona_id, source_id)

    def commit_horizon_poll(self, src: HorizonSource, revision: int, candidates: list[HorizonCandidate]) -> bool:
        return self._horizons.commit_horizon_poll(src, revision, candidates)

    def upsert_candidate(self, cand: HorizonCandidate) -> HorizonCandidate:
        return self._horizons.upsert_candidate(cand)

    def count_candidates(self, persona_id: str, *, status: str = "new") -> int:
        return self._horizons.count_candidates(persona_id, status=status)

    def list_candidates(self, persona_id: str, *, status: str = "new", limit: int = 30, offset: int = 0) -> list[HorizonCandidate]:
        return self._horizons.list_candidates(persona_id, status=status, limit=limit, offset=offset)

    def get_candidate(self, candidate_id: str) -> HorizonCandidate | None:
        return self._horizons.get_candidate(candidate_id)

    def delete_candidate(self, candidate_id: str) -> bool:
        return self._horizons.delete_candidate(candidate_id)

    def get_book_chapters_meta(self, book_id: str) -> dict[str, Any] | None:
        return self._horizons.get_book_chapters_meta(book_id)

    def delete_book(self, book_id: str) -> bool:
        return self._horizons.delete_book(book_id)

    def delete_note(self, note_id: str) -> bool:
        with self.reading_transaction():
            if not self._horizons.delete_note(note_id):
                return False
            self.update_reading_proposal(note_id)
            return True

    def boost_interest(self, interest_id: str, *, delta: float = 0.8) -> dict[str, Any] | None:
        return self._horizons.boost_interest(interest_id, delta=delta)

    def delete_interest(self, interest_id: str) -> bool:
        return self._horizons.delete_interest(interest_id)

    def delete_discussion(self, topic_id: str) -> bool:
        return self._horizons.delete_discussion(topic_id)

    def update_discussion(self, topic_id: str, *, topic: str | None = None, question: str | None = None, status: str | None = None) -> dict[str, Any] | None:
        return self._horizons.update_discussion(topic_id, topic=topic, question=question, status=status)

    def set_candidate_status(self, candidate_id: str, status: str) -> None:
        self._horizons.set_candidate_status(candidate_id, status)

    def save_book(self, persona_id: str, book: dict[str, Any]) -> dict[str, Any]:
        return self._horizons.save_book(persona_id, book)

    def list_books(self, persona_id: str) -> list[dict[str, Any]]:
        return self._horizons.list_books(persona_id)

    def get_book_chapter(self, book_id: str, chapter_index: int) -> dict[str, str] | None:
        return self._horizons.get_book_chapter(book_id, chapter_index)

    def update_book_progress(self, book_id: str, *, chapter_index: int, status: str, continuity: dict[str, Any]) -> None:
        self._horizons.update_book_progress(book_id, chapter_index=chapter_index, status=status, continuity=continuity)

    def advance_book(self, book: dict[str, Any], *, note_id: str = "", continuity: dict[str, Any] | None = None) -> bool:
        return self._horizons.books.advance(book, note_id=note_id, continuity=continuity)

    def verified_continuity(self, persona_id: str, book_id: str) -> dict[str, str]:
        return self._horizons.books.verified(persona_id, book_id)

    def get_note(self, persona_id: str, note_id: str) -> ReadingNote | None:
        return self._horizons.get_note(persona_id, note_id)

    def prune_old_records(
        self, persona_id: str, *, max_events: int = 200, max_candidates: int = 200, max_discussions: int = 60
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """DELETE FROM life_events WHERE persona_id = ? AND event_id NOT IN (
                   SELECT event_id FROM life_events WHERE persona_id = ? ORDER BY occurred_at DESC LIMIT ?)""",
                (persona_id, persona_id, max_events),
            )
            conn.execute(
                """DELETE FROM horizon_candidates WHERE persona_id = ? AND status != 'new' AND candidate_id NOT IN (
                   SELECT candidate_id FROM horizon_candidates WHERE persona_id = ? ORDER BY published_at DESC LIMIT ?)""",
                (persona_id, persona_id, max_candidates),
            )
            conn.execute(
                """DELETE FROM discussion_topics WHERE persona_id = ? AND topic_id NOT IN (
                   SELECT topic_id FROM discussion_topics WHERE persona_id = ? ORDER BY created_at DESC LIMIT ?)""",
                (persona_id, persona_id, max_discussions),
            )

    def save_note(self, note: ReadingNote) -> ReadingNote:
        return self._horizons.save_note(note)

    def list_notes(self, persona_id: str, *, review_state: str = "", limit: int = 40) -> list[ReadingNote]:
        return self._horizons.list_notes(persona_id, review_state=review_state, limit=limit)

    def count_notes_since(self, persona_id: str, since_ts: float) -> int:
        return self._horizons.count_notes_since(persona_id, since_ts)

    def record_read(self, persona_id: str, read_id: str, completed_at: float) -> None:
        self._horizons.record_read(persona_id, read_id, completed_at)

    def count_reads_since(self, persona_id: str, since_ts: float) -> int:
        return self._horizons.count_reads_since(persona_id, since_ts)

    def upsert_interest(self, interest: StagedInterest, *, note_id: str = "") -> StagedInterest:
        return self._horizons.upsert_interest(interest, note_id=note_id)

    def list_interests(self, persona_id: str) -> list[StagedInterest]:
        return self._horizons.list_interests(persona_id)

    def save_discussion(self, disc: DiscussionTopic) -> DiscussionTopic:
        return self._horizons.save_discussion(disc)

    def list_discussions(self, persona_id: str, *, group_id: str = "", status: str = "open") -> list[DiscussionTopic]:
        return self._horizons.list_discussions(persona_id, group_id=group_id, status=status)
