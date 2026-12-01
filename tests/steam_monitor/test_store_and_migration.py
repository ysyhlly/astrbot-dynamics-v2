"""Tests for SteamStore WAL persistence and v1 steam_monitor.db compatibility."""

from __future__ import annotations

import sqlite3
import tarfile
import time
from pathlib import Path

from steam_monitor.models import ActiveSession
from steam_monitor.store import SteamStore


def _create_v1_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE kv_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE group_settings (
            group_id TEXT PRIMARY KEY, notify_session TEXT NOT NULL DEFAULT '',
            monitor_enabled INTEGER NOT NULL DEFAULT 1, achievement_enabled INTEGER NOT NULL DEFAULT 1,
            rank_push_enabled INTEGER NOT NULL DEFAULT 0, rank_push_global INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE group_players (
            group_id TEXT NOT NULL, steam_id TEXT NOT NULL, added_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (group_id, steam_id)
        );
        CREATE TABLE push_routes (
            steam_id TEXT NOT NULL, target_group_id TEXT NOT NULL, created_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (steam_id, target_group_id)
        );
        CREATE TABLE player_bindings (
            steam_id TEXT PRIMARY KEY, qq_id TEXT NOT NULL DEFAULT '', nickname TEXT NOT NULL DEFAULT '',
            last_persona_name TEXT NOT NULL DEFAULT '', last_avatar_url TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE active_sessions (
            steam_id TEXT PRIMARY KEY, game_id TEXT NOT NULL, game_name TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'playing',
            exited_at REAL, exit_deadline REAL, last_seen_at REAL NOT NULL DEFAULT 0,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            player_name TEXT NOT NULL DEFAULT '', avatar_url TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE play_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, steam_id TEXT NOT NULL, game_id TEXT NOT NULL,
            game_name TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL, ended_at REAL NOT NULL,
            duration_sec REAL NOT NULL, source TEXT NOT NULL DEFAULT 'live',
            UNIQUE(steam_id, game_id, started_at, ended_at)
        );
        CREATE TABLE legacy_daily_playtime (
            day_key TEXT NOT NULL, steam_id TEXT NOT NULL, game_id TEXT NOT NULL,
            game_name TEXT NOT NULL DEFAULT '', seconds REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (day_key, steam_id, game_id)
        );
        CREATE TABLE game_cache (
            game_id TEXT PRIMARY KEY, name_zh TEXT NOT NULL DEFAULT '', name_en TEXT NOT NULL DEFAULT '',
            header_url TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL DEFAULT 0
        );
        """
    )
    now = time.time()
    con.execute(
        "INSERT INTO group_settings VALUES ('bot1:620537488', 'bot1:GroupMessage:620537488', 1, 1, 1, 0, ?)",
        (now,),
    )
    con.execute("INSERT INTO group_players VALUES ('bot1:620537488', '76561199166170416', ?)", (now,))
    con.execute(
        "INSERT INTO player_bindings VALUES ('76561199166170416', '10001', '小明', 'XiaoMing', 'https://a.jpg', ?)",
        (now,),
    )
    con.execute(
        "INSERT INTO play_sessions(steam_id, game_id, game_name, started_at, ended_at, duration_sec, source) "
        "VALUES ('76561199166170416', '730', 'CS2', ?, ?, 1800.0, 'legacy_session')",
        (now - 3600, now - 1800),
    )
    con.execute("INSERT INTO game_cache VALUES ('730', '反恐精英2', 'Counter-Strike 2', 'https://h.jpg', ?)", (now,))
    con.commit()
    con.close()


def test_store_opens_v1_db_in_place_without_data_loss(tmp_path: Path) -> None:
    db_path = tmp_path / "steam_monitor.db"
    _create_v1_db(db_path)

    store = SteamStore(db_path)
    store.init()
    try:
        # Resolves both adapter-scoped and bare legacy group IDs
        assert store.resolve_group_id("620537488") == "bot1:620537488"
        assert store.resolve_group_id("bot1:620537488") == "bot1:620537488"
        assert store.list_group_players("620537488") == ["76561199166170416"]

        binding = store.find_binding_by_qq("10001")
        assert binding is not None
        assert binding.display_name == "小明"

        sessions, total = store.list_play_sessions(group_id="620537488")
        assert total == 1
        assert sessions[0].game_name == "CS2"

        gc = store.get_game_cache("730")
        assert gc is not None and gc["name_zh"] == "反恐精英2"

        # v2 achievement_events table works cleanly on upgraded v1 DB
        inserted = store.record_achievement_events(
            steam_id="76561199166170416",
            player_name="小明",
            game_id="730",
            game_name="CS2",
            achievements=[{"apiname": "WIN_BOMB", "display_name": "拆弹专家", "percent": 12.5}],
        )
        assert inserted == 1
        achs = store.list_achievement_events(steam_id="76561199166170416")
        assert len(achs) == 1
        assert achs[0].display_name == "拆弹专家"
    finally:
        store.close()


def test_store_active_session_orphan_pruning_on_group_disable(tmp_path: Path) -> None:
    store = SteamStore(tmp_path / "steam.db")
    store.init()
    try:
        store.upsert_binding("76561198000000001", qq_id="999", nickname="Alice", group_id="g1")
        store.upsert_active_session(
            ActiveSession(steam_id="76561198000000001", game_id="570", game_name="Dota 2", started_at=1000.0)
        )
        assert store.get_active_session("76561198000000001") is not None
        store.upsert_group_settings("g1", monitor_enabled=False)
        assert store.get_active_session("76561198000000001") is None
    finally:
        store.close()


def test_store_reads_real_live_backup_if_available(tmp_path: Path) -> None:
    tar_path = Path(
        r"C:\astrbot\work\dynamics-v2-deploy-20261201\live-backup-20261201-124951\plugin_data\astrbot_plugin_dynamics_games.tar.gz"
    )
    if not tar_path.is_file():
        return
    extracted = tmp_path / "live_steam_monitor.db"
    with tarfile.open(tar_path, "r:gz") as tf:
        member = next((m for m in tf.getmembers() if m.name.endswith("steam_monitor.db")), None)
        assert member is not None
        fobj = tf.extractfile(member)
        assert fobj is not None
        extracted.write_bytes(fobj.read())

    store = SteamStore(extracted)
    store.init()
    try:
        bindings = store.list_bindings_with_groups()
        assert len(bindings) >= 19
        groups = store.list_group_settings()
        assert len(groups) >= 1
        sessions, total = store.list_play_sessions(limit=10)
        assert total >= 2000
        assert len(sessions) == 10
    finally:
        store.close()
