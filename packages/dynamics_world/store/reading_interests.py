"""Keep manual and reading contributions separate when a staged interest has several sources."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from typing import Any

from chat_dynamics.sdk import SQLiteStore

from ..models import StagedInterest


def _heat(value: float) -> float:
    return max(0.1, min(5.0, value))


def backfill_interest_sources(conn: sqlite3.Connection) -> None:
    """Recover v10 evidence only when the original reading and the last upsert coincide."""
    rows = conn.execute(
        """SELECT i.*,t.progress_json FROM staged_interests i JOIN life_threads t
           ON t.persona_id=i.persona_id AND t.title=i.topic AND t.origin='horizons'
           WHERE NOT EXISTS (SELECT 1 FROM horizon_interest_sources s WHERE s.interest_id=i.interest_id)"""
    ).fetchall()
    for row in rows:
        progress = SQLiteStore.loads_json(row["progress_json"], {})
        entries = progress.get("entries") if isinstance(progress, dict) else None
        if not isinstance(entries, list):
            continue
        reads = [
            e for e in entries if isinstance(e, dict) and str(e.get("stage")).startswith("reading:")
            and isinstance(e.get("evidence_ref"), str) and e["evidence_ref"] and isinstance(e.get("at"), (float, int))
        ]
        if not reads or reads[-1]["at"] != row["last_reinforced_at"]:
            continue
        # A manual interest may have the very same name. Do not assume a
        # reading-only history if the retained entries don't explain its heat.
        if abs(_heat(1.2 + 0.6 * (len(reads) - 1)) - row["heat_score"]) > 1e-6:
            continue
        needs_rebuild = False
        for entry in reads:
            note = conn.execute(
                "SELECT reflection,digest,review_state FROM reading_notes WHERE persona_id=? AND note_id=?",
                (row["persona_id"], entry["evidence_ref"]),
            ).fetchone()
            if not note or note["review_state"] != "approved":
                needs_rebuild = True
                continue
            # The old aggregate only retained the newest summary.
            summary = (note["reflection"] or note["digest"])[:140]
            conn.execute(
                """INSERT OR IGNORE INTO horizon_interest_sources(interest_id,note_id,summary,heat,reinforced_at)
                   VALUES (?,?,?,1.2,?)""",
                (row["interest_id"], entry["evidence_ref"], row["summary"] if entry is reads[-1] else summary, entry["at"]),
            )
        if needs_rebuild:
            _rebuild(conn, row["interest_id"], row["persona_id"])


def _rebuild(conn: sqlite3.Connection, interest_id: str, persona_id: str) -> None:
    """Only independent, currently approved inputs can anchor a topic or its boosts."""
    conn.execute(
        """DELETE FROM horizon_interest_sources WHERE interest_id=? AND note_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM reading_notes n WHERE n.note_id=horizon_interest_sources.note_id
                           AND n.persona_id=? AND n.review_state='approved')""",
        (interest_id, persona_id),
    )
    entries = conn.execute(
        "SELECT * FROM horizon_interest_sources WHERE interest_id=? ORDER BY seq", (interest_id,)
    )
    summary = None
    heat = reinforced = 0.0
    has_note = False
    for entry in entries:
        if entry["summary"] is None:
            if summary is None:
                continue
            heat = _heat(heat + entry["heat"])
        else:
            has_note = has_note or bool(entry["note_id"])
            heat = entry["heat"] if summary is None else _heat(heat + 0.6)
            summary = entry["summary"]
        reinforced = entry["reinforced_at"]
    if summary is None:
        conn.execute("DELETE FROM staged_interests WHERE interest_id=?", (interest_id,))
        return
    conn.execute(
        "UPDATE staged_interests SET summary=?,heat_score=?,last_reinforced_at=? WHERE interest_id=?",
        (summary, heat, reinforced, interest_id),
    )
    if not has_note:
        conn.execute("DELETE FROM horizon_interest_sources WHERE interest_id=?", (interest_id,))


class ReadingInterests:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def _tracked(self, interest_id: str) -> bool:
        return bool(self.store.fetchone(
            "SELECT 1 FROM horizon_interest_sources WHERE interest_id=? LIMIT 1", (interest_id,)
        ))

    def _append(self, item: StagedInterest, note_id: str | None) -> None:
        self.store.execute(
            """INSERT INTO horizon_interest_sources(interest_id,note_id,summary,heat,reinforced_at)
               VALUES (?,?,?,?,?)""",
            (item.interest_id, note_id, item.summary, item.heat_score, item.last_reinforced_at),
        )

    def upsert(self, interest: StagedInterest, note_id: str) -> StagedInterest:
        with self.store.transaction() as conn:
            if note_id and not self.store.fetchone(
                "SELECT 1 FROM reading_notes WHERE persona_id=? AND note_id=? AND review_state='approved'",
                (interest.persona_id, note_id),
            ):
                raise ValueError("Reading interest requires an approved note")
            old = self.store.fetchone(
                "SELECT * FROM staged_interests WHERE persona_id=? AND topic=?", (interest.persona_id, interest.topic)
            )
            if not old:
                conn.execute(
                    "INSERT INTO staged_interests VALUES (?,?,?,?,?,?)",
                    (interest.interest_id, interest.persona_id, interest.topic, interest.summary,
                     interest.heat_score, interest.last_reinforced_at),
                )
                if note_id:
                    self._append(interest, note_id)
                return interest

            current = StagedInterest(**old)
            if note_id and self.store.fetchone(
                "SELECT 1 FROM horizon_interest_sources WHERE interest_id=? AND note_id=?",
                (current.interest_id, note_id),
            ):
                return current
            tracked = self._tracked(current.interest_id)
            if note_id and not tracked:
                # Snapshot an existing manual interest before the first reader reinforces it.
                self._append(current, None)
            interest = replace(interest, interest_id=current.interest_id)
            if note_id or tracked:
                self._append(interest, note_id or None)
            interest.heat_score = _heat(current.heat_score + 0.6)
            conn.execute(
                "UPDATE staged_interests SET summary=?,heat_score=?,last_reinforced_at=? WHERE interest_id=?",
                (interest.summary, interest.heat_score, interest.last_reinforced_at, interest.interest_id),
            )
            return interest

    def boost(self, interest_id: str, delta: float) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = self.store.fetchone("SELECT * FROM staged_interests WHERE interest_id=?", (interest_id,))
            if not row:
                return None
            now = time.time()
            new_heat = _heat(float(row["heat_score"]) + delta)
            conn.execute(
                "UPDATE staged_interests SET heat_score=?,last_reinforced_at=? WHERE interest_id=?",
                (new_heat, now, interest_id),
            )
            if self._tracked(interest_id):
                conn.execute(
                    "INSERT INTO horizon_interest_sources(interest_id,heat,reinforced_at) VALUES (?,?,?)",
                    (interest_id, delta, now),
                )
            return {**row, "heat_score": new_heat, "last_reinforced_at": now}

    def withdraw(self, persona_id: str, note_id: str) -> None:
        """Called in the note transaction. A boost cannot keep a topic alive alone."""
        affected = self.store.fetchall(
            """SELECT s.interest_id FROM horizon_interest_sources s
               JOIN staged_interests i USING (interest_id) WHERE i.persona_id=? AND s.note_id=?""",
            (persona_id, note_id),
        )
        with self.store.transaction() as conn:
            for row in affected:
                _rebuild(conn, row["interest_id"], persona_id)
