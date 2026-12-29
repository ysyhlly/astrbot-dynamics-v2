"""Durable per-session achievement baselines. Commit discoveries and progress together."""

from __future__ import annotations

from typing import Any

from ..models import ActiveSession
from .steam_store import SteamStore
from .subscriptions import begin_write, subscriptions

_KEY = "steam_id = ? AND game_id = ? AND started_at = ?"


def identity(session: ActiveSession) -> tuple[str, str, float]:
    return session.steam_id, session.game_id, session.started_at


def checkpoint(store: SteamStore, session: ActiveSession) -> dict[str, Any] | None:
    return store.fetchone(f"SELECT * FROM achievement_tracking WHERE {_KEY}", identity(session))


def pending(store: SteamStore) -> list[dict[str, Any]]:
    return store.fetchall(
        "SELECT * FROM achievement_tracking WHERE ended_at IS NOT NULL ORDER BY retry_at, ended_at"
    )


def defer(store: SteamStore, session: ActiveSession, retry_at: float) -> None:
    store.execute(
        f"UPDATE achievement_tracking SET retry_at = ?, retry_count = retry_count + 1 WHERE {_KEY} AND ended_at IS NOT NULL",
        (retry_at, *identity(session)),
    )


def save_diff(
    store: SteamStore,
    session: ActiveSession,
    names: set[str],
    items: list[dict[str, Any]],
    now: float,
    *,
    final: bool,
) -> list[dict[str, Any]] | None:
    """Ignore in-flight responses after an unbind, pause, or replacement session."""
    sid, gid, started = identity(session)
    with store.transaction() as conn:
        begin_write(conn)
        if not subscriptions(conn, sid):
            return None
        existing = checkpoint(store, session)
        if final:
            if not existing or existing["ended_at"] is None:
                return None
        elif store.get_active_session(sid) != session:
            return None

        old = store.list_recorded_achievement_apinames(sid, gid)
        fresh = [item for item in items if item["apiname"] not in old]
        if fresh:
            count = store.record_achievement_events(
                steam_id=sid, player_name=session.player_name or sid, game_id=gid,
                game_name=session.game_name, achievements=fresh, unlocked_at=now,
            )
            if count != len(fresh):
                raise RuntimeError("Steam achievement write incomplete")
        if final:
            conn.execute(f"DELETE FROM achievement_tracking WHERE {_KEY}", (sid, gid, started))
        else:
            if existing:
                names.update(store.loads_json(existing["baseline"], []))
            names.update(old)
            conn.execute(
                "INSERT INTO achievement_tracking(steam_id, game_id, started_at, game_name, player_name, baseline, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(steam_id, game_id, started_at) DO UPDATE SET "
                "baseline=excluded.baseline, checked_at=excluded.checked_at, player_name=excluded.player_name, "
                "game_name=excluded.game_name",
                (sid, gid, started, session.game_name, session.player_name, store.dumps_json(sorted(names)), now),
            )
        return fresh
