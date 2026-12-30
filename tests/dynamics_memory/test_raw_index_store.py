"""Public raw-index operations, denied sources, stale writes and full-history retrieval."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services.memory_mode import source_allowed
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore, raw_index

ROOM = "qq:GroupMessage:42"
OTHER = "qq:GroupMessage:43"
SPACE = "model/revision/2"
PID = "anan"


@pytest.fixture
def db(tmp_path):
    store = UnifiedMemoryStore(tmp_path / "store.sqlite")
    store.init()
    try:
        yield store
    finally:
        store.close()


def add(db, text, **kwargs):
    fields = dict(umo=ROOM, persona_id=PID, sender_id="a")
    fields.update(kwargs)
    return db.add_evidence(EvidenceTurn(text=text, **fields))


def matches(db, **kwargs):
    return [turn.id for turn, _ in raw_index.search(db, ROOM, PID, [1, 0], SPACE, 10, **kwargs)]


def test_legacy_full_group_id_retains_exact_persona_and_access_scope(db):
    legacy = add(db, "old", group_id=ROOM, persona_id="")
    wrong = add(db, "foreign", group_id=OTHER, persona_id="")
    private = add(db, "private", umo="qq:FriendMessage:42", group_id="qq:FriendMessage:42", persona_id="")
    config = {"raw_memory_groups": "*"}
    assert source_allowed(None, config, legacy)
    assert not source_allowed(None, config, wrong)
    assert not source_allowed(None, config, private)
    assert raw_index.pending(db, ROOM, SPACE, 10) == [legacy]
    assert raw_index.put(db, [legacy], [[1, 0]], SPACE) == 1
    assert not matches(db)
    assert raw_index.search(db, ROOM, "", [1, 0], SPACE, 1)[0][0] == legacy
    config["access_control_disabled_ids"] = "42"
    assert not source_allowed(None, config, legacy)


def test_duplicate_reuse_and_independent_access(db):
    old = add(db, "same", timestamp=1)
    new = add(db, "same", sender_id="b", timestamp=2)
    assert raw_index.pending(db, ROOM, SPACE, 2) == [new]
    assert raw_index.pending(db, ROOM, SPACE, 2, allowed=lambda t: t.sender_id != "b") == [old]
    db.mark_evidence_extracted([new.id])
    assert raw_index.put(db, [new], [[1, 0]], SPACE) == 1
    assert raw_index.put(db, [new], [[0, 1]], SPACE) == 0
    db.close()
    again = add(db, "same", sender_id="c", timestamp=3)
    assert not raw_index.pending(db, ROOM, SPACE, 2)
    assert matches(db) == [again.id, new.id, old.id]
    assert matches(db, sender_id="a") == [old.id]
    assert matches(db, start=1.5, end=3) == [new.id]
    assert matches(db, allowed=lambda t: t.sender_id == "a") == [old.id]
    db.update_evidence(new.id, hidden=True)
    db.delete_evidence(again.id)
    assert matches(db) == [old.id]
    assert raw_index.counts(db, ROOM, SPACE) == dict(total=1, pending=0, indexed=1, failed=0, excluded=1)
    db.delete_evidence(old.id)
    assert not db.fetchone("SELECT * FROM raw_vectors")
    assert not db.fetchone("SELECT * FROM raw_inputs")


def test_semantic_margin_uses_distinct_text_after_visibility_filter(db):
    copies = [add(db, "same", timestamp=i) for i in range(16)]
    second = add(db, "different")
    raw_index.put(db, [copies[0], second], [[1, 0], [4, 1]], SPACE)
    assert matches(db, distinct_text=True, allowed=lambda t: t.id != copies[-1].id) == [copies[-2].id, second.id]
    assert matches(db, distinct_text=True) == [copies[-1].id, second.id]
    assert matches(db) == [t.id for t in copies[:-11:-1]]


def test_invalidated_during_embedding_and_after_forget(db):
    turn = add(db, "changed back")
    db.update_evidence(turn.id, text="new")
    db.update_evidence(turn.id, text=turn.text)
    assert not raw_index.current(db, [turn])
    assert raw_index.put(db, [turn], [[1, 0]], SPACE) == 0
    refreshed = raw_index.pending(db, ROOM, SPACE, 1)
    assert raw_index.current(db, refreshed)
    assert raw_index.put(db, refreshed, [[1, 0]], SPACE, allowed=lambda t: False) == 0
    assert raw_index.put(db, refreshed, [[1, 0]], SPACE) == 1
    mem = db.add_memory(MemoryRecord(umo=ROOM, content="summary", persona_id=PID, evidence_ids=[turn.id]))
    db.update_memory_status(mem.id, "forgotten")
    assert matches(db) == []
    db.delete_memory(mem.id)
    assert matches(db) == []
    assert not raw_index.pending(db, ROOM, "other-space", 1)
    assert raw_index.counts(db, ROOM, SPACE)["excluded"] == 1
    assert db.get_evidence(turn.id).text == turn.text


def test_dynamic_group_attribution_and_visibility(db):
    turns = [add(db, label, metadata=meta) for label, meta in (
        ("quoted", {"quote": {"sender_id": "x"}}), ("mentions", {"mentioned_ids": ["x"]}),
        ("speaker", {"speaker_ids": ["x"]}), ("clean", {}))]
    assert raw_index.put(db, turns, [[1, 0]] * 4, SPACE) == 4
    store = ChronicleStore(db)
    store.hide_target(ROOM, "member", "x")
    assert matches(db) == [turns[-1].id]
    where, args = raw_index.visible_sql(ROOM)
    assert db.fetchall(f"SELECT e.id FROM evidence e WHERE {where}", args) == [{"id": turns[-1].id}]
    store.unhide_target(ROOM, "member", "x")
    assert len(matches(db)) == 4
    for meta in ({"recalled": True}, {"is_private": True}, {"status": "withdrawn"}, {"no_learning": True}):
        add(db, "skip", metadata=meta)
    assert not raw_index.pending(db, ROOM, SPACE, 10)
    # A concurrent edit just after the snapshot must also invalidate its match.
    with sqlite3.connect(db.db_path) as writer:
        def edit(turn):
            if turn.id == turns[-1].id:
                writer.execute("UPDATE evidence SET hidden=1 WHERE id=?", (turn.id,))
                writer.commit()
            return True

        assert turns[-1].id not in matches(db, allowed=edit)


def test_batches_and_retries_are_scoped_and_durable(db):
    first = add(db, "one")
    second = add(db, "two")
    foreign = add(db, "one", umo=OTHER)
    other_persona = add(db, "one", persona_id="p2")
    add(db, "private", umo="qq:FriendMessage:42")
    assert raw_index.pending(db, "", SPACE, 3) == [other_persona]
    assert raw_index.put(db, [other_persona], [[1, 0]], SPACE) == 1
    assert raw_index.pending(db, "", SPACE, 5) == [foreign]
    assert raw_index.pending(db, ROOM, SPACE, 3) == [second, first]
    raw_index.failed(db, [second], SPACE)
    db.close()
    assert raw_index.counts(db, ROOM, SPACE) == dict(total=3, pending=1, indexed=1, failed=1, excluded=0)
    assert raw_index.pending(db, ROOM, SPACE, 3) == [first]
    raw_index.failed(db, [second], SPACE, retry_after=0)
    assert raw_index.pending(db, ROOM, SPACE, 1) == [second]
    assert raw_index.put(db, [second], [[1, 0]], SPACE) == 1
    raw_index.failed(db, [second], SPACE)
    assert raw_index.counts(db, ROOM, SPACE)["failed"] == 0
    assert matches(db) == [second.id]
    assert not raw_index.search(db, ROOM, PID, [1, 0], "another-model", 1)
    assert not raw_index.search(db, ROOM, PID, [1, 0, 0], SPACE, 1)
    assert raw_index.pending(db, ROOM, "another-model", 2) == [other_persona]


def test_dimension_resolution_preserves_completed_work_and_longest_retry(db):
    pending = [add(db, value) for value in ("done", "later", "longest", "new")]
    raw_index.failed(db, pending, "provisional", retry_after=100)
    raw_index.failed(db, pending[1:2], SPACE, retry_after=200)
    raw_index.failed(db, pending[2:3], SPACE, retry_after=10)
    raw_index.put(db, [pending[0]], [[1, 0]], SPACE)
    expected = db.fetchall("SELECT text,max(retry_at) AS due FROM raw_inputs WHERE text!='done' GROUP BY text ORDER BY text")
    with db.transaction() as conn:
        raw_index.resolve_dimension(conn, "provisional", SPACE)
    assert db.fetchall("SELECT text,retry_at AS due FROM raw_inputs WHERE retry_at>0 ORDER BY text") == expected
    assert not db.fetchone("SELECT id FROM raw_inputs WHERE space='provisional'")
    assert matches(db) == [pending[0].id]
    assert raw_index.counts(db, ROOM, SPACE) == dict(total=4, pending=0, indexed=1, failed=3, excluded=0)


def test_dead_letter_cannot_starve_fresh_work_across_slow_ticks_and_restart(db, monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(raw_index, "time", SimpleNamespace(time=lambda: now))
    bad = add(db, "bad")
    other = add(db, "shared the failed request")
    raw_index.failed(db, [bad, other], "unknown")
    new = add(db, "fresh")
    now += 90
    assert raw_index.pending(db, ROOM, "unknown", 10) == [bad]
    raw_index.failed(db, [bad], "unknown")
    with db.transaction() as conn:
        raw_index.resolve_dimension(conn, "unknown", SPACE)
    db.close()
    now += 130
    assert raw_index.pending(db, ROOM, SPACE, 1) == [new]
    raw_index.put(db, [new], [[1, 0]], SPACE)
    later = add(db, "later")
    assert raw_index.pending(db, ROOM, SPACE, 10) == [other]
    raw_index.put(db, [other], [[1, 0]], SPACE)
    assert raw_index.pending(db, ROOM, SPACE, 1) == [later]
    raw_index.put(db, [later], [[1, 0]], SPACE)
    for attempt in range(3, 14):
        assert raw_index.pending(db, ROOM, SPACE, 1) == [bad]
        raw_index.failed(db, [bad], SPACE)
        expected = min(60 * 2**(attempt-1), 6*3600)
        row = db.fetchone("SELECT attempts, retry_at FROM raw_inputs WHERE text='bad'")
        assert row == {"attempts": attempt, "retry_at": now + expected}
        now += expected-1
        assert not raw_index.pending(db, ROOM, SPACE, 1)
        now += 1
    raw_index.put(db, [bad], [[1, 0]], SPACE)
    assert db.fetchone("SELECT attempts, retry_at FROM raw_inputs WHERE text='bad'") == {"attempts": 0, "retry_at": 0}
    assert raw_index.counts(db, ROOM, SPACE)["indexed"] == 4


def test_retry_upgrade_preserves_legacy_due_time_and_successful_vectors(tmp_path, monkeypatch):
    path = tmp_path / "pre_backoff.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE raw_inputs(id INTEGER PRIMARY KEY, umo TEXT NOT NULL,
            persona_id TEXT NOT NULL, space TEXT NOT NULL, text TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0,
            UNIQUE(umo,persona_id,space,text))""")
        conn.execute("INSERT INTO raw_inputs VALUES (1,?,?,?,'retry',500)", (ROOM, PID, SPACE))
        conn.execute("INSERT INTO raw_inputs VALUES (2,?,?,?,'ready',0)", (ROOM, PID, SPACE))
        conn.execute("CREATE TABLE raw_vectors(id INTEGER PRIMARY KEY REFERENCES raw_inputs(id) ON DELETE CASCADE, embedding BLOB NOT NULL)")
        conn.execute("INSERT INTO raw_vectors VALUES (2,X'0000803F00000000')")
    store = UnifiedMemoryStore(path)
    try:
        monkeypatch.setattr(raw_index, "time", SimpleNamespace(time=lambda: 500))
        retry = add(store, "retry")
        ready = add(store, "ready")
        assert matches(store) == [ready.id]
        assert raw_index.pending(store, ROOM, SPACE, 5) == [retry]
        raw_index.failed(store, [retry], SPACE)
        store.close()
        assert store.fetchone("SELECT attempts,retry_at FROM raw_inputs WHERE id=1") == {"attempts": 2, "retry_at": 620}
        assert store.fetchone("SELECT attempts,retry_at FROM raw_inputs WHERE id=2") == {"attempts": 0, "retry_at": 0}
    finally:
        store.close()


