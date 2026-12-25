"""Durable bindings between a read, a discussion and its queued outreach."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk.growth import group_id

from ..models import HorizonCandidate, ReadingNote, new_uid


def ensure_bindings(store: Any) -> None:
    """Existing v12 stores and named-column offline imports start with unversioned evidence."""
    with store.reading_transaction():
        for table, fields in (
            ("horizon_candidates", {"revision": "TEXT NOT NULL DEFAULT ''"}),
            ("discussion_topics", {"revision": "TEXT NOT NULL DEFAULT ''"}),
            ("reading_notes", {"candidate_revision": "TEXT NOT NULL DEFAULT ''",
                               "chapter_number": "INTEGER NOT NULL DEFAULT 0",
                               "chapter_total": "INTEGER NOT NULL DEFAULT 0"}),
        ):
            columns = {r["name"] for r in store.fetchall(f"PRAGMA table_info({table})")}
            for name, definition in fields.items():
                if name not in columns:
                    store.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        store.execute("CREATE INDEX IF NOT EXISTS idx_reading_candidate ON reading_notes(persona_id,candidate_id)")
        store.execute("CREATE INDEX IF NOT EXISTS idx_discussion_note ON discussion_topics(persona_id,note_id)")


def current_candidate(store: Any, candidate: HorizonCandidate) -> bool:
    return bool(store.fetchone(
        "SELECT 1 FROM horizon_candidates WHERE persona_id=? AND candidate_id=? AND status='new' AND revision=?",
        (candidate.persona_id, candidate.candidate_id, candidate.revision),
    ))


def complete_candidate(store: Any, candidate: HorizonCandidate, status: str) -> str:
    """Compare and swap inside reading_transaction, including skip/restore and delete/reinsert."""
    revision = new_uid("rev_")
    changed = store.execute(
        "UPDATE horizon_candidates SET status=?,revision=? "
        "WHERE persona_id=? AND candidate_id=? AND status='new' AND revision=?",
        (status, revision, candidate.persona_id, candidate.candidate_id, candidate.revision),
    )
    return revision if changed.rowcount else ""


def source_available(store: Any, note: ReadingNote) -> bool:
    if not note.candidate_id:
        return not note.candidate_revision
    if note.source_kind == "ebook" and not note.candidate_revision:
        book = store.fetchone("SELECT status,chapter_index FROM horizon_books WHERE persona_id=? AND book_id=?",
                              (note.persona_id, note.candidate_id))
        if book:
            return book["status"] != "dropped" and note.chapter_number <= book["chapter_index"]
        if note.chapter_number:
            return False
    row = store.fetchone("SELECT status,revision FROM horizon_candidates WHERE persona_id=? AND candidate_id=?",
                         (note.persona_id, note.candidate_id))
    return bool(row and row["status"] == "read" and row["revision"] == note.candidate_revision)


def valid_reading(store: Any, item: dict, note: ReadingNote | None, gid: str = "") -> bool:
    if not note or note.review_state != "approved" or note.persona_id != item["persona_id"]:
        return False
    if not source_available(store, note):
        return False
    payload = item.get("payload") or {}
    topic_id = payload.get("topic_id")
    if topic_id:
        if (payload.get("candidate_revision") != note.candidate_revision
                or payload.get("candidate_id") != note.candidate_id or not isinstance(topic_id, str)):
            return False
    elif not (str(item.get("dedupe_key") or "").startswith("reading:")
              or (item.get("kind") == "discussion" and note.candidate_id)):
        # Independent pre-binding note offers did not require a discussion.
        return True
    # Legacy discussion producers keyed by note and ordinal. Only an exact,
    # unedited, unambiguous original in the same group can supply that link.
    rows = store.fetchall(
        "SELECT topic_id,group_id,status,revision FROM discussion_topics WHERE persona_id=? AND note_id=? "
        "AND trim(topic)=? AND trim(question)=? AND (?='' OR topic_id=?) LIMIT 2",
        (note.persona_id, note.note_id, item["topic"], item["draft_text"], topic_id or "", topic_id or ""),
    )
    if len(rows) != 1 or rows[0]["status"] != "open":
        return False
    row = rows[0]
    if row["revision"] != payload.get("topic_revision", ""):
        return False
    group = row["group_id"]
    targets = item.get("target_umos") or [item.get("target_umo")]
    return not group or ((not gid or gid == group) and all(
        isinstance(t, str) and (t == group or group_id(t) == group) for t in targets
    ))


_CANCEL = """UPDATE outreach_intents SET status='cancelled',drop_reason='reading_source_changed',
             claimed_by='',claimed_umo='',claimed_at=0,updated_at=?
             WHERE source='reading' AND status IN ('pending','deferred','claimed') """


def cancel_note(store: Any, pid: str, note_id: str) -> None:
    store.execute(_CANCEL + "AND persona_id=? AND coalesce(nullif(source_ref,''),source_event_id)=?",
                  (time.time(), pid, note_id))


def cancel_topic(store: Any, row: dict) -> None:
    if not row["note_id"]:
        return
    store.execute(
        _CANCEL + """AND persona_id=? AND coalesce(nullif(source_ref,''),source_event_id)=?
          AND CASE WHEN json_valid(payload_json) AND json_type(payload_json,'$.topic_id')='text'
                   THEN json_extract(payload_json,'$.topic_id')=?
                   ELSE topic=? AND draft_text=? END""",
        (time.time(), row["persona_id"], row["note_id"], row["topic_id"], row["topic"].strip(), row["question"].strip()),
    )


def cancel_intent(store: Any, pid: str, intent_id: str) -> None:
    store.execute(_CANCEL + "AND persona_id=? AND intent_id=?", (time.time(), pid, intent_id))
