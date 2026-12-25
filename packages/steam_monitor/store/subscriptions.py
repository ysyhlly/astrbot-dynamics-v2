"""SQLite subscription checks shared by binding, polling and orphan settlement."""

from __future__ import annotations

import sqlite3
from typing import Any

# A real global binding has neither a group nor an explicit route. Old imports
# can also contain a group/route without a player_bindings profile.
_SUBSCRIPTIONS = """
SELECT gp.steam_id, gp.group_id, gp.added_at AS linked, COALESCE(gs.monitor_epoch, 0) AS epoch, 'member' AS kind
FROM group_players gp LEFT JOIN group_settings gs ON gs.group_id = gp.group_id
WHERE COALESCE(gs.monitor_enabled, 1) = 1
UNION ALL
SELECT pr.steam_id, pr.target_group_id, pr.created_at, COALESCE(gs.monitor_epoch, 0), 'route'
FROM push_routes pr LEFT JOIN group_settings gs ON gs.group_id = pr.target_group_id
WHERE COALESCE(gs.monitor_enabled, 1) = 1
UNION ALL
SELECT pb.steam_id, '', pb.updated_at, 0, 'global' FROM player_bindings pb
WHERE NOT EXISTS (SELECT 1 FROM group_players gp WHERE gp.steam_id = pb.steam_id)
AND NOT EXISTS (SELECT 1 FROM push_routes pr WHERE pr.steam_id = pb.steam_id)
"""

Subscription = tuple[str, float, int, str]
Tickets = dict[str, set[Subscription]]


def subscriptions(conn: sqlite3.Connection, steam_id: str = "") -> Tickets:
    """Capture live links before I/O. At least one must still be live at commit."""
    where = "WHERE steam_id = ?" if steam_id else ""
    rows = conn.execute(
        f"SELECT * FROM ({_SUBSCRIPTIONS}) {where} ORDER BY steam_id",
        (steam_id,) if steam_id else (),
    )
    result: Tickets = {}
    for row in rows:
        link = (row["group_id"], row["linked"], row["epoch"], row["kind"])
        result.setdefault(row["steam_id"], set()).add(link)
    return result


def begin_write(conn: sqlite3.Connection) -> None:
    # The SDK opens a deferred transaction at the first DML statement. Lock
    # before a read/modify/write sequence even with two store connections.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


class GroupFullError(ValueError):
    """A scoped binding would exceed the configured account limit."""


def check_capacity(conn: sqlite3.Connection, group_id: str, sid: str, limit: int | None) -> None:
    if not group_id or limit is None:
        return
    count, existing = conn.execute(
        "SELECT COUNT(*), MAX(steam_id = ?) FROM group_players WHERE group_id = ?", (sid, group_id)
    ).fetchone()
    if not existing and count >= limit:
        raise GroupFullError(f"本群绑定人数已达上限（{limit} 人），无法继续新增。")


def group_limit(config: dict[str, Any]) -> int:
    return max(1, int(config.get("max_group_size", 30) or 30))


def archive_playtime(
    conn: sqlite3.Connection, sid: str, gid: str, name: str, start: float, end: float, seconds: float, source: str,
) -> bool:
    """A no-op is safe only if the exact history row is already present."""
    cursor = conn.execute(
        "INSERT INTO play_sessions(steam_id, game_id, game_name, started_at, ended_at, duration_sec, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(steam_id, game_id, started_at, ended_at) DO NOTHING",
        (sid, gid, name, start, end, seconds, source),
    )
    if cursor.rowcount:
        return True
    if not conn.execute(
        "SELECT 1 FROM play_sessions WHERE steam_id=? AND game_id=? AND started_at=? AND ended_at=?",
        (sid, gid, start, end),
    ).fetchone():
        raise sqlite3.IntegrityError("Steam session history was not persisted")
    return False


def prune_inactive(conn: sqlite3.Connection) -> list[str]:
    """Archive only observed time. Never bill the pause or the exit debounce."""
    where = f"steam_id NOT IN (SELECT steam_id FROM ({_SUBSCRIPTIONS}))"
    rows = conn.execute(f"SELECT * FROM active_sessions WHERE {where}").fetchall()
    for row in rows:
        end = row["exited_at"] if row["exited_at"] is not None else row["last_seen_at"]
        if end > row["started_at"]:
            archive_playtime(
                conn, row["steam_id"], row["game_id"], row["game_name"], row["started_at"],
                end, end - row["started_at"], "live",
            )
        conn.execute("DELETE FROM active_sessions WHERE steam_id = ?", (row["steam_id"],))
    # Never query or deliver late achievements once a subscription is gone.
    conn.execute(f"DELETE FROM achievement_tracking WHERE {where}")
    return [str(row["steam_id"]) for row in rows]
