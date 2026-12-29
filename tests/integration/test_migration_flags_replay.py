"""Migration parity across preview, normal import, and repeated supplemental imports."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tools import migrate_v1_to_v2 as migrate


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


@pytest.mark.parametrize("supplement", [False, True])
@pytest.mark.parametrize("disabled", [False, 0, "0", "false", " OFF "])
def test_disabled_settings_survive_string_conversion(tmp_path, supplement, disabled):
    source, target = tmp_path / "v1", tmp_path / "v2"
    write(source / "visual_media/config.json", {"memes": {"steal_meme": disabled, "enable_embedding_search": disabled}})
    write(source / "dynamics_world/config.json", {"enabled": disabled})
    write(source / "dynamics_horizons/config.json", {"enabled": disabled})
    kwargs = {"supplement_all": True} if supplement else {"domains": ("world", "visual")}
    migrate.migrate_all(source, target, dry_run=True, **kwargs)
    assert not target.exists()
    migrate.migrate_all(source, target, **kwargs)
    visual = json.loads((target / "config/visual_media_config.json").read_text(encoding="utf-8"))
    world = json.loads((target / "config/dynamics_world_config.json").read_text(encoding="utf-8"))
    assert visual["auto_collect_stickers"] is visual["enable_embedding_search"] is False
    assert world["enabled"] is world["enable_idle_reading"] is False


@pytest.mark.parametrize("supplement", [False, True])
def test_ambiguous_flags_are_reported_and_explicit_v2_values_take_priority(tmp_path, supplement):
    source, target = tmp_path / "v1", tmp_path / "v2"
    write(source / "dynamics_world/config.json", {"enabled": None})
    write(source / "dynamics_horizons/config.json", {"enabled": "unknown"})
    write(source / "visual_media/config.json", {"memes": {"steal_meme": "  ", "enable_embedding_search": None}})
    write(target / "config/dynamics_world_config.json", {"enabled": True})
    kwargs = {"supplement_all": True} if supplement else {"domains": ("world", "visual")}
    preview = migrate.migrate_all(source, target, dry_run=True, **kwargs)["domains"]
    planned = preview["configs"] if supplement else preview
    assert planned["world"]["invalid_switches"] == {"enabled": 1, "enable_idle_reading": 1}
    assert planned["visual"]["invalid_switches"] == {"auto_collect_stickers": 1, "enable_embedding_search": 1}
    migrate.migrate_all(source, target, **kwargs)
    world = json.loads((target / "config/dynamics_world_config.json").read_text(encoding="utf-8"))
    visual = json.loads((target / "config/visual_media_config.json").read_text(encoding="utf-8"))
    assert world["enabled"] is True and world["enable_idle_reading"] is False
    assert visual["enable_embedding_search"] is visual["auto_collect_stickers"] is False


def test_automatic_backup_paths_are_exclusive_with_frozen_time(tmp_path, monkeypatch):
    source, target = tmp_path / "v1", tmp_path / "v2"
    write(source / "chat_dynamics/config.json", {"presence_knob": "lively"})
    path = Path("config/chat_dynamics_config.json")
    write(target / path, {"enable": False})
    monkeypatch.setattr(migrate.time, "time", lambda: 1700000000)
    first = migrate.migrate_all(source, target, domains=("core",))
    second = migrate.migrate_all(source, target, domains=("core",))
    assert first["backup_dir"] != second["backup_dir"]
    assert json.loads((Path(first["backup_dir"]) / path).read_text()) == {"enable": False}
    assert json.loads((Path(second["backup_dir"]) / path).read_text())["presence_knob"] == "lively"


def test_steam_member_keys_do_not_reactivate_legacy_choices(tmp_path, monkeypatch):
    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    with closing(sqlite3.connect(source / "steam_monitor.db")) as conn:
        conn.executescript("""
            CREATE TABLE group_settings(group_id TEXT, notify_session TEXT, monitor_enabled INTEGER);
            CREATE TABLE group_players(group_id TEXT, steam_id TEXT);
            CREATE TABLE push_routes(target_group_id TEXT, steam_id TEXT);
            INSERT INTO group_settings VALUES('bot:88_33', 'bot:GroupMessage:88_33', 0);
            INSERT INTO group_players VALUES('bot:88_33', '1234');
            INSERT INTO push_routes VALUES('bot:88_33', '1234');
        """)
    monkeypatch.setattr(migrate.time, "time", lambda: 1700000000)
    migrate.migrate_all(source, target, steam_supplement_only=True)
    db = target / "steam_monitor/steam_monitor.db"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT group_id, monitor_enabled FROM group_settings").fetchall() == [("bot:33", 0)]
        conn.execute("UPDATE group_settings SET monitor_enabled=1,monitor_epoch=10")
        conn.commit()
    backups = []
    for dry_run in (True, False, False):
        report = migrate.migrate_all(source, target, steam_supplement_only=True, dry_run=dry_run)
        if not dry_run:
            backups.append(report["backup_dir"])
        stats = report["domains"]["steam"]
        assert stats["group_players"] == stats["group_settings"] == stats["push_routes"] == 0
    assert backups[0] != backups[1]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT monitor_enabled, monitor_epoch FROM group_settings").fetchall() == [(1, 10)]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("existing", [None, "bot:33", "bot:55_33"])
def test_steam_aliases_fold_before_inserting_and_do_not_clobber_v2(tmp_path, reverse, existing):
    from steam_monitor.store import SteamStore

    source, target = tmp_path / "v1", tmp_path / "v2"
    source.mkdir()
    db = target / "steam_monitor/steam_monitor.db"
    aliases = [
        ("bot:88_33", "bot:GroupMessage:88_33", 1, 1, 1, 1, 10, "2026-10-02", "2026-10-03:1", 50),
        ("bot:77_33", "bot:GroupMessage:77_33", 0, 0, 0, 0, 20, "2026-10-03", "2026-10-03:pending", 30),
    ]
    with closing(sqlite3.connect(source / "steam_monitor.db")) as conn:
        conn.executescript("""
            CREATE TABLE group_settings(group_id TEXT, notify_session TEXT, monitor_enabled INTEGER,
                achievement_enabled INTEGER, rank_push_enabled INTEGER, rank_push_global INTEGER, updated_at REAL);
            CREATE TABLE group_players(group_id TEXT, steam_id TEXT, added_at REAL);
            CREATE TABLE push_routes(target_group_id TEXT, steam_id TEXT, created_at REAL);
            CREATE TABLE kv_meta(key TEXT, value TEXT, updated_at REAL);
        """)
        for row in reversed(aliases) if reverse else aliases:
            group = row[0]
            conn.execute("INSERT INTO group_settings VALUES (?,?,?,?,?,?,?)", row[:7])
            conn.execute("INSERT INTO group_players VALUES (?, '1234', ?)", (group, row[9]))
            conn.execute("INSERT INTO push_routes VALUES (?, '1234', ?)", (group, row[9]))
            conn.execute("INSERT INTO kv_meta VALUES (?, ?, ?)", ("rank_push_last_day:" + group, row[7], row[6]))
            conn.execute("INSERT INTO kv_meta VALUES (?, ?, ?)", ("rank_push_attempt:" + group, row[8], row[6]))
        conn.commit()
    if existing:
        with closing(SteamStore(db)) as store:
            store.init()
            store.execute("INSERT INTO group_settings(group_id, notify_session, monitor_enabled) "
                          "VALUES (?, 'bot:GroupMessage:33', 1)", (existing,))
            store.set_kv("rank_push_last_day:" + existing, "2026-09-02")
            store.set_kv("rank_push_attempt:" + existing, "2026-09-03:stop")
    for attempt in range(2):
        def migrate_steam(dry):
            return migrate.migrate_all(source, target, steam_supplement_only=True, dry_run=dry)["domains"]["steam"]
        preview = migrate_steam(True)
        assert preview == migrate_steam(False)
        assert preview["group_settings"] == int(not existing and attempt == 0)
        assert preview["kv_meta"] == 2 * int(not existing and attempt == 0)
        assert preview["skipped_duplicates"] == (10 if attempt else 8 if existing else 5)
        with closing(sqlite3.connect(db)) as conn:
            settings = conn.execute("SELECT group_id, notify_session, monitor_enabled, achievement_enabled, "
                                    "rank_push_enabled, rank_push_global FROM group_settings").fetchall()
            assert settings == ([("bot:33", "bot:GroupMessage:33", 1, 1, 0, 0)] if existing else
                                [("bot:33", "bot:GroupMessage:77_33", 0, 0, 0, 0)])
            assert dict(conn.execute("SELECT key,value FROM kv_meta")) == {
                "rank_push_last_day:bot:33": "2026-09-02" if existing else "2026-10-03",
                "rank_push_attempt:bot:33": "2026-09-03:stop" if existing else "2026-10-03:pending",
            }
            assert conn.execute("SELECT added_at FROM group_players").fetchall() == [(30,)]
            assert conn.execute("SELECT created_at FROM push_routes").fetchall() == [(30,)]
