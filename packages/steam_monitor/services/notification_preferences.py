"""Apply member opt-outs to automatic deliveries only."""
from __future__ import annotations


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
