"""Read membership and both sides of session archival in one SQLite snapshot."""

from datetime import tzinfo
from typing import Any

from ..models import GroupSettings
from ..store import SteamStore
from ..store.subscriptions import Tickets
from .notification_preferences import rank_members
from .state_machine import aggregate_playtime_window, natural_day_bounds


def rank_snapshot(
    store: SteamStore, group_id: str, start_day: str, end_day: str, now: float, *,
    push_group: GroupSettings | None = None, tz: tzinfo | None = None,
) -> tuple[Tickets, list[dict[str, Any]]]:
    start, _ = natural_day_bounds(start_day, tz=tz)
    _, end = natural_day_bounds(end_day, tz=tz)
    with store.read_snapshot():
        members = rank_members(store, push_group) if push_group else {}
        sids = list(members) if push_group else store.list_group_players(group_id)
        closed = store.list_play_sessions_in_window(start, end, steam_ids=sids)
        active = store.list_active_sessions()
        legacy = store.list_legacy_daily_in_window(start_day, end_day, steam_ids=sids)
    rows = aggregate_playtime_window(
        closed, active, legacy, start_day=start_day, end_day=end_day, now_ts=now, target_sids=sids, tz=tz,
    )
    return members, rows
