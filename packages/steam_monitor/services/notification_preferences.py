"""Apply member opt-outs to automatic deliveries only."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..group_scope import destination_matches
from ..models import GroupSettings
from ..store import SteamStore
from ..store.subscriptions import Subscription, Tickets
from .steam_parsers import resolve_notify_dest


def notification_enabled(config: dict[str, Any], kind: str) -> bool:
    if not config.get("enabled", True):
        return False
    if not config.get("notify_send_image", True) and not config.get("notify_send_text", True):
        return False
    if kind == "switch":
        return bool(config.get("enable_game_start_notify", True) and config.get("enable_game_end_notify", True))
    flag, default = {
        "started": ("enable_game_start_notify", True),
        "closed": ("enable_game_end_notify", True),
        "fluctuation": ("enable_network_fluctuation_notify", False),
        "achievement": ("enable_achievement_poll", False),
        "rank": ("enabled", True),
    }[kind]
    return bool(config.get(flag, default))


@dataclass(frozen=True)
class PlayerTarget:
    group_id: str
    dest: str
    member: str
    links: frozenset[Subscription]


def player_targets(store: SteamStore, sid: str, *, require_achievement: bool = False) -> list[PlayerTarget]:
    """Snapshot the person and the specific subscription before rendering."""
    with store.read_snapshot():
        links = store.poll_subscriptions(sid).get(sid, set())
        binding = store.get_binding(sid)
        member = binding.qq_id if binding else ""
        result = []
        for group in store.list_notify_targets_for_player(sid, require_achievement=require_achievement):
            dest = resolve_notify_dest(group.notify_session, group.group_id)
            if destination_matches(group.group_id, dest) and (not member or allowed(dest, member)):
                active = frozenset(link for link in links if link[0] == group.group_id)
                if active:
                    result.append(PlayerTarget(group.group_id, dest, member, active))
        return result


def rank_members(store: SteamStore, group: GroupSettings) -> Tickets:
    tickets = store.poll_subscriptions()
    if group.rank_push_global:
        return tickets
    result = {}
    for sid, links in tickets.items():
        members = {link for link in links if link[0] == group.group_id and link[3] == "member"}
        if members:
            result[sid] = members
    return result


def rank_target_current(
    store: SteamStore, target: GroupSettings, dest: str, ranked: list[dict[str, Any]], original: Tickets,
) -> bool:
    if not destination_matches(target.group_id, dest):
        return False
    current = store.get_group_settings(target.group_id)
    if current.group_id != target.group_id or current.monitor_epoch != target.monitor_epoch:
        return False
    if not current.monitor_enabled or not current.rank_push_enabled or current.rank_push_global != target.rank_push_global:
        return False
    if resolve_notify_dest(current.notify_session, current.group_id) != dest:
        return False
    members = rank_members(store, current)
    for row in ranked:
        sid = row["steam_id"]
        if original[sid].isdisjoint(members.get(sid, ())):
            return False
    return len(eligible_ranking(store, dest, ranked)) == len(ranked)


def allowed(dest, member):
    try:
        from chat_dynamics.sdk.member_preferences import get_preferences
    except ModuleNotFoundError as exc:
        if exc.name != "chat_dynamics.sdk.member_preferences":
            raise
        return True
    member = str(member).strip()
    scopes = {dest}
    parts = dest.split(":")
    if len(parts) == 3 and parts[0] and parts[1].lower() == "groupmessage":
        # Some AstrBot rooms use sender_group, whereas Steam stores adapter:group.
        gid = parts[2].rsplit("_", 1)[-1]
        if gid.isascii() and gid.isdigit() and member.isascii() and member.isdigit():
            scopes.update({f"{parts[0]}:GroupMessage:{gid}", f"{parts[0]}:GroupMessage:{member}_{gid}"})
    return all(get_preferences(umo, member).get("steam", True) is True for umo in scopes)


def eligible_ranking(store, dest, rows):
    visible = []
    for row in rows:
        binding = store.get_binding(row["steam_id"])
        if not binding or not binding.qq_id or allowed(dest, binding.qq_id):
            visible.append(row)
    return visible
