"""Select binding metadata only within the caller's group or for the sender in DM."""

from __future__ import annotations

import asyncio

from ..models import PlayerBinding
from ..store import SteamStore

SELF = {"me", "self", "我", "自己", "本人"}


async def member_binding(
    store: SteamStore, group_id: str, sender_id: str, qq_id: str,
) -> tuple[PlayerBinding | None, str]:
    if not qq_id or (not group_id and qq_id != sender_id):
        return None, ""
    matches = await asyncio.to_thread(store.bindings_by_qq, qq_id, group_id=group_id)
    if len(matches) > 1:
        return None, "当前范围内该成员绑定了多个 Steam 账号，请指定 SteamID64。"
    return (matches[0] if matches else None), ""


def visible_binding(store: SteamStore, group_id: str, sender_id: str, steam_id: str) -> PlayerBinding | None:
    """An explicit Steam ID permits a public lookup, not another group's nickname."""
    if group_id and steam_id not in store.list_group_players(group_id):
        return None
    binding = store.get_binding(steam_id)
    if group_id or (binding and sender_id and sender_id == binding.qq_id):
        return binding
    return None
