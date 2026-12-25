"""Commit a poll response only while its subscriptions and previous session still exist."""

from __future__ import annotations

from ..models import ActiveSession, PlayerStatus, SessionEvent
from .steam_store import SteamStore
from .subscriptions import Subscription, begin_write, subscriptions


def commit_observation(
    store: SteamStore,
    sid: str,
    links: set[Subscription],
    previous: ActiveSession | None,
    current: ActiveSession | None,
    events: list[SessionEvent],
    profile: PlayerStatus | None,
    now: float,
) -> bool:
    """The network work is already complete. Keep the SQLite write transaction short."""
    with store.transaction() as conn:
        begin_write(conn)
        if links.isdisjoint(subscriptions(conn, sid).get(sid, ())):
            return False
        if store.get_active_session(sid) != previous:
            return False
        if profile is not None:
            conn.execute(
                "UPDATE player_bindings SET last_persona_name = ?, last_avatar_url = ?, profile_synced_at = ? "
                "WHERE steam_id = ?",
                (profile.persona_name, profile.avatar_url, now, sid),
            )
        for event in events:
            if event.kind != "closed" or event.ended_at is None:
                continue
            if event.duration_sec >= 15:
                store.record_play_session(
                    steam_id=sid,
                    game_id=event.game_id,
                    game_name=event.game_name,
                    started_at=event.started_at,
                    ended_at=event.ended_at,
                    duration_sec=event.duration_sec,
                )
            # A valid achievement baseline must survive the session transition,
            # even if completion is interrupted before the final diff is saved.
            conn.execute(
                "UPDATE achievement_tracking SET ended_at = ? WHERE steam_id = ? AND game_id = ? AND started_at = ?",
                (event.ended_at, sid, event.game_id, event.started_at),
            )
        if current is not None:
            store.upsert_active_session(current)
        elif previous is not None:
            store.delete_active_session(sid)
        return True
