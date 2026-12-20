"""Synthetic, temporary-database regressions for participation labels."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace

import pytest

from chat_dynamics.services.decision_replay import export_decision_snapshots, query_decision_snapshots
from chat_dynamics.store import CoreSessionStore
from chat_dynamics.store.participation_archive import erase, install

ROOM = "qq:GroupMessage:room-key"
OTHER = "group:second-room"


@pytest.fixture
def db():
    with NamedTemporaryFile(dir=Path.cwd(), suffix=".db", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        with closing(CoreSessionStore(path, max_snapshot_rows=50, snapshot_ttl_seconds=3600)) as store:
            store.init()
            yield store
    finally:
        path.unlink(missing_ok=True)


def record(db, umo=ROOM, action="reply", ts=100):
    return db.record_decision_snapshot(
        umo=umo, action=action, created_at=ts, msg_id="secret-msg", user_id="secret-user",
        sender_name="secret-name", trigger_text="secret-text", explicit_mention=True,
        reply_to_id="secret-quote", reply_to_sender_id="secret-speaker", reply_to_text="secret-response",
        vibe_mode="secret-mode", decision_json={"backend": "secret-model", "reason": "secret-reason"},
        history_window=[{"text": "secret-history"}], plugin_decision_blocks={"x": "secret-block"},
    )


def export(db, umo=ROOM, **kwargs):
    return export_decision_snapshots(SimpleNamespace(store=db), umo=umo, **kwargs)["participation_archive"]


def test_legacy_backfill_is_atomic_and_idempotent(db):
    # Simulate a pre-archive DB even when the host has automatic installation.
    with db.transaction() as conn:
        conn.execute("DROP TRIGGER participation_insert_v1")
        conn.execute("DROP TRIGGER participation_update_v1")
        conn.execute("DROP TABLE participation_archive")
    did = record(db, action="secret-action")
    db.label_decision_snapshot(did, label="good_reply", label_note="secret-note")
    db.label_decision_snapshot(record(db, "qq:FriendMessage:secret"), label="wrong_target")
    db.execute("UPDATE decision_snapshots SET label='secret-label' WHERE decision_id=?", (record(db),))
    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            install(conn)
            assert conn.in_transaction
            raise RuntimeError
    assert not db.fetchone("SELECT 1 FROM sqlite_master WHERE name='participation_archive'")
    with db.transaction() as conn:
        install(conn)
        install(conn)
    rows = db.fetchall("SELECT * FROM participation_archive")
    assert rows == [{
        "decision_id": did, "umo": ROOM, "action": "unknown", "label": "good_reply",
        "explicit_mention": 1, "explicit_reply_to_bot": 0, "has_quote": 1,
    }]
    assert "secret" not in json.dumps(rows)
    assert export(db)["total"] == 1


def test_second_connection_and_ttl_preserve_only_current_label(db):
    did = record(db)
    with closing(sqlite3.connect(db.db_path)) as conn, conn:
        conn.execute("UPDATE decision_snapshots SET label='wrong_target' WHERE decision_id=?", (did,))
        conn.execute("INSERT INTO decision_snapshots(umo,label,created_at) VALUES (?, 'good_silence',100)", (OTHER,))
    assert export(db)["label_counts"]["wrong_target"] == 1
    assert export(db, OTHER)["total"] == 1
    db.label_decision_snapshot(did, label="good_reply", label_note="secret-note")
    db.update_decision_snapshot_action(did, action="clarify", decision_json={"backend": "secret-new"})
    record(db, OTHER, ts=3701)
    assert db.get_decision_snapshot(did) is None
    assert db.label_decision_snapshot(did, label="wrong_target") is None
    db.close()
    db.init()
    with db.transaction() as conn:
        install(conn)
    page = query_decision_snapshots(SimpleNamespace(store=db), umo=ROOM)
    assert page["items"] == [] and page["label_counts"]["good_reply"] == 0
    stats = page["participation_archive"]
    assert stats["total"] == stats["label_counts"]["good_reply"] == 1
    assert "items" not in stats
    assert export(db)["items"] == [{
        "label": "good_reply", "action": "clarify", "explicit_mention": True,
        "explicit_reply_to_bot": False, "has_quote": True,
    }]
    assert export(db, action="reply")["total"] == 0
    assert db.fetchall("SELECT * FROM graph_reviews") == []


def test_undo_rotation_and_explicit_erasure(db):
    keep, undo, other = record(db), record(db), record(db, OTHER)
    for did in (keep, undo, other):
        db.label_decision_snapshot(did, label="good_silence")
    db.label_decision_snapshot(undo, label="")
    db.update_decision_snapshot_action(undo, action="wait")
    for _ in range(50):
        record(db)
    assert db.get_decision_snapshot(keep) is None
    assert len(db.list_decision_snapshots(limit=200)) == 50
    assert export(db)["total"] == 1
    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            erase(conn, ROOM)
            raise RuntimeError
    assert export(db)["total"] == 1
    db.delete_session(ROOM)
    db.close()
    db.init()
    record(db)
    assert export(db)["total"] == 0
    assert export(db, OTHER)["total"] == 1


@pytest.mark.parametrize("umo", [
    "", "private:group:mock", "qq:FriendMessage:group:mock", "qq:group:PrivateMessage:x",
    "qq:group:", "group::x", "unknown", "qq:group:x y", "qq:group:x\x00y", "group:x\ny",
])
def test_ineligible_scope_is_never_archived(db, umo):
    db.label_decision_snapshot(record(db, umo), label="should_have_replied")
    assert db.fetchall("SELECT * FROM participation_archive") == []


def test_old_page_and_anonymous_filters_are_independent(db):
    for scope in (ROOM, OTHER, "qq:group:sub:channel"):
        db.label_decision_snapshot(record(db, scope), label="wrong_target")
    db.label_decision_snapshot(record(db, action="ignore"), label="should_have_replied")
    host = SimpleNamespace(store=db)
    assert query_decision_snapshots(host)["participation_archive"]["total"] == 0
    assert export(db, "")["items"] == []
    assert export(db, "qq:group:sub:channel")["total"] == 1
    assert export(db, label="unlabeled")["items"] == []
    result = export_decision_snapshots(host, umo=ROOM, labeled_only=True, limit=1)
    assert result["total"] == len(result["items"]) == 1
    archive = result["participation_archive"]
    assert archive["total"] == 2 and len(archive["items"]) == 1
    assert "secret" not in json.dumps(archive) and ROOM not in json.dumps(archive)
    assert export(db, label="wrong_target")["total"] == 1
    assert export(db, action="ignore", label="wrong_target")["total"] == 0


def test_archive_only_route_no_identity_or_raw_prompt(db):
    from chat_dynamics.api import CoreWebHost
    did = record(db)
    db.label_decision_snapshot(did, label="good_reply", label_note="private-note")
    host = SimpleNamespace(store=db)
    out = CoreWebHost.get_decision_snapshots_export(host, query={"umo":ROOM,"anonymous_only":"true"})
    assert out["total"] == 1 and out["items"][0]["label"] == "good_reply"
    assert "secret" not in json.dumps(out) and ROOM not in json.dumps(out) and "private-note" not in json.dumps(out)
    for scope in ("", "qq:FriendMessage:1"):
        with pytest.raises(ValueError):
            CoreWebHost.get_decision_snapshots_export(host, query={"umo":scope,"anonymous_only":"true"})