def test_atomic_batch_validation(db):
    turns = [add(db, "one"), add(db, "two")]
    for vectors in ([[1, 0]], [[1, 0], [0, 0]], [[1, 0], [0, float("nan")]], [[1, 0], [1, 0, 0]]):
        with pytest.raises(ValueError):
            raw_index.put(db, turns, vectors, SPACE)
    assert raw_index.counts(db, ROOM, SPACE)["pending"] == 2


def test_oldest_vector_and_denied_closest_match_survive_full_history_scan(db, monkeypatch):
    from dynamics_memory.services import vector_cache

    first = add(db, "first")
    assert raw_index.put(db, [first], [[4, 1]], SPACE) == 1
    # The ineligible closest matches must never consume Top-K slots.
    with db.transaction() as conn:
        conn.executemany("INSERT INTO evidence(umo,persona_id,text,sender_id,timestamp) VALUES(?,?,?,'x',1)",
                         ((ROOM, PID, str(i)) for i in range(20_001)))
        conn.execute("INSERT INTO raw_inputs(umo,persona_id,space,text) SELECT umo,persona_id,?,text FROM evidence WHERE sender_id='x'", (SPACE,))
        conn.execute("INSERT INTO raw_vectors(id,embedding) SELECT id,X'0000803F00000000' FROM raw_inputs WHERE text != 'first'")
    for fallback in (False, True):
        if fallback:
            monkeypatch.setattr(vector_cache, "_lazy_numpy", lambda: None)
        hits = raw_index.search(db, ROOM, PID, [1, 0], SPACE, 1, allowed=lambda turn: turn.sender_id == "a")
        assert hits[0][0] == first
        assert hits[0][1] == pytest.approx(4 / (17 ** 0.5))
