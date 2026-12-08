"""Pure parsing, formatting, and scoping helpers shared by Steam client, library, and poller services."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any

from ..defaults import STEAM_ID64_OFFSET
from ..models import PlayerStatus, SessionEvent
from .state_machine import end_game_tip, format_duration

_STEAM_ID3_RE = re.compile(r"^\[U:1:(\d+)\]$", re.IGNORECASE)
_STEAM_ID2_RE = re.compile(r"^STEAM_[01]:([01]):(\d+)$", re.IGNORECASE)
_STEAM_INVITE_ALPHABET = "bcdfghjkmnpqrtvw"
_STEAM_INVITE_MAP = {ch: f"{idx:x}" for idx, ch in enumerate(_STEAM_INVITE_ALPHABET)}
_VANITY_HANDLE_RE = re.compile(r"[A-Za-z0-9_-]{2,64}")

_TAG_RE = re.compile(r"<[^>]+>")
_BBCODE_RE = re.compile(r"\[/?[a-zA-Z0-9_=*\"':/.+-]+\]")
_WS_RE = re.compile(r"\s+")
_AT_QQ_RE = re.compile(r"\[CQ:at,qq=(\d+)\]|\[At:(\d+)\]|@[^\s()]*\((\d+)\)|@(\d{5,15})")

STEAM_STORE_COOKIES: dict[str, str] = {
    "birthtime": "0",
    "lastagecheckage": "1-0-1970",
    "mature_content": "1",
    "wants_mature_content": "1",
}

KNOWN_APP_ALIASES: dict[str, str] = {
    "cs": "730",
    "cs2": "730",
    "csgo": "730",
    "counter-strike": "730",
    "counter-strike 2": "730",
    "反恐精英": "730",
    "astral party": "2622000",
    "astral_party": "2622000",
    "吉星派对": "2622000",
    "星引擎": "2622000",
    "星引擎party": "2622000",
    "delta force": "2507950",
    "delta_force": "2507950",
    "三角洲行动": "2507950",
    "三角洲": "2507950",
    "slay the spire": "646570",
    "slay_the_spire": "646570",
    "杀戮尖塔": "646570",
    "杀戮尖塔1": "646570",
    "slay the spire 2": "2868840",
    "slay_the_spire_2": "2868840",
    "杀戮尖塔2": "2868840",
    "terraria": "105600",
    "泰拉瑞亚": "105600",
}

_PRIVATE_MSG_TYPES = frozenset(
    {"friendmessage", "privatemessage", "directmessage", "private", "friend", "dm", "c2c", "usermessage"}
)
_GROUP_MSG_TYPES = frozenset(
    {"groupmessage", "channelmessage", "guildmessage", "roommessage", "supergroupmessage", "group", "guild", "channel"}
)


def decode_steam_invite_code(code: str) -> str | None:
    cleaned = str(code or "").strip().lower().replace("-", "")
    if not cleaned or len(cleaned) > 10 or any(ch not in _STEAM_INVITE_MAP for ch in cleaned):
        return None
    try:
        account_id = int("".join(_STEAM_INVITE_MAP[ch] for ch in cleaned), 16)
    except ValueError:
        return None
    if account_id <= 0:
        return None
    sid = str(account_id + STEAM_ID64_OFFSET)
    return sid if len(sid) == 17 else None


def parse_steam_input_local(raw: str) -> tuple[str | None, str | None]:
    """Parse SteamID64/SteamID2/SteamID3/FriendCode/URL locally.

    Returns ``(steam_id64, vanity_name)`` where at most one element is non-None.
    """
    s = str(raw or "").strip()
    if not s:
        return None, None
    if s.isdigit() and len(s) == 17:
        return (s if (s.startswith("7656119") and int(s) > STEAM_ID64_OFFSET) else None), None
    if m3 := _STEAM_ID3_RE.match(s):
        sid = str(int(m3.group(1)) + STEAM_ID64_OFFSET)
        return (sid if len(sid) == 17 else None), None
    if m2 := _STEAM_ID2_RE.match(s):
        sid = str(int(m2.group(2)) * 2 + int(m2.group(1)) + STEAM_ID64_OFFSET)
        return (sid if len(sid) == 17 else None), None
    low = s.lower()
    if "steamcommunity.com" in low or "s.team/p/" in low:
        path = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        segs = [p for p in path.split("/") if p]
        for idx in range(len(segs) - 1):
            head, val = segs[idx].lower(), segs[idx + 1]
            if head == "p" and "s.team" in low:
                return decode_steam_invite_code(val), None
            if head == "profiles" and val.isdigit() and len(val) == 17 and val.startswith("7656119"):
                return val, None
            if head == "id" and val:
                return None, val
        return None, None
    if s.isdigit() and 6 <= len(s) <= 10:
        sid = str(int(s) + STEAM_ID64_OFFSET)
        return (sid if len(sid) == 17 else None), None
    if _VANITY_HANDLE_RE.fullmatch(s) and not s.isdigit():
        return None, s
    return None, None


def parse_player_summary(raw: dict[str, Any]) -> PlayerStatus:
    sid = str(raw.get("steamid") or "").strip()
    gid_raw = raw.get("gameid")
    gid = str(gid_raw).strip() if gid_raw is not None and str(gid_raw).strip() not in ("", "0") else None
    gname = str(raw.get("gameextrainfo") or "").strip() or None
    try:
        pstate = int(raw.get("personastate", 0) or 0)
    except (TypeError, ValueError):
        pstate = 0
    try:
        vis = int(raw.get("communityvisibilitystate", 1) or 1)
    except (TypeError, ValueError):
        vis = 1
    last_logoff = raw.get("lastlogoff")
    return PlayerStatus(
        steam_id=sid,
        persona_name=str(raw.get("personaname") or sid),
        personastate=pstate,
        game_id=gid,
        game_name=gname,
        avatar_url=str(raw.get("avatarfull") or raw.get("avatar") or ""),
        profile_url=str(raw.get("profileurl") or f"https://steamcommunity.com/profiles/{sid}/"),
        last_logoff=int(last_logoff) if isinstance(last_logoff, (int, float)) else None,
        visibility=vis,
    )


def clean_store_text(raw: str, max_len: int = 500) -> str:
    txt = html.unescape(str(raw or ""))
    txt = _TAG_RE.sub(" ", txt)
    txt = _BBCODE_RE.sub(" ", txt)
    txt = _WS_RE.sub(" ", txt).strip()
    if max_len > 0 and len(txt) > max_len:
        return txt[: max_len - 1].rstrip() + "…"
    return txt


def extract_qq_hint(raw: str) -> str:
    text = str(raw or "").strip()
    if text.isdigit() and 5 <= len(text) <= 15:
        return text
    if m := _AT_QQ_RE.search(text):
        for grp in m.groups():
            if grp:
                return grp
    return ""


def fmt_store_price(minor_units: Any, currency: str) -> str:
    try:
        val = int(minor_units) / 100.0
    except (TypeError, ValueError):
        return ""
    sym = {"CNY": "¥", "USD": "$", "HKD": "HK$", "TWD": "NT$", "JPY": "¥", "EUR": "€"}.get(
        currency.upper(), f"{currency.upper()} "
    )
    return f"{sym}{val:.2f}" if currency.upper() != "JPY" else f"{sym}{int(round(val))}"


def fmt_utc_date(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def resolve_notify_dest(notify_session: str, group_id: str) -> str:
    ns = str(notify_session or "").strip()
    if ns:
        return ns
    gid = str(group_id or "").strip()
    if not gid:
        return ""
    if ":" in gid and len(gid.split(":")) == 2:
        adapter, bare = gid.split(":", 1)
        if adapter.strip() and bare.strip():
            return f"{adapter.strip()}:GroupMessage:{bare.strip()}"
    return gid


def derive_scoped_group_id(umo: str, group_id: str = "") -> str:
    """Derive adapter-scoped group key (e.g. ``adapter:123456``) matching live v1 DB.

    Returns ``""`` for private/direct message UMOs such as ``bot1:FriendMessage:100555``.
    """
    raw_umo = str(umo or "").strip()
    raw_gid = str(group_id or "").strip()
    if raw_umo:
        parts = raw_umo.split(":", 2)
        if len(parts) == 3:
            adapter = parts[0].strip()
            msg_type = parts[1].strip().lower()
            sess_id = parts[2].strip()
            if msg_type in _PRIVATE_MSG_TYPES:
                return ""
            if msg_type in _GROUP_MSG_TYPES or "group" in msg_type or "guild" in msg_type or "channel" in msg_type:
                if adapter and sess_id:
                    return f"{adapter}:{sess_id}"
                return raw_gid
            if raw_gid:
                return f"{adapter}:{raw_gid}" if adapter and ":" not in raw_gid else raw_gid
            return ""
    return raw_gid


def format_session_event_text(ev: SessionEvent, player_name: str) -> str:
    if ev.kind == "started":
        return f"🎮 {player_name} 开始游玩《{ev.game_name}》！"
    if ev.kind == "closed":
        dur_str, tip = format_duration(ev.duration_sec), end_game_tip(ev.duration_sec / 60.0)
        return f"🏁 {player_name} 结束了《{ev.game_name}》，本次游玩 {dur_str}。{tip}"
    return f"🔄 {player_name} 的《{ev.game_name}》状态已恢复（网络波动合并）。"
