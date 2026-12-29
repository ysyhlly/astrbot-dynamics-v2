"""SQLite DDL schema (v1 compatible + v2 achievement_events) and row hydrators for Steam Monitor."""

from __future__ import annotations

import sqlite3
from typing import Any

from ..models import AchievementEvent, GroupSettings, PlayerBinding, PlaySession

STEAM_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS group_settings (
    group_id TEXT PRIMARY KEY,
    notify_session TEXT NOT NULL DEFAULT '',
    monitor_enabled INTEGER NOT NULL DEFAULT 1,
    achievement_enabled INTEGER NOT NULL DEFAULT 1,
    rank_push_enabled INTEGER NOT NULL DEFAULT 0,
    rank_push_global INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    monitor_epoch INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS group_players (
    group_id TEXT NOT NULL,
    steam_id TEXT NOT NULL,
    added_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, steam_id)
);
CREATE INDEX IF NOT EXISTS idx_group_players_sid ON group_players(steam_id);

CREATE TABLE IF NOT EXISTS push_routes (
    steam_id TEXT NOT NULL,
    target_group_id TEXT NOT NULL,
    created_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (steam_id, target_group_id)
);
CREATE INDEX IF NOT EXISTS idx_push_routes_group ON push_routes(target_group_id);

CREATE TABLE IF NOT EXISTS player_bindings (
    steam_id TEXT PRIMARY KEY,
    qq_id TEXT NOT NULL DEFAULT '',
    nickname TEXT NOT NULL DEFAULT '',
    last_persona_name TEXT NOT NULL DEFAULT '',
    last_avatar_url TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    profile_synced_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_player_bindings_qq ON player_bindings(qq_id);

CREATE TABLE IF NOT EXISTS active_sessions (
    steam_id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    game_name TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'playing',
    exited_at REAL,
    exit_deadline REAL,
    last_seen_at REAL NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    player_name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS play_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    steam_id TEXT NOT NULL,
    game_id TEXT NOT NULL,
    game_name TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    duration_sec REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'live',
    UNIQUE(steam_id, game_id, started_at, ended_at)
);
CREATE INDEX IF NOT EXISTS idx_play_sessions_window ON play_sessions(started_at, ended_at);
CREATE INDEX IF NOT EXISTS idx_play_sessions_sid_window ON play_sessions(steam_id, started_at, ended_at);

CREATE TABLE IF NOT EXISTS legacy_daily_playtime (
    day_key TEXT NOT NULL,
    steam_id TEXT NOT NULL,
    game_id TEXT NOT NULL,
    game_name TEXT NOT NULL DEFAULT '',
    seconds REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day_key, steam_id, game_id)
);
CREATE INDEX IF NOT EXISTS idx_legacy_daily_range ON legacy_daily_playtime(day_key, steam_id);

CREATE TABLE IF NOT EXISTS game_cache (
    game_id TEXT PRIMARY KEY,
    name_zh TEXT NOT NULL DEFAULT '',
    name_en TEXT NOT NULL DEFAULT '',
    header_url TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS achievement_tracking (
    steam_id TEXT NOT NULL,
    game_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    game_name TEXT NOT NULL,
    player_name TEXT NOT NULL,
    baseline TEXT NOT NULL,
    checked_at REAL NOT NULL,
    ended_at REAL,
    retry_at REAL NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (steam_id, game_id, started_at)
);

CREATE TABLE IF NOT EXISTS achievement_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    steam_id TEXT NOT NULL,
    player_name TEXT NOT NULL DEFAULT '',
    game_id TEXT NOT NULL,
    game_name TEXT NOT NULL DEFAULT '',
    apiname TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    icon_url TEXT NOT NULL DEFAULT '',
    global_percent REAL,
    unlocked_at REAL NOT NULL,
    time_source TEXT NOT NULL DEFAULT 'legacy',
    UNIQUE(steam_id, game_id, apiname)
);
CREATE INDEX IF NOT EXISTS idx_achievement_events_time ON achievement_events(unlocked_at DESC);
CREATE INDEX IF NOT EXISTS idx_achievement_events_sid ON achievement_events(steam_id, unlocked_at DESC);
"""


def upgrade_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(STEAM_SCHEMA_SQL)
    if "monitor_epoch" not in {row[1] for row in conn.execute("PRAGMA table_info(group_settings)")}:
        conn.execute("ALTER TABLE group_settings ADD COLUMN monitor_epoch INTEGER NOT NULL DEFAULT 0")
    if "profile_synced_at" not in {row[1] for row in conn.execute("PRAGMA table_info(player_bindings)")}:
        conn.execute("ALTER TABLE player_bindings ADD COLUMN profile_synced_at REAL NOT NULL DEFAULT 0")
    if "retry_count" not in {row[1] for row in conn.execute("PRAGMA table_info(achievement_tracking)")}:
        conn.execute("ALTER TABLE achievement_tracking ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    if "time_source" not in {row[1] for row in conn.execute("PRAGMA table_info(achievement_events)")}:
        conn.execute("ALTER TABLE achievement_events ADD COLUMN time_source TEXT NOT NULL DEFAULT 'legacy'")


def row_to_group(row: dict[str, Any] | sqlite3.Row | None, gid: str) -> GroupSettings:
    if row is None:
        return GroupSettings(group_id=gid)
    return GroupSettings(
        group_id=str(row["group_id"]),
        notify_session=str(row["notify_session"] or ""),
        monitor_enabled=bool(row["monitor_enabled"]),
        achievement_enabled=bool(row["achievement_enabled"]),
        rank_push_enabled=bool(row["rank_push_enabled"]),
        rank_push_global=bool(row["rank_push_global"]),
        monitor_epoch=int(row["monitor_epoch"]) if "monitor_epoch" in row.keys() else 0,
        updated_at=float(row["updated_at"] or 0.0),
    )


def row_to_binding(row: dict[str, Any] | sqlite3.Row) -> PlayerBinding:
    return PlayerBinding(
        steam_id=str(row["steam_id"]),
        qq_id=str(row["qq_id"] or ""),
        nickname=str(row["nickname"] or ""),
        last_persona_name=str(row["last_persona_name"] or ""),
        last_avatar_url=str(row["last_avatar_url"] or ""),
        profile_synced_at=float(row["profile_synced_at"] or 0) if "profile_synced_at" in row.keys() else 0.0,
        updated_at=float(row["updated_at"] or 0.0),
    )


def row_to_play_session(row: dict[str, Any] | sqlite3.Row) -> PlaySession:
    return PlaySession(
        id=int(row["id"]),
        steam_id=str(row["steam_id"]),
        game_id=str(row["game_id"]),
        game_name=str(row["game_name"] or ""),
        started_at=float(row["started_at"]),
        ended_at=float(row["ended_at"]),
        duration_sec=float(row["duration_sec"]),
        source=str(row["source"] or "live"),
    )


def row_to_achievement(row: dict[str, Any] | sqlite3.Row) -> AchievementEvent:
    return AchievementEvent(
        id=int(row["id"]),
        steam_id=str(row["steam_id"]),
        player_name=str(row["player_name"] or ""),
        game_id=str(row["game_id"]),
        game_name=str(row["game_name"] or ""),
        apiname=str(row["apiname"]),
        display_name=str(row["display_name"] or row["apiname"]),
        description=str(row["description"] or ""),
        icon_url=str(row["icon_url"] or ""),
        global_percent=float(row["global_percent"]) if row["global_percent"] is not None else None,
        unlocked_at=float(row["unlocked_at"]),
        time_source=str(row["time_source"] or "legacy"),
    )
