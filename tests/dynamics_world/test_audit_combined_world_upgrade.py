"""Both v10 branches must upgrade together, including partly migrated stores."""

import sqlite3
from contextlib import closing

import pytest
from test_audit_outreach_reading import PID, ROOM, _legacy

from dynamics_world.models import ReadingNote
from dynamics_world.store.world_store import WorldSQLiteStore


@pytest.mark.parametrize("source", ["outreach-only", "reading-only", "legacy"])
def test_r05_w12_w15_schema_preserves_old_and_new_receipts(tmp_path, source):
    path = tmp_path / "combined.db"
    _legacy(path, 10)
    store = WorldSQLiteStore(path)
    try:
        store.save_note(ReadingNote(note_id="used", persona_id=PID, title="旧记录"))
        assert store.get_note(PID, "used") is not None
    finally:
        store.close()
    with closing(sqlite3.connect(path)) as db, db:
        if source != "reading-only":
            db.execute("DROP TRIGGER IF EXISTS horizon_note_receipt")
            db.execute("DROP TABLE horizon_read_receipts")
            db.execute("DROP TABLE horizon_book_continuity")
            db.execute("ALTER TABLE horizon_sources DROP COLUMN revision")
        else:
            db.execute("DELETE FROM horizon_read_receipts")
        if source != "outreach-only":
            db.execute("ALTER TABLE outreach_intents DROP COLUMN claimed_umo")
            db.execute(
                "UPDATE outreach_intents SET source='manual',source_ref='',audience_scope='',"
                "target_umos_json='[]',updated_at=0,status='pending' WHERE intent_id='withdrawn'"
            )
        else:
            db.execute("UPDATE outreach_intents SET claimed_umo=? WHERE intent_id='withdrawn'", (ROOM,))
        db.execute("UPDATE _sdk_schema_meta SET value=? WHERE key='schema_version'", ("10" if source == "legacy" else "11",))

    for run in range(2):
        store = WorldSQLiteStore(path)
        try:
            row = store.fetchone("SELECT * FROM outreach_intents WHERE intent_id='withdrawn'")
            assert row["source"] == "reading" and row["source_ref"] == "n1"
            assert row["claimed_umo"] == (ROOM if source == "outreach-only" else "")
            assert store.fetchone("SELECT COUNT(*) n FROM horizon_read_receipts WHERE read_id='used'")["n"] == 1
            assert "revision" in {r["name"] for r in store.fetchall("PRAGMA table_info(horizon_sources)")}
            assert not store.fetchall("PRAGMA foreign_key_check")
            assert store.fetchone("PRAGMA quick_check")["quick_check"] == "ok"
            if not run:
                store.record_read(PID, "discarded", 123.0)
            assert store.fetchone("SELECT COUNT(*) n FROM horizon_read_receipts WHERE read_id='discarded'")["n"] == 1
        finally:
            store.close()
