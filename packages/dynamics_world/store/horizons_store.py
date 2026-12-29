"""SQLite repository for Horizons sources, candidates, books, notes, interests, and discussions."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk import SQLiteStore

from ..models import (
    DiscussionTopic,
    HorizonCandidate,
    HorizonSource,
    ReadingNote,
    StagedInterest,
    new_uid,
)
from . import reading_sources
from .book_continuity import BookContinuity
from .reading_interests import ReadingInterests


class HorizonsRepository:
    """Persists per-persona Horizons tables on top of `WorldSQLiteStore`."""

    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self.books = BookContinuity(store)
        self.interests = ReadingInterests(store)
        reading_sources.ensure_bindings(store)

    def prune(self, persona_id: str, max_events: int, max_candidates: int, max_discussions: int) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """DELETE FROM life_events WHERE persona_id = ? AND event_id NOT IN (
                   SELECT event_id FROM life_events WHERE persona_id = ? ORDER BY occurred_at DESC LIMIT ?)""",
                (persona_id, persona_id, max_events),
            )
            self._prune_sources(persona_id, max_candidates, max_discussions)

    def _prune_sources(self, persona_id: str, max_candidates: int, max_discussions: int) -> None:
        self.store.execute(
            """DELETE FROM horizon_candidates AS c WHERE c.persona_id=? AND status!='new'
               AND candidate_id NOT IN (SELECT candidate_id FROM horizon_candidates
                    WHERE persona_id=? ORDER BY published_at DESC LIMIT ?)
               AND NOT EXISTS (SELECT 1 FROM reading_notes n WHERE n.persona_id=c.persona_id
                    AND n.candidate_id=c.candidate_id AND n.review_state IN ('approved','pending_review','held'))""",
            (persona_id, persona_id, max_candidates),
        )
        self.store.execute(
            """DELETE FROM discussion_topics AS d WHERE d.persona_id=? AND topic_id NOT IN (
                SELECT topic_id FROM discussion_topics WHERE persona_id=? ORDER BY created_at DESC LIMIT ?)
                AND NOT EXISTS (SELECT 1 FROM outreach_intents i WHERE i.persona_id=d.persona_id
                    AND i.source='reading' AND i.status IN ('pending','deferred','claimed')
                    AND coalesce(nullif(i.source_ref,''),i.source_event_id)=d.note_id)""",
            (persona_id, persona_id, max_discussions),
        )
        self.store.execute("DELETE FROM discussion_rooms WHERE topic_id NOT IN (SELECT topic_id FROM discussion_topics)")

    def _row_to_source(self, r: dict[str, Any]) -> HorizonSource:
        return HorizonSource(
            source_id=r["source_id"], persona_id=r["persona_id"], provider_id=r["provider_id"],
            source_kind=r["source_kind"], name=r["name"],
            config=self.store.loads_json(r["config_json"], {}), cursor=self.store.loads_json(r["cursor_json"], {}),
            enabled=bool(r["enabled"]), cooldown_until=float(r["cooldown_until"]),
            last_polled_at=float(r["last_polled_at"]), last_error=r["last_error"], created_at=float(r["created_at"]),
        )

    def _row_to_candidate(self, r: dict[str, Any]) -> HorizonCandidate:
        return HorizonCandidate(
            candidate_id=r["candidate_id"], persona_id=r["persona_id"], source_id=r["source_id"],
            provider_id=r["provider_id"], source_kind=r["source_kind"], external_id=r["external_id"],
            title=r["title"], creator=r["creator"], summary=r["summary"], url=r["url"],
            full_text=r["full_text"], content_ready=bool(r["content_ready"]), status=r["status"],
            published_at=float(r["published_at"]), meta=self.store.loads_json(r["meta_json"], {}), revision=r["revision"],
        )

    def save_horizon_source(self, src: HorizonSource) -> HorizonSource:
        self.store.execute(
            """INSERT INTO horizon_sources(
                   source_id,persona_id,provider_id,source_kind,name,config_json,cursor_json,enabled,
                   cooldown_until,last_polled_at,last_error,created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source_id) DO UPDATE SET
                   name=excluded.name,config_json=excluded.config_json,enabled=excluded.enabled,
                   provider_id=excluded.provider_id,source_kind=excluded.source_kind,
                   cursor_json=excluded.cursor_json,cooldown_until=excluded.cooldown_until,
                   last_polled_at=excluded.last_polled_at,last_error=excluded.last_error,
                   revision=horizon_sources.revision+1""",
            (
                src.source_id, src.persona_id, src.provider_id, src.source_kind, src.name,
                self.store.dumps_json(src.config), self.store.dumps_json(src.cursor), int(src.enabled),
                src.cooldown_until, src.last_polled_at, src.last_error, src.created_at,
            ),
        )
        return src

    def edit_horizon_source(self, src: HorizonSource) -> HorizonSource | None:
        with self.store.transaction() as conn:
            updated = conn.execute(
                """UPDATE horizon_sources SET name=?,config_json=?,enabled=?,revision=revision+1
                   WHERE persona_id=? AND source_id=?""",
                (src.name, self.store.dumps_json(src.config), int(src.enabled), src.persona_id, src.source_id),
            )
            return self.get_horizon_source(src.source_id) if updated.rowcount else None

    def list_horizon_sources(self, persona_id: str) -> list[HorizonSource]:
        rows = self.store.fetchall(
            "SELECT * FROM horizon_sources WHERE persona_id = ? ORDER BY created_at DESC",
            (persona_id,),
        )
        return [self._row_to_source(r) for r in rows]

    def get_horizon_source(self, source_id: str) -> HorizonSource | None:
        r = self.store.fetchone("SELECT * FROM horizon_sources WHERE source_id = ?", (source_id,))
        return self._row_to_source(r) if r else None

    def delete_horizon_source(self, source_id: str) -> bool:
        return self.store.execute("DELETE FROM horizon_sources WHERE source_id = ?", (source_id,)).rowcount > 0

    def poll_snapshot(self, persona_id: str, source_id: str) -> tuple[HorizonSource, int] | None:
        row = self.store.fetchone(
            "SELECT * FROM horizon_sources WHERE persona_id=? AND source_id=? AND enabled=1",
            (persona_id, source_id),
        )
        return (self._row_to_source(row), int(row["revision"])) if row else None

    def commit_horizon_poll(self, src: HorizonSource, revision: int, candidates: list[HorizonCandidate]) -> dict | None:
        # The cursor and its batch are one write. A stale worker cannot recreate
        # a source or import items after a toggle, edit or competing poll.
        with self.store.transaction() as conn:
            updated = conn.execute(
                """UPDATE horizon_sources SET cursor_json=?,cooldown_until=?,last_polled_at=?,last_error=?,
                       revision=revision+1
                   WHERE persona_id=? AND source_id=? AND enabled=1 AND revision=? AND created_at=?""",
                (self.store.dumps_json(src.cursor), src.cooldown_until, src.last_polled_at, src.last_error,
                 src.persona_id, src.source_id, revision, src.created_at),
            )
            if not updated.rowcount:
                return None
            counts = {"inserted": 0, "updated": 0, "duplicate": 0}
            for candidate in candidates:
                previous = conn.execute(
                    "SELECT revision FROM horizon_candidates WHERE persona_id=? AND source_id=? AND external_id=?",
                    (candidate.persona_id, candidate.source_id, candidate.external_id),
                ).fetchone()
                result = self.upsert_candidate(candidate)
                if previous is None:
                    counts["inserted"] += 1
                elif previous["revision"] != result.revision:
                    counts["updated"] += 1
                else:
                    counts["duplicate"] += 1
            return counts

    def upsert_candidate(self, cand: HorizonCandidate) -> HorizonCandidate:
        self.store.execute(
            """INSERT INTO horizon_candidates(candidate_id,persona_id,source_id,provider_id,source_kind,
               external_id,title,creator,summary,url,full_text,content_ready,status,published_at,meta_json,revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(persona_id, source_id, external_id) DO UPDATE SET
               title=excluded.title, summary=excluded.summary,
               full_text=CASE WHEN excluded.full_text != '' THEN excluded.full_text ELSE horizon_candidates.full_text END,
               content_ready=MAX(horizon_candidates.content_ready, excluded.content_ready),
               revision=excluded.revision WHERE horizon_candidates.status='new' AND (
                   title<>excluded.title OR summary<>excluded.summary OR content_ready<excluded.content_ready OR
                   (excluded.full_text<>'' AND full_text<>excluded.full_text))""",
            (
                cand.candidate_id, cand.persona_id, cand.source_id, cand.provider_id, cand.source_kind,
                cand.external_id, cand.title, cand.creator, cand.summary, cand.url, cand.full_text,
                int(cand.content_ready), cand.status, cand.published_at, self.store.dumps_json(cand.meta), new_uid("rev_"),
            ),
        )
        row = self.store.fetchone("SELECT * FROM horizon_candidates WHERE persona_id=? AND source_id=? AND external_id=?",
                                  (cand.persona_id, cand.source_id, cand.external_id))
        return self._row_to_candidate(row) if row else cand

    def count_candidates(self, persona_id: str, *, status: str = "new") -> int:
        eff = "" if str(status or "").strip().lower() == "all" else str(status or "").strip()
        sql = "SELECT COUNT(*) AS cnt FROM horizon_candidates WHERE persona_id = ?" + (" AND status = ?" if eff else "")
        row = self.store.fetchone(sql, (persona_id, eff) if eff else (persona_id,))
        return int(row["cnt"]) if row else 0

    def list_candidates(self, persona_id: str, *, status: str = "new", limit: int = 30, offset: int = 0) -> list[HorizonCandidate]:
        eff = "" if str(status or "").strip().lower() == "all" else str(status or "").strip()
        sql = (
            "SELECT * FROM horizon_candidates WHERE persona_id = ?"
            + (" AND status = ?" if eff else "")
            + " ORDER BY published_at DESC LIMIT ? OFFSET ?"
        )
        params: list[Any] = [persona_id, *([eff] if eff else []), max(1, min(limit, 200)), max(0, int(offset))]
        return [self._row_to_candidate(r) for r in self.store.fetchall(sql, params)]

    def get_candidate(self, candidate_id: str) -> HorizonCandidate | None:
        r = self.store.fetchone("SELECT * FROM horizon_candidates WHERE candidate_id = ?", (candidate_id,))
        return self._row_to_candidate(r) if r else None

    def delete_candidate(self, candidate_id: str) -> bool:
        with self.store.reading_transaction():
            self._revoke_candidate(candidate_id)
            return self.store.execute("DELETE FROM horizon_candidates WHERE candidate_id=?", (candidate_id,)).rowcount > 0

    def _revoke_candidate(self, candidate_id: str) -> None:
        if not candidate_id:
            return
        rows = self.store.fetchall(
            "SELECT n.* FROM reading_notes n JOIN horizon_candidates c USING(persona_id,candidate_id) "
            "WHERE c.candidate_id=? AND n.review_state IN ('approved','pending_review','held')", (candidate_id,),
        )
        for row in rows:
            note = self.get_note(row["persona_id"], row["note_id"])
            if note is None:
                continue
            note.review_state, note.review_reason = "revoked", "候选已撤销"
            self.save_note(note)

    def set_candidate_status(self, candidate_id: str, status: str) -> None:
        with self.store.reading_transaction():
            if status in {"new", "skipped"}:
                self._revoke_candidate(candidate_id)
            self.store.execute("UPDATE horizon_candidates SET status=?,revision=? WHERE candidate_id=? AND status<>?",
                               (status, new_uid("rev_"), candidate_id, status))

    def get_book_chapters_meta(self, book_id: str) -> dict[str, Any] | None:
        r = self.store.fetchone("SELECT * FROM horizon_books WHERE book_id = ?", (book_id,))
        if not r:
            return None
        chapters = self.store.loads_json(r["chapters_json"], [])
        return {
            "book_id": r["book_id"], "persona_id": r["persona_id"], "title": r["title"],
            "author": r["author"], "source_kind": r["source_kind"], "status": r["status"],
            "chapter_index": r["chapter_index"], "total_chapters": r["total_chapters"],
            "continuity": self.store.loads_json(r["continuity_json"], {}), "updated_at": r["updated_at"],
            "chapters_meta": [
                {"index": i, "label": str(ch.get("label") or f"第{i + 1}章"), "chars": len(str(ch.get("text") or ""))}
                for i, ch in enumerate(chapters) if isinstance(ch, dict)
            ],
        }

    def delete_book(self, book_id: str) -> bool:
        with self.store.reading_transaction():
            self._withdraw_chapters(book_id, 0)
            return self.store.execute("DELETE FROM horizon_books WHERE book_id = ?", (book_id,)).rowcount > 0

    def _withdraw_chapters(self, book_id: str, cursor: int) -> None:
        rows = self.store.fetchall(
            "SELECT n.* FROM reading_notes n JOIN horizon_books b "
            "ON n.candidate_id=b.book_id AND n.persona_id=b.persona_id WHERE b.book_id=? AND n.source_kind='ebook' "
            "AND n.review_state IN ('approved','pending_review','held') AND (n.chapter_number>? OR n.chapter_number=0)",
            (book_id, cursor),
        )
        for row in rows:
            note = self.get_note(row["persona_id"], row["note_id"])
            if note is None:
                continue
            note.review_state, note.review_reason = "revoked", "书籍已移除或进度已回退"
            self.save_note(note)

    def delete_note(self, note_id: str) -> bool:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM reading_notes WHERE note_id=?", (note_id,)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM reading_notes WHERE note_id=?", (note_id,))
            self._withdraw_note(row["persona_id"], note_id, deleted=True)
            self.store.execute("DELETE FROM reading_visibility WHERE note_id=?", (note_id,))
            self.store.update_reading_proposal(note_id)
            if row["source_kind"] == "ebook":
                self.books.note_changed(row["persona_id"], row["candidate_id"], note_id, deleted=True)
            return True

    def _withdraw_note(self, persona_id: str, note_id: str, *, deleted: bool = False) -> None:
        reading_sources.cancel_note(self.store, persona_id, note_id)
        if deleted:
            self.store.execute("DELETE FROM discussion_topics WHERE persona_id=? AND note_id=?", (persona_id, note_id))
        else:
            self.store.execute(
                "UPDATE discussion_topics SET status='dismissed' WHERE persona_id=? AND note_id=? AND status='open'",
                (persona_id, note_id),
            )
        self.store.execute(
            """UPDATE life_events SET title='空闲精读',detail=''
               WHERE persona_id=? AND kind='horizons.read' AND cause_event_id=?""",
            (persona_id, note_id),
        )
        self.interests.withdraw(persona_id, note_id)

    def boost_interest(self, interest_id: str, *, delta: float = 0.8) -> dict[str, Any] | None:
        return self.interests.boost(interest_id, float(delta))

    def delete_interest(self, interest_id: str) -> bool:
        return self.store.execute("DELETE FROM staged_interests WHERE interest_id = ?", (interest_id,)).rowcount > 0

    def delete_discussion(self, topic_id: str) -> bool:
        with self.store.reading_transaction():
            row = self.store.fetchone("SELECT * FROM discussion_topics WHERE topic_id=?", (topic_id,))
            if not row:
                return False
            reading_sources.cancel_topic(self.store, row)
            return self.store.execute("DELETE FROM discussion_topics WHERE topic_id=?", (topic_id,)).rowcount > 0

    def update_discussion(
        self, topic_id: str, *, topic: str | None = None, question: str | None = None, status: str | None = None
    ) -> dict[str, Any] | None:
        with self.store.reading_transaction():
            return self._update_discussion(topic_id, topic, question, status)

    def _update_discussion(self, topic_id, topic, question, status) -> dict[str, Any] | None:
        row = self.store.fetchone("SELECT * FROM discussion_topics WHERE topic_id = ?", (topic_id,))
        if not row:
            return None
        new_topic = row["topic"] if (topic is None or not str(topic).strip()) else str(topic).strip()[:40]
        new_q = row["question"] if (question is None or not str(question).strip()) else str(question).strip()[:120]
        new_st = row["status"] if (status is None or not str(status).strip()) else str(status).strip()
        if new_st not in {"open", "used", "dismissed"}:
            raise ValueError(f"Unsupported discussion status: {new_st}")
        if (new_topic, new_q, new_st) == (row["topic"], row["question"], row["status"]):
            return row
        reading_sources.cancel_topic(self.store, row)
        revision = new_uid("rev_")
        self.store.execute(
            "UPDATE discussion_topics SET topic=?,question=?,status=?,revision=? WHERE topic_id=?",
            (new_topic, new_q, new_st, revision, topic_id),
        )
        return {**row, "topic": new_topic, "question": new_q, "status": new_st, "revision": revision}

    def save_book(self, persona_id: str, book: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO horizon_books VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    book["book_id"], persona_id, book["title"], book.get("author", ""), book.get("source_kind", "ebook"),
                    book.get("status", "reading"), int(book.get("chapter_index", 0)), int(book.get("total_chapters", 0)),
                    self.store.dumps_json(book.get("continuity", {})), self.store.dumps_json(book.get("chapters", [])), now,
                ),
            )
            self.books.set_baseline(book["book_id"], book.get("continuity") or {})
        return {**{k: v for k, v in book.items() if k != "chapters"}, "updated_at": now}

    def list_books(self, persona_id: str) -> list[dict[str, Any]]:
        """List book metadata WITHOUT loading large `chapters_json` blobs."""
        rows = self.store.fetchall(
            "SELECT book_id, persona_id, title, author, source_kind, status, chapter_index, total_chapters, continuity_json, updated_at "
            "FROM horizon_books WHERE persona_id = ? ORDER BY updated_at DESC",
            (persona_id,),
        )
        return [
            {
                "book_id": r["book_id"], "persona_id": r["persona_id"], "title": r["title"], "author": r["author"],
                "source_kind": r["source_kind"], "status": r["status"], "chapter_index": r["chapter_index"],
                "total_chapters": r["total_chapters"], "continuity": self.store.loads_json(r["continuity_json"], {}),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def get_book_chapter(self, book_id: str, chapter_index: int) -> dict[str, str] | None:
        row = self.store.fetchone("SELECT chapters_json FROM horizon_books WHERE book_id = ?", (book_id,))
        if not row:
            return None
        chapters = self.store.loads_json(row["chapters_json"], [])
        if 0 <= chapter_index < len(chapters) and isinstance(chapters[chapter_index], dict):
            return chapters[chapter_index]
        return None

    def update_book_progress(
        self, book_id: str, *, chapter_index: int, status: str, continuity: dict[str, Any]
    ) -> None:
        with self.store.reading_transaction():
            previous = self.store.fetchone("SELECT chapter_index FROM horizon_books WHERE book_id=?", (book_id,))
            self.books.manual_progress(book_id, int(chapter_index), status, continuity)
            if previous and (status == "dropped" or chapter_index < previous["chapter_index"]):
                self._withdraw_chapters(book_id, 0 if status == "dropped" else chapter_index)

    @staticmethod
    def _note(row: dict) -> ReadingNote:
        return ReadingNote(**{k: v for k, v in row.items() if v is not None})

    def get_note(self, persona_id: str, note_id: str) -> ReadingNote | None:
        row = self.store.fetchone(
            "SELECT * FROM reading_notes WHERE persona_id = ? AND note_id = ?",
            (persona_id, note_id),
        )
        if not row:
            return None
        scope = self.store.fetchone("SELECT * FROM reading_visibility WHERE note_id=? AND persona_id=?", (note_id, persona_id))
        return self._note({**row, **(scope or {})})

    def save_note(self, note: ReadingNote) -> ReadingNote:
        with self.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            previous = self.get_note(note.persona_id, note.note_id)
            conn.execute(
                """INSERT OR REPLACE INTO reading_notes(note_id,persona_id,candidate_id,source_kind,title,creator,
                   digest,reflection,watch_mode,review_state,review_reason,fact_kind,created_at,
                   candidate_revision,chapter_number,chapter_total) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    note.note_id, note.persona_id, note.candidate_id, note.source_kind, note.title, note.creator,
                    note.digest, note.reflection, note.watch_mode, note.review_state, note.review_reason,
                    note.fact_kind, note.created_at, note.candidate_revision, note.chapter_number, note.chapter_total,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO reading_visibility VALUES (?,?,?,?,?)",
                (note.note_id, note.persona_id, note.visibility, note.origin_umo, note.origin_sender),
            )
            if previous and previous.review_state == "approved" and note.review_state != "approved":
                self._withdraw_note(note.persona_id, note.note_id)
            elif previous and (previous.title, previous.digest, previous.reflection) != (note.title, note.digest, note.reflection):
                reading_sources.cancel_note(self.store, note.persona_id, note.note_id)
                self.store.update_reading_proposal(note.note_id)
            if note.review_state in {"revoked", "rejected"}:
                self.store.update_reading_proposal(note.note_id)
            if note.source_kind == "ebook" and (
                (note.review_state == "approved") != bool(previous and previous.review_state == "approved")
            ):
                self.books.note_changed(note.persona_id, note.candidate_id, note.note_id)
        return note

    def list_notes(self, persona_id: str, *, review_state: str = "", limit: int = 40) -> list[ReadingNote]:
        sql = "SELECT n.*,v.visibility,v.origin_umo,v.origin_sender FROM reading_notes n LEFT JOIN reading_visibility v USING(note_id,persona_id) WHERE n.persona_id = ?"
        params: list[Any] = [persona_id]
        if review_state:
            sql += " AND review_state = ?"
            params.append(review_state)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        return [self._note(r) for r in self.store.fetchall(sql, params)]

    def count_notes_since(self, persona_id: str, since_ts: float) -> int:
        row = self.store.fetchone(
            "SELECT COUNT(*) AS cnt FROM reading_notes WHERE persona_id = ? AND created_at >= ?",
            (persona_id, since_ts),
        )
        return int(row["cnt"]) if row else 0

    def record_read(self, persona_id: str, read_id: str, completed_at: float) -> None:
        # Edits and review transitions reuse the original receipt.
        self.store.execute(
            "INSERT OR IGNORE INTO horizon_read_receipts(read_id,persona_id,completed_at) VALUES (?,?,?)",
            (read_id, persona_id, completed_at),
        )

    def count_reads_since(self, persona_id: str, since_ts: float) -> int:
        row = self.store.fetchone(
            "SELECT COUNT(*) AS cnt FROM horizon_read_receipts WHERE persona_id=? AND completed_at>=?",
            (persona_id, since_ts),
        )
        return int(row["cnt"]) if row else 0

    def upsert_interest(self, interest: StagedInterest, *, note_id: str = "") -> StagedInterest:
        return self.interests.upsert(interest, note_id)

    def list_interests(self, persona_id: str) -> list[StagedInterest]:
        rows = self.store.fetchall(
            """SELECT i.* FROM staged_interests i WHERE i.persona_id=? AND NOT EXISTS (
                   SELECT 1 FROM horizon_interest_sources s WHERE s.interest_id=i.interest_id
                     AND s.note_id IS NOT NULL AND NOT EXISTS (
                         SELECT 1 FROM reading_notes n LEFT JOIN reading_visibility v USING(note_id,persona_id)
                          WHERE coalesce(v.visibility,'public')='public' AND n.persona_id=i.persona_id
                           AND n.note_id=s.note_id AND n.review_state='approved'
                     )
               ) ORDER BY i.last_reinforced_at DESC LIMIT 30""",
            (persona_id,),
        )
        return [StagedInterest(**r) for r in rows]

    def save_discussion(self, disc: DiscussionTopic) -> DiscussionTopic:
        with self.store.reading_transaction():
            old = self.store.fetchone("SELECT * FROM discussion_topics WHERE topic_id=?", (disc.topic_id,))
            if old:
                reading_sources.cancel_topic(self.store, old)
            self.store.execute("INSERT OR REPLACE INTO discussion_rooms VALUES (?,?)", (disc.topic_id, disc.target_umo))
            disc.revision = new_uid("rev_")
            self.store.execute(
                "INSERT OR REPLACE INTO discussion_topics(topic_id,persona_id,group_id,note_id,topic,question,"
                "status,created_at,revision) VALUES (?,?,?,?,?,?,?,?,?)",
                (disc.topic_id, disc.persona_id, disc.group_id, disc.note_id,
                 disc.topic, disc.question, disc.status, disc.created_at, disc.revision),
            )
        return disc

    def list_discussions(self, persona_id: str, *, group_id: str = "", status: str = "open") -> list[DiscussionTopic]:
        sql = """SELECT d.*,coalesce(r.umo,'') AS target_umo FROM discussion_topics d LEFT JOIN discussion_rooms r USING(topic_id) WHERE d.persona_id = ? AND
                 (d.note_id='' OR EXISTS (SELECT 1 FROM reading_notes n WHERE n.note_id=d.note_id
                  AND n.persona_id=d.persona_id AND n.review_state='approved'))"""
        params: list[Any] = [persona_id]
        if group_id:
            sql += " AND (group_id = ? OR group_id = '')"
            params.append(group_id)
        if status and str(status).strip().lower() != "all":
            sql += " AND status = ?"
            params.append(str(status).strip())
        sql += " ORDER BY created_at DESC LIMIT 30"
        return [DiscussionTopic(**r) for r in self.store.fetchall(sql, params)]
