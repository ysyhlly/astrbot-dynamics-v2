"""Book progress and reviewable per-chapter evidence. Never trust a legacy summary by itself."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk import SQLiteStore


class BookContinuity:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def verified(self, persona_id: str, book_id: str) -> dict[str, str]:
        """Resolve each field from the latest approved chapter that supplied it."""
        with self.store.transaction() as conn:
            rows = conn.execute(
                """SELECT c.continuity_json FROM horizon_book_continuity c
                   JOIN horizon_books b ON b.book_id=c.book_id
                   LEFT JOIN reading_notes n ON n.note_id=c.note_id AND n.persona_id=b.persona_id
                        AND n.candidate_id=c.book_id AND n.source_kind='ebook'
                   WHERE b.persona_id=? AND c.book_id=? AND c.chapter_index<b.chapter_index
                     AND (c.note_id='' OR n.review_state='approved')
                   ORDER BY c.chapter_index DESC""",
                (persona_id, book_id),
            )
            result = {}
            for row in rows:
                fields = self.store.loads_json(row["continuity_json"], {})
                for key in ("summary", "characters", "open_questions"):
                    if fields.get(key):
                        result.setdefault(key, str(fields[key]))
                if len(result) == 3:
                    break
            return result

    def _refresh(self, persona_id: str, book_id: str) -> None:
        fields = self.verified(persona_id, book_id)
        self.store.execute(
            """UPDATE horizon_books SET continuity_json=?,updated_at=MAX(?,updated_at+0.000001)
               WHERE persona_id=? AND book_id=?""",
            (self.store.dumps_json(fields), time.time(), persona_id, book_id),
        )

    def note_changed(self, persona_id: str, book_id: str, note_id: str, *, deleted: bool = False) -> None:
        if not self.store.fetchone(
            "SELECT 1 FROM horizon_book_continuity WHERE book_id=? AND note_id=?", (book_id, note_id)
        ):
            return
        if deleted:
            self.store.execute("DELETE FROM horizon_book_continuity WHERE book_id=? AND note_id=?", (book_id, note_id))
        self._refresh(persona_id, book_id)

    def set_baseline(self, book_id: str, fields: dict[str, Any]) -> None:
        # An explicit editor summary replaces all earlier proposals, including
        # pending approvals. It is the only input without a source note.
        self.store.execute("DELETE FROM horizon_book_continuity WHERE book_id=?", (book_id,))
        if fields:
            self.store.execute(
                "INSERT INTO horizon_book_continuity(book_id,note_id,chapter_index,continuity_json) VALUES (?,'',-1,?)",
                (book_id, self.store.dumps_json(fields)),
            )

    def manual_progress(self, book_id: str, chapter_index: int, status: str, continuity: dict[str, Any]) -> None:
        with self.store.transaction() as conn:
            before = conn.execute(
                "SELECT persona_id,chapter_index,continuity_json FROM horizon_books WHERE book_id=?", (book_id,)
            ).fetchone()
            if not before:
                return
            conn.execute(
                """UPDATE horizon_books SET chapter_index=?,status=?,continuity_json=?,
                       updated_at=MAX(?,updated_at+0.000001) WHERE book_id=?""",
                (chapter_index, status, self.store.dumps_json(continuity), time.time(), book_id),
            )
            if continuity != self.store.loads_json(before["continuity_json"], {}):
                self.set_baseline(book_id, continuity)
            elif chapter_index < before["chapter_index"]:
                conn.execute(
                    "DELETE FROM horizon_book_continuity WHERE book_id=? AND chapter_index>=?",
                    (book_id, chapter_index),
                )
                self._refresh(before["persona_id"], book_id)

    def advance(self, book: dict[str, Any], *, note_id: str, continuity: dict[str, Any] | None) -> bool:
        """Commit only against the exact book snapshot used to request the chapter."""
        chapter = int(book["chapter_index"])
        total = int(book["total_chapters"])
        status = "finished" if chapter + 1 >= total else "reading"
        with self.store.transaction() as conn:
            updated = conn.execute(
                """UPDATE horizon_books SET chapter_index=chapter_index+1,status=?,updated_at=MAX(?,updated_at+0.000001)
                   WHERE book_id=? AND persona_id=? AND chapter_index=? AND status=? AND updated_at=?
                       AND total_chapters=? AND chapter_index<total_chapters""",
                (status, time.time(), book["book_id"], book["persona_id"], chapter,
                 book["status"], book["updated_at"], total),
            )
            if not updated.rowcount:
                return False
            if note_id and continuity:
                conn.execute(
                    """INSERT INTO horizon_book_continuity(book_id,note_id,chapter_index,continuity_json)
                       VALUES (?,?,?,?)""",
                    (book["book_id"], note_id, chapter, self.store.dumps_json(continuity)),
                )
            return True
