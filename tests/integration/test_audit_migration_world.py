"""Worldbook timestamps, per-source anonymous projects and weather ownership (R07/R10/R11)."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dynamics_world.services.geography_weather import GeographyWeatherService
from dynamics_world.store.world_store import WorldSQLiteStore
from tools.migrate_v1_to_v2 import _extract_world_works_and_notes, _target_db_path, migrate_all


def _run(source, target, **options):
    if not options:
        options["domains"] = ("world",)
    existing = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    dry = migrate_all(source, target, dry_run=True, **options)["domains"]
    assert existing == {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    actual = migrate_all(source, target, **options)["domains"]
    assert actual == dry
    return actual


def _world(target):
    return WorldSQLiteStore(_target_db_path(target, "world", False))


@pytest.mark.parametrize(("bucket", "stat"), [("books", "worldbooks"), ("cards", "character_cards")])
def test_iso_dates_are_normalized_before_model_parsing_and_unique_id_check(tmp_path, bucket, stat):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    data = {bucket: {
        "one": {"id": "", "name": "first", "created_at": "2026-12-01T08:00:00+08:00",
                "updated_at": "2026-12-01T00:01:30.500Z"},
        "two": {"id": "one", "name": "duplicate"},
        "three": {"created_at": "123", "updated_at": 456},
    }}
    (source / "worldbook_store.json").write_text(json.dumps(data), encoding="utf-8-sig")
    for run in range(2):
        result = _run(source, target)["world"]
        assert result[stat] == (2 if not run else 0)
        assert result["skipped_duplicates"] == (1 if not run else 3)
        with closing(_world(target)) as store:
            read = store.get_card if bucket == "cards" else store.get_worldbook
            obj = read("one")
            assert obj.name == "first"
            assert obj.created_at == datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
            assert obj.updated_at == obj.created_at + 90.5
            assert store.fetchone(f"SELECT max(updated_at) AS ts FROM {stat}")["ts"] == obj.updated_at
            assert (read("three").created_at, read("three").updated_at) == (123, 456)


@pytest.mark.parametrize("bucket,invalid", [
    ("books", {"updated_at": "invalid-date"}),
    ("cards", {"created_at": "NaN"}),
    ("books", {"entries": [{"priority": "bad"}]}),
])
def test_rejects_invalid_worldbook_rows_in_both_modes_without_partial_import(tmp_path, bucket, invalid):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    data = {bucket: {"first": {"name": "valid"}, "second": invalid}}
    (source / "chat_dynamics").mkdir()
    (source / "chat_dynamics/config.json").write_text('{"enable":true}', encoding="utf-8")
    (source / "worldbook_store.json").write_text(json.dumps(data), encoding="utf-8")
    messages = []
    for dry in (True, False):
        with pytest.raises(ValueError) as exc:
            migrate_all(source, target, domains=("core", "world"), dry_run=dry)
        messages.append(str(exc.value))
    assert messages[0] == messages[1] and bucket in messages[0]
    assert not target.exists()


def test_standalone_worldbook_cli_preserves_epoch_zero(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    data = {"books": {"book": {"created_at": "1970-01-01T00:00:00Z", "updated_at": 0}},
            "cards": {"card": {"created_at": 0, "updated_at": "0"}}}
    (source / "worldbook_store.json").write_text(json.dumps(data), encoding="utf-8")
    tool = Path(__file__).resolve().parents[2] / "tools/migrate_v1_to_v2.py"
    reports = []
    for flags in (["--dry-run"], []):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(tool), "--plugins", "world", "--v1-root", str(source),
             "--v2-root", str(target), "--json", *flags],
            cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        reports.append(json.loads(proc.stdout)["domains"]["world"])
        if flags:
            assert not target.exists()
    assert reports[0] == reports[1]
    with closing(_world(target)) as store:
        for item in (store.get_worldbook("book"), store.get_card("card")):
            assert item.created_at == item.updated_at == 0


def _scene(name):
    return {
        "items": {"pad": {"notes": [{"id": "note", "text": name, "created_at": 1}]}},
        "projects": [{"title": name, "outline": {"item_id": "pad", "record_id": "note"}},
                     {"title": "untitled"}, {"id": "explicit-" + name, "title": "explicit"}],
    }


@pytest.mark.parametrize("supplement", ["world_supplement_only", "supplement_all"])
def test_project_ids_are_stable_across_personas_and_reordering_with_note_links(tmp_path, supplement):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    db = source / "narrative.sqlite3"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE world_scene_state(identity TEXT PRIMARY KEY,state TEXT)")
        for pid in ("A", "B"):
            conn.execute("INSERT INTO world_scene_state VALUES (?,?)", (f'["{pid}","{pid}"]|virtual', json.dumps(_scene(pid))))
    original = {}
    for run in range(2):
        report = _run(source, target, **{supplement: True})
        stats = report["world_supplement" if supplement == "world_supplement_only" else "world_works_schedule"]
        assert stats["written_stories"] == (6 if not run else 0)
        assert stats["carrier_notes"] == (2 if not run else 0)
        with closing(_world(target)) as store:
            for pid in ("A", "B"):
                projects = {p["title"]: p["project_id"] for p in store.list_projects(pid)}
                assert set(projects) == {pid, "untitled", "explicit"}
                assert projects["explicit"] == "explicit-" + pid
                assert projects == original.setdefault(pid, projects)
                note, = store.get_scene(pid)["carrier_notes"]
                assert note["linked_project_id"] == projects[pid]
                assert store.get_project(note["linked_project_id"]).outline == note["text"] == pid
            assert original["A"]["untitled"] != original["B"]["untitled"]
        with closing(sqlite3.connect(db)) as conn, conn:
            for pid in ("A", "B"):
                state = _scene(pid)
                state["projects"].reverse()
                conn.execute("UPDATE world_scene_state SET state=? WHERE identity=?",
                             (json.dumps(state), f'["{pid}","{pid}"]|virtual'))


def test_world_import_and_both_supplements_share_anonymous_ids_across_sources(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "narrative.sqlite3")) as conn, conn:
        conn.execute("CREATE TABLE world_scene_state(identity TEXT PRIMARY KEY,state TEXT)")
        for name, mode in (("A", "virtual"), ("B", "virtual"), ("A", "real")):
            note_id = "note-" + mode
            doc = {"items": {"pad": {"notes": [{"id": note_id, "text": name + mode}]}},
                   "projects": [{"title": "same", "records": [{"item_id": "pad", "record_id": note_id}]}]}
            conn.execute("INSERT INTO world_scene_state VALUES (?,?)", (f'["{name}","{name}"]|{mode}', json.dumps(doc)))
    assert _run(source, target)["world"]["written_stories"] == 3
    assert _run(source, target, supplement_all=True)["world_works_schedule"]["written_stories"] == 0
    assert _run(source, target, world_supplement_only=True)["world_supplement"]["written_stories"] == 0
    with closing(_world(target)) as store:
        assert len(store.list_projects("A")) == 2 and len(store.list_projects("B")) == 1
        for pid in ("A", "B"):
            for note in store.get_scene(pid)["carrier_notes"]:
                project = store.get_project(note["linked_project_id"])
                assert project.persona_id == pid
                assert project.chapters[0]["text"] == note["text"]


def test_rerun_over_legacy_positional_id_reuses_exact_story_and_relinks_only_unchanged_notes(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "narrative.sqlite3")) as db, db, closing(_world(target)) as store:
        db.execute("CREATE TABLE world_scene_state(identity TEXT PRIMARY KEY, state TEXT)")
        for pid in ("A", "B", "C"):
            scene = _scene(pid)
            scene["projects"] = [scene["projects"][0]]
            db.execute("INSERT INTO world_scene_state VALUES (?,?)", (pid, json.dumps(scene)))
            scene["projects"][0]["id"] = "proj_0"
            projects, notes = _extract_world_works_and_notes(scene, pid)
            if pid == "A":
                store.execute("INSERT INTO creative_projects VALUES ('proj_0','A','A','active','draft',?,42)",
                              (json.dumps(projects[0]),))
            if pid == "C":
                notes[0]["text"] = "v2 edit"
            store.save_scene(pid, 2, {"carrier_notes": notes, "custom": "keep"})
    for run in range(2):
        stats = _run(source, target, world_supplement_only=True)["world_supplement"]
        assert stats["written_stories"] == (2 if not run else 0)
        assert stats["carrier_notes"] == 0
        assert stats["repaired_project_links"] == (1 if not run else 0)
        with closing(_world(target)) as store:
            for pid in ("A", "B", "C"):
                project, = store.list_projects(pid)
                scene = store.get_scene(pid)
                assert scene["custom"] == "keep"
                note, = scene["carrier_notes"]
                if pid == "C":
                    assert note["text"] == "v2 edit" and note["linked_project_id"] == "proj_0"
                else:
                    assert note["linked_project_id"] == project["project_id"]
            assert store.get_project("proj_0").persona_id == "A"


def test_weather_settings_by_identity_match_cache_by_key_or_location_never_by_row_order(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "narrative.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE world_environment(identity TEXT PRIMARY KEY, settings TEXT, updated REAL);
            INSERT INTO world_environment VALUES
                ('["A","A"]', '{"mode":"open_meteo","cache_key":"alpha","city":"A"}', 1),
                ('B', '{"mode":"open_meteo","latitude":22.0,"longitude":114,"city":"B"}', 2),
                ('C', '{"mode":"simulated","city":"C"}', 3),
                ('D', '{"mode":"simulated","city":"D"}', 4);
            CREATE TABLE world_weather_cache(cache_key TEXT, payload TEXT, updated REAL, identity TEXT);
            INSERT INTO world_weather_cache VALUES
                ('met|22,114', '{"temp":22}', 100, NULL),
                ('alpha', '{"temp":15}', 101, NULL),
                ('alpha', '{"temp":10}', 90, NULL),
                ('unknown', '{"temp":40}', 120, NULL),
                ('own', '{"temp":23}', 100, '["C","C"]'),
                ('alpha', '{"temp":99}', 130, 'B');
        """)
    for run in range(2):
        report = _run(source, target)["world"]
        assert report["weather_cache"] == (4 if not run else 0)
        assert report["unmatched_weather_snapshots"] == 2
        with closing(_world(target)) as store:
            service = GeographyWeatherService(store)
            for pid, temp in (("A", 15), ("B", 22), ("C", 23)):
                settings, snapshot = store.get_weather_record(pid)
                assert settings["city"] == pid and snapshot["temp"] == temp
                snap, refresh = service.get_weather_cached(pid, now=150)
                assert snap["temp"] == temp and not refresh
            assert store.get_weather_record("D") == ({"mode": "simulated", "city": "D"}, {})


