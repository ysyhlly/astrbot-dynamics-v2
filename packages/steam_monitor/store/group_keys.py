"""Adapter-safe group lookups and idempotent consolidation of member-session rows."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from ..group_scope import normalize_group_key, notify_group

_GROUPS = (
    "SELECT group_id FROM group_settings UNION SELECT group_id FROM group_players "
    "UNION SELECT target_group_id AS group_id FROM push_routes"
)


def resolve_group(
    conn: sqlite3.Connection, group_id: str, preferred_adapter: str = "", *, notify_session: str = "",
) -> str:
    gid = str(group_id or "").strip()
    if not gid:
        return ""
    gid = notify_group(gid) or gid
    if preferred_adapter and ":" not in gid:
        gid = f"{preferred_adapter}:{gid}"
    dest = notify_group(notify_session)
    if dest and gid in {dest.split(":", 1)[1], notify_session.split(":", 2)[2]}:
        # An adapter is known. Never alias this write to another adapter's
        # unique matching group just because it was registered first.
        gid = dest
    if conn.execute(
        "SELECT 1 FROM group_settings WHERE group_id = ? "
        "UNION ALL SELECT 1 FROM group_players WHERE group_id = ? "
        "UNION ALL SELECT 1 FROM push_routes WHERE target_group_id = ? LIMIT 1",
        (gid, gid, gid),
    ).fetchone():
        return gid
    if ":" in gid:
        if not notify_session or dest:
            gid = normalize_group_key(gid)
        bare = gid.split(":", 1)[1]
        row = conn.execute("SELECT notify_session FROM group_settings WHERE group_id = ?", (bare,)).fetchone()
        return bare if row and notify_group(row["notify_session"]) == gid else gid
    # Explicit unscoped admin lookups retain v1's unique-adapter convenience.
    rows = conn.execute(f"SELECT group_id FROM ({_GROUPS}) WHERE substr(group_id, instr(group_id, ':') + 1) = ? LIMIT 2", (gid,)).fetchall()
    return str(rows[0]["group_id"]) if len(rows) == 1 else gid


def _merge_receipts(conn: sqlite3.Connection, old: str, new: str) -> None:
    for prefix in ("rank_push_last_day:", "rank_push_attempt:"):
        source, target = prefix + old, prefix + new
        rows = conn.execute("SELECT value, updated_at FROM kv_meta WHERE key IN (?, ?)", (source, target)).fetchall()
        if rows:
            # ISO day first. A pending/terminal state outranks a numeric retry
            # on the same day, so merging never reopens an uncertain send.
            best = max(rows, key=lambda row: str(row["value"]))
            conn.execute(
                "INSERT OR REPLACE INTO kv_meta(key, value, updated_at) VALUES (?, ?, ?)",
                (target, best["value"], best["updated_at"]),
            )
            conn.execute("DELETE FROM kv_meta WHERE key = ?", (source,))


def _merge_settings(conn: sqlite3.Connection, old: str, new: str) -> None:
    rows = conn.execute(
        "SELECT * FROM group_settings WHERE group_id IN (?, ?) ORDER BY updated_at DESC, group_id ASC",
        (old, new),
    ).fetchall()
    if not rows:
        return
    # Preserve a real delivery UMO. Do not opt a merged group back into a
    # notification or a wider ranking scope that one of its rows had disabled.
    dest = next((row["notify_session"] for row in rows if notify_group(row["notify_session"]) == new), "")
    flags = ("monitor_enabled", "achievement_enabled", "rank_push_enabled", "rank_push_global")
    conn.execute(
        "INSERT INTO group_settings(group_id, notify_session, monitor_enabled, achievement_enabled, "
        "rank_push_enabled, rank_push_global, updated_at, monitor_epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(group_id) DO UPDATE SET notify_session=excluded.notify_session, "
        "monitor_enabled=excluded.monitor_enabled, achievement_enabled=excluded.achievement_enabled, "
        "rank_push_enabled=excluded.rank_push_enabled, rank_push_global=excluded.rank_push_global, "
        "updated_at=excluded.updated_at, monitor_epoch=excluded.monitor_epoch",
        (new, dest, *(int(all(row[key] for row in rows)) for key in flags), rows[0]["updated_at"],
         max(row["monitor_epoch"] for row in rows) + 1),
    )
    conn.execute("DELETE FROM group_settings WHERE group_id = ?", (old,))


def group_aliases(groups: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Use the same canonical keys during migration previews, import and startup."""
    aliases: dict[str, str] = {}
    bare_groups: dict[str, str] = {}
    existing: set[str] = set()
    for old, session_umo in groups:
        old = str(old)
        existing.add(old)
        new = normalize_group_key(old)
        dest = notify_group(session_umo)
        if dest:
            adapter, bare = dest.split(":", 1)
            session = session_umo.split(":", 2)[2]
            if old == bare:
                bare_groups[old] = dest
            elif old in {session, f"{adapter}:{session}"}:
                new = dest
        if old != new and (not session_umo or dest == new):
            aliases[old] = new
    # Leave standalone bare v1 primary keys intact for non-clobbering
    # supplemental imports. A matching UMO is still required on scoped reads.
    canonical = existing.union(aliases.values())
    aliases.update({bare: dest for bare, dest in bare_groups.items() if dest in canonical})
    return aliases


def merge_member_groups(conn: sqlite3.Connection, *, aliases: dict[str, str] | None = None) -> bool:
    """Consolidate a store on open or a staged legacy export before importing it."""
    if aliases is None:
        rows = conn.execute(f"SELECT g.group_id, s.notify_session FROM ({_GROUPS}) g LEFT JOIN group_settings s USING(group_id)")
        aliases = group_aliases((row["group_id"], row["notify_session"] or "") for row in rows)
    for old, new in aliases.items():
        _merge_settings(conn, old, new)
        conn.execute(
            "INSERT INTO group_players(group_id, steam_id, added_at) "
            "SELECT ?, steam_id, added_at FROM group_players WHERE group_id = ? "
            "ON CONFLICT(group_id, steam_id) DO UPDATE SET added_at = min(added_at, excluded.added_at)",
            (new, old),
        )
        conn.execute("DELETE FROM group_players WHERE group_id = ?", (old,))
        conn.execute(
            "INSERT INTO push_routes(steam_id, target_group_id, created_at) "
            "SELECT steam_id, ?, created_at FROM push_routes WHERE target_group_id = ? "
            "ON CONFLICT(steam_id, target_group_id) DO UPDATE SET created_at = min(created_at, excluded.created_at)",
            (new, old),
        )
        conn.execute("DELETE FROM push_routes WHERE target_group_id = ?", (old,))
        _merge_receipts(conn, old, new)
    return bool(aliases)
