"""Group history migration must keep event privacy and cached biography revisions (R01/R02)."""

import json
import sqlite3
from contextlib import closing

import pytest

from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore
from tools.migrate_v1_to_v2 import migrate_all


def _run(source, target):
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    preview = migrate_all(source, target, domains=("memory",), dry_run=True)["domains"]["memory"]
    assert before == {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    result = migrate_all(source, target, domains=("memory",))["domains"]["memory"]
    assert result == preview
    return result


def _store(root):
    store = UnifiedMemoryStore(root / "dynamics_memory/dynamics_memory.db")
    store.init()
    return store


def test_event_hides_follow_new_ids_per_group_and_survive_later_imports(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(_store(target)) as store:
        store.execute("""
            INSERT INTO chronicle_events(umo, kind, title, detail, event_at, created_at)
            VALUES ('g', 'moment', 'v2', '', 42, 42)
        """)
    history = source / "history.sqlite3"
    with closing(sqlite3.connect(history)) as db, db:
        db.executescript("""
            CREATE TABLE events (id INTEGER, umo TEXT, payload TEXT, updated REAL);
            INSERT INTO events VALUES (1, 'g', '{"title":"private"}', 10);
            INSERT INTO events VALUES (1, 'another', '{"title":"public"}', 11);
            CREATE TABLE hides (umo TEXT, uid TEXT, event_id TEXT);
            INSERT INTO hides VALUES ('g', 'actor', '1'), ('g', '', '1'), ('g', 'member', ''),
                                     ('third', '', '1'), ('g', '', '777');
        """)
    for run in range(2):
        result = _run(source, target)
        assert result["chronicle_events"] == (2 if not run else 0)
        assert result["privacy_hides"] == (2 if not run else 0)
        assert result["unresolved_event_hides"] == 2
        with closing(_store(target)) as store:
            chron = ChronicleStore(store)
            assert [(e.id, e.title) for e in chron.list_events("g")] == [(1, "v2")]
            assert [e.title for e in chron.list_events("another")] == ["public"]
            assert chron.hidden_ids("g", "member") == {"member"}
            assert chron.hidden_ids("g", "event") == {"2"}
            assert not chron.hidden_ids("third", "event")

    # A newly recovered hide may arrive after the v1 events have been archived.
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("DROP TABLE events")
        db.execute("INSERT INTO hides VALUES ('another', '', '1')")
    assert _run(source, target)["privacy_hides"] == 1
    with closing(_store(target)) as store:
        chron = ChronicleStore(store)
        assert chron.hidden_ids("another", "event") == {"3"}
        assert chron.list_events("another") == []
        assert [e.title for e in chron.list_events("g")] == ["v2"]


def test_legacy_claim_without_a_verified_mapping_never_hides_native_event(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(_store(target)) as store:
        store.execute("CREATE TABLE _v1_migration_ledger(source_key TEXT PRIMARY KEY, migrated_at REAL)")
        store.execute("INSERT INTO _v1_migration_ledger VALUES ('v1_chron_ev:1', 1)")
        store.execute("""
            INSERT INTO chronicle_events(umo, kind, title, detail, event_at, created_at)
            VALUES ('g', 'moment', 'v2', '', 42, 42)
        """)
    with closing(sqlite3.connect(source / "history.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE events (id INTEGER, umo TEXT, payload TEXT, updated REAL);
            INSERT INTO events VALUES (1, 'g', '{"title":"old"}', 10);
            CREATE TABLE hides (umo TEXT, uid TEXT, event_id TEXT);
            INSERT INTO hides VALUES ('g', '', '1');
        """)
    result = _run(source, target)
    assert result["chronicle_events"] == result["privacy_hides"] == 0
    assert result["unresolved_event_hides"] == 1
    with closing(_store(target)) as store:
        assert [e.title for e in ChronicleStore(store).list_events("g")] == ["v2"]


def test_event_map_and_hide_commit_together_after_a_failed_write(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "history.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE events (id INTEGER, umo TEXT, payload TEXT, updated REAL);
            INSERT INTO events VALUES (7, 'g', '{"title":"private"}', 10);
            CREATE TABLE hides (umo TEXT, uid TEXT, event_id TEXT);
            INSERT INTO hides VALUES ('g', '', '7');
        """)
    with closing(_store(target)) as store:
        store.execute("""CREATE TRIGGER simulate_failed_hide BEFORE INSERT ON privacy_hides
                         BEGIN SELECT RAISE(ABORT, 'test hide failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test hide failure"):
        migrate_all(source, target, domains=("memory",))
    with closing(_store(target)) as store:
        assert not store.fetchall("SELECT id FROM chronicle_events")
        store.execute("DROP TRIGGER simulate_failed_hide")
    assert _run(source, target)["privacy_hides"] == 1
    with closing(_store(target)) as store:
        assert ChronicleStore(store).list_events("g") == []
        store.execute("DELETE FROM chronicle_events")
    result = _run(source, target)
    assert result["chronicle_events"] == result["privacy_hides"] == 0
    assert result["unresolved_event_hides"] == 1


def test_biographies_keep_v2_revision_and_take_newest_valid_v1_per_style(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(_store(target)) as store:
        store.execute("INSERT INTO privacy_meta VALUES ('g', 3, 1)")
        store.execute("""
            INSERT INTO chronicle_biographies(umo, member_id, content, privacy_revision, updated_at)
            VALUES ('g', 'u', 'v2', 3, 200)
        """)
        initial = ChronicleStore(store).list_biographies("g")
    with closing(sqlite3.connect(source / "history.sqlite3")) as db, db:
        db.execute("CREATE TABLE reports(id INTEGER PRIMARY KEY, umo TEXT, entry TEXT, created REAL)")
        for index, (scope, created, bios) in enumerate([
            ("g", 100, [{"sender_id": "u", "text": "old"}, {"sender_id": "other", "text": "privacy pending"}]),
            ("other", "1970-01-01T00:05:00Z", [{"sender_id": "u", "text": "new"}]),
            ("other", 20, [{"member_id": "u", "content": "old"}, {"member_id": "u", "style": "fun", "content": "alt"}]),
            ("other", 500, [None, {"sender_id": "u", "text": "  "}, {"text": "missing member"}]),
            ("g", 400, [{"sender_id": "u", "text": "still v1"}]),
        ], 1):
            db.execute("INSERT INTO reports VALUES (?, ?, ?, ?)", (index, scope, json.dumps({"biographies": bios}), created))
    for run in range(2):
        assert _run(source, target)["chronicle_biographies"] == (3 if not run else 0)
        with closing(_store(target)) as store:
            chron = ChronicleStore(store)
            assert chron.list_biographies("g") == initial
            assert chron.get_cached_biography("g", "u", "official", 3).content == "v2"
            assert chron.get_cached_biography("g", "other", "official", 3) is None
            assert {(r["style"], r["content"], r["updated_at"]) for r in chron.list_biographies("other")} == {
                ("official", "new", 300), ("fun", "alt", 20),
            }