def test_weather_no_cross_persona_fallback_and_native_v2_wins(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "narrative.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE world_environment(identity TEXT, settings TEXT);
            INSERT INTO world_environment VALUES ('A', '{"city":"A"}'), ('B', '{"city":"B"}');
            CREATE TABLE world_weather_cache(cache_key TEXT,payload TEXT,updated REAL);
            INSERT INTO world_weather_cache VALUES ('unknown', '{"temp":42}', 123);
        """)
    with closing(_world(target)) as store:
        store.save_weather_record("A", {"city": "native"}, {"temp": 11})
    for run in range(2):
        report = _run(source, target)["world"]
        assert report["weather_cache"] == (1 if not run else 0)
        assert report["unmatched_weather_snapshots"] == 1
        with closing(_world(target)) as store:
            assert store.get_weather_record("A") == ({"city": "native"}, {"temp": 11})
            assert store.get_weather_record("B") == ({"city": "B"}, {})


def test_weather_environment_only_and_identified_snapshots_without_environment(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "narrative.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE world_environment(identity TEXT, settings TEXT, revision INTEGER);
            INSERT INTO world_environment VALUES ('["A","A"]', '{"city":"A"}', 2),
                 ('B', '{"city":"B"}', 1), ('A', '{"city":"old"}', 1);
        """)
    for run in range(2):
        assert _run(source, target)["world"]["weather_cache"] == (2 if not run else 0)
        with closing(_world(target)) as store:
            for pid in ("A", "B"):
                assert store.get_weather_record(pid) == ({"city": pid}, {})
    with closing(sqlite3.connect(source / "narrative.sqlite3")) as db, db:
        db.executescript("""
            DROP TABLE world_environment;
            CREATE TABLE world_weather_cache(cache_key TEXT, payload TEXT, updated REAL);
            INSERT INTO world_weather_cache VALUES ('first', '{"persona_id":"A","temp":11}', 100),
                 ('second', '{"identity":"B","temp":22}', 200);
        """)
    other = tmp_path / "other"
    assert _run(source, other)["world"]["weather_cache"] == 2
    with closing(_world(other)) as store:
        assert store.get_weather_record("A")[1]["temp"] == 11
        assert store.get_weather_record("B")[1]["temp"] == 22
