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
)


class HorizonsRepository:
    """Persists per-persona Horizons tables on top of `WorldSQLiteStore`."""

    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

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
            published_at=float(r["published_at"]), meta=self.store.loads_json(r["meta_json"], {}),
        )

    def save_horizon_source(self, src: HorizonSource) -> HorizonSource:
        self.store.execute(
            "INSERT OR REPLACE INTO horizon_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                src.source_id, src.persona_id, src.provider_id, src.source_kind, src.name,
                self.store.dumps_json(src.config), self.store.dumps_json(src.cursor), int(src.enabled),
                src.cooldown_until, src.last_polled_at, src.last_error, src.created_at,
            ),
        )
        return src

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

    def upsert_candidate(self, cand: HorizonCandidate) -> HorizonCandidate:
        self.store.execute(
            """INSERT INTO horizon_candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(persona_id, source_id, external_id) DO UPDATE SET
               title=excluded.title, summary=excluded.summary,
               full_text=CASE WHEN excluded.full_text != '' THEN excluded.full_text ELSE horizon_candidates.full_text END,
               content_ready=MAX(horizon_candidates.content_ready, excluded.content_ready)""",
            (
                cand.candidate_id, cand.persona_id, cand.source_id, cand.provider_id, cand.source_kind,
                cand.external_id, cand.title, cand.creator, cand.summary, cand.url, cand.full_text,
                int(cand.content_ready), cand.status, cand.published_at, self.store.dumps_json(cand.meta),
            ),
        )
        return cand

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
        return self.store.execute("DELETE FROM horizon_candidates WHERE candidate_id = ?", (candidate_id,)).rowcount > 0

    def set_candidate_status(self, candidate_id: str, status: str) -> None:
        self.store.execute("UPDATE horizon_candidates SET status = ? WHERE candidate_id = ?", (status, candidate_id))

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
        return self.store.execute("DELETE FROM horizon_books WHERE book_id = ?", (book_id,)).rowcount > 0

    def delete_note(self, note_id: str) -> bool:
        return self.store.execute("DELETE FROM reading_notes WHERE note_id = ?", (note_id,)).rowcount > 0

    def boost_interest(self, interest_id: str, *, delta: float = 0.8) -> dict[str, Any] | None:
        row = self.store.fetchone("SELECT * FROM staged_interests WHERE interest_id = ?", (interest_id,))
        if not row:
            return None
        now = time.time()
        new_heat = max(0.1, min(5.0, float(row["heat_score"]) + float(delta)))
        self.store.execute(
            "UPDATE staged_interests SET heat_score = ?, last_reinforced_at = ? WHERE interest_id = ?",
            (new_heat, now, interest_id),
        )
        return {**row, "heat_score": new_heat, "last_reinforced_at": now}

    def delete_interest(self, interest_id: str) -> bool:
        return self.store.execute("DELETE FROM staged_interests WHERE interest_id = ?", (interest_id,)).rowcount > 0

    def delete_discussion(self, topic_id: str) -> bool:
        return self.store.execute("DELETE FROM discussion_topics WHERE topic_id = ?", (topic_id,)).rowcount > 0

    def update_discussion(
        self, topic_id: str, *, topic: str | None = None, question: str | None = None, status: str | None = None
    ) -> dict[str, Any] | None:
        row = self.store.fetchone("SELECT * FROM discussion_topics WHERE topic_id = ?", (topic_id,))
        if not row:
            return None
        new_topic = row["topic"] if (topic is None or not str(topic).strip()) else str(topic).strip()[:40]
        new_q = row["question"] if (question is None or not str(question).strip()) else str(question).strip()[:120]
        new_st = row["status"] if (status is None or not str(status).strip()) else str(status).strip()
        if new_st not in {"open", "used", "dismissed"}:
            raise ValueError(f"Unsupported discussion status: {new_st}")
        self.store.execute(
            "UPDATE discussion_topics SET topic = ?, question = ?, status = ? WHERE topic_id = ?",
            (new_topic, new_q, new_st, topic_id),
        )
        return {**row, "topic": new_topic, "question": new_q, "status": new_st}

    def save_book(self, persona_id: str, book: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        self.store.execute(
            "INSERT OR REPLACE INTO horizon_books VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                book["book_id"], persona_id, book["title"], book.get("author", ""), book.get("source_kind", "ebook"),
                book.get("status", "reading"), int(book.get("chapter_index", 0)), int(book.get("total_chapters", 0)),
                self.store.dumps_json(book.get("continuity", {})), self.store.dumps_json(book.get("chapters", [])), now,
            ),
        )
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
        self.store.execute(
            "UPDATE horizon_books SET chapter_index = ?, status = ?, continuity_json = ?, updated_at = ? WHERE book_id = ?",
            (int(chapter_index), status, self.store.dumps_json(continuity), time.time(), book_id),
        )

    def get_note(self, persona_id: str, note_id: str) -> ReadingNote | None:
        row = self.store.fetchone(
            "SELECT * FROM reading_notes WHERE persona_id = ? AND note_id = ?",
            (persona_id, note_id),
        )
        return ReadingNote(**row) if row else None

    def save_note(self, note: ReadingNote) -> ReadingNote:
        self.store.execute(
            "INSERT OR REPLACE INTO reading_notes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                note.note_id, note.persona_id, note.candidate_id, note.source_kind, note.title, note.creator,
                note.digest, note.reflection, note.watch_mode, note.review_state, note.review_reason,
                note.fact_kind, note.created_at,
            ),
        )
        return note

    def list_notes(self, persona_id: str, *, review_state: str = "", limit: int = 40) -> list[ReadingNote]:
        sql = "SELECT * FROM reading_notes WHERE persona_id = ?"
        params: list[Any] = [persona_id]
        if review_state:
            sql += " AND review_state = ?"
            params.append(review_state)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        return [ReadingNote(**r) for r in self.store.fetchall(sql, params)]

    def count_notes_since(self, persona_id: str, since_ts: float) -> int:
        row = self.store.fetchone(
            "SELECT COUNT(*) AS cnt FROM reading_notes WHERE persona_id = ? AND created_at >= ?",
            (persona_id, since_ts),
        )
        return int(row["cnt"]) if row else 0

    def upsert_interest(self, interest: StagedInterest) -> StagedInterest:
        self.store.execute(
            """INSERT INTO staged_interests VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(persona_id, topic) DO UPDATE SET
               summary=excluded.summary, heat_score=MIN(5.0, staged_interests.heat_score + 0.6),
               last_reinforced_at=excluded.last_reinforced_at""",
            (
                interest.interest_id, interest.persona_id, interest.topic,
                interest.summary, interest.heat_score, interest.last_reinforced_at,
            ),
        )
        return interest

    def list_interests(self, persona_id: str) -> list[StagedInterest]:
        rows = self.store.fetchall(
            "SELECT * FROM staged_interests WHERE persona_id = ? ORDER BY last_reinforced_at DESC LIMIT 30",
            (persona_id,),
        )
        return [StagedInterest(**r) for r in rows]

    def save_discussion(self, disc: DiscussionTopic) -> DiscussionTopic:
        self.store.execute(
            "INSERT OR REPLACE INTO discussion_topics VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                disc.topic_id, disc.persona_id, disc.group_id, disc.note_id,
                disc.topic, disc.question, disc.status, disc.created_at,
            ),
        )
        return disc

    def list_discussions(self, persona_id: str, *, group_id: str = "", status: str = "open") -> list[DiscussionTopic]:
        sql = "SELECT * FROM discussion_topics WHERE persona_id = ?"
        params: list[Any] = [persona_id]
        if group_id:
            sql += " AND (group_id = ? OR group_id = '')"
            params.append(group_id)
        if status and str(status).strip().lower() != "all":
            sql += " AND status = ?"
            params.append(str(status).strip())
        sql += " ORDER BY created_at DESC LIMIT 30"
        return [DiscussionTopic(**r) for r in self.store.fetchall(sql, params)]
