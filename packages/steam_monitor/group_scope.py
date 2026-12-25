"""Map AstrBot group sessions to monitor keys. Keep the original UMO for delivery."""

from __future__ import annotations

import re

_PRIVATE = {"friendmessage", "privatemessage", "directmessage", "private", "friend", "dm", "c2c", "usermessage"}
_GROUP = {"groupmessage", "group"}
_MEMBER_KEY = re.compile(r"([^:]+):[0-9]+_([0-9]+)")


def normalize_group_key(key: str) -> str:
    """Handle previously stored adapter:sender_group aliases, never strip the adapter."""
    key = str(key or "").strip()
    # Older clients persisted complete group UMOs as the key. Narrow this
    # conversion to group transports. A private peer is never a group alias.
    if group := notify_group(key):
        return group
    match = _MEMBER_KEY.fullmatch(key)
    return f"{match[1]}:{match[2]}" if match else key


def transport_group(umo: str) -> str:
    """Mirror Core's actual_group for QQ without depending on Core internals."""
    raw = str(umo or "").strip()
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return raw.removeprefix("group:")
    kind, session = parts[1].strip().lower(), parts[2].strip()
    if kind in _PRIVATE or kind.startswith(("friend", "private", "direct", "dm", "c2c")):
        return ""
    if kind in _GROUP:
        tail = session.rsplit("_", 1)[-1]
        return tail if tail.isdigit() else session
    return session


def derive_scoped_group_id(umo: str, group_id: str = "") -> str:
    """Prefer the host's group ID. Never interpret a private peer ID as a group."""
    gid = str(group_id or "").strip()
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) != 3:
        return normalize_group_key(gid)
    adapter, kind, session = (part.strip() for part in parts)
    kind = kind.lower()
    actual = transport_group(umo)
    if not actual:
        return ""
    if not adapter:
        return gid
    if kind in _GROUP:
        # Some event implementations also return the session tail from get_group_id().
        if not gid or gid in {session, f"{adapter}:{session}"}:
            gid = actual
    elif not gid and (kind == "roommessage" or any(tok in kind for tok in ("group", "guild", "channel"))):
        gid = session
    if not gid:
        return ""
    return f"{adapter}:{gid.removeprefix(adapter + ':')}"


def notify_group(umo: str) -> str:
    """An unscoped legacy group needs a matching group UMO as evidence of its adapter."""
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) != 3 or parts[1].lower() not in _GROUP:
        return ""
    return derive_scoped_group_id(umo)


def destination_matches(group_id: str, dest: str) -> bool:
    """Validate group destinations, keeping legacy unscoped transport IDs usable."""
    if not dest:
        return False
    if len(dest.split(":", 2)) != 3:
        return dest == group_id
    scoped = derive_scoped_group_id(dest)
    return bool(scoped and (scoped == group_id or (":" not in group_id and transport_group(dest) == group_id)))
