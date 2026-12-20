"""Context normalizers and plain-text fallback builders for Steam Monitor HTML cards."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from ..defaults import PERSONA_STATE_LABELS, STEAM_CDN_APP_ASSETS
from .state_machine import end_game_tip

_RANK_PALETTE = (
    "#66c0f4",
    "#90ba3c",
    "#f5a623",
    "#b388ff",
    "#ff6b8b",
    "#26c6da",
    "#ffd54f",
    "#7cb342",
)


def sanitize_http_url(val: Any) -> str:
    """Allow only http:// and https:// URLs with a host and no control chars; return '' otherwise."""
    text = str(val or "").strip()
    if not text:
        return ""
    if any(ord(ch) < 32 or ch in ("\r", "\n") for ch in text):
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return text


def steam_header_url(appid: str | int | None) -> str:
    """Return official Steam CDN header cover URL for an appid, or empty string."""
    aid = str(appid or "").strip()
    if not aid or not aid.isdigit():
        return ""
    return f"{STEAM_CDN_APP_ASSETS}/{aid}/header.jpg"


def _initial_char(name: str) -> str:
    text = (name or "").strip()
    return text[0].upper() if text else "S"


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int | None = None) -> int | None:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _format_duration_cn(
    *,
    seconds: float | None = None,
    minutes: float | None = None,
    hours: float | None = None,
    short: bool = False,
) -> str:
    if seconds is None:
        if minutes is not None:
            seconds = float(minutes) * 60.0
        elif hours is not None:
            seconds = float(hours) * 3600.0
        else:
            seconds = 0.0
    total_sec = max(0.0, float(seconds))
    total_min = total_sec / 60.0
    if total_sec < 60.0:
        if total_sec <= 0:
            return "0分钟" if not short else "0m"
        return "<1分钟" if not short else "<1m"
    if total_min < 60.0:
        m = max(1, round(total_min))
        return f"{m}分钟" if not short else f"{m}m"
    hrs = int(total_min // 60)
    rem_min = round(total_min - hrs * 60)
    if rem_min == 60:
        hrs += 1
        rem_min = 0
    if short:
        return f"{hrs}h {rem_min}m" if rem_min > 0 else f"{hrs}h"
    return f"{hrs}小时{rem_min}分" if rem_min > 0 else f"{hrs}小时"


def _format_hours_compact(hours: float) -> str:
    h = max(0.0, float(hours))
    if h >= 100:
        return f"{h:.0f} 小时"
    if h >= 1:
        return f"{h:.1f} 小时"
    mins = round(h * 60)
    if mins <= 0 and h > 0:
        return "<1 分钟"
    return f"{mins} 分钟"


def _format_timestamp(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, (int, float)):
        if val <= 0:
            return ""
        try:
            return datetime.fromtimestamp(float(val)).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return ""
    return str(val).strip()


def _format_last_logoff(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, str):
        return val.strip()
    try:
        ts = float(val)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    diff = max(0.0, time.time() - ts)
    if diff < 60:
        return "刚刚离线"
    if diff < 3600:
        return f"{int(diff // 60)} 分钟前离线"
    if diff < 86400:
        return f"{int(diff // 3600)} 小时前离线"
    if diff < 86400 * 30:
        return f"{int(diff // 86400)} 天前离线"
    return f"上次在线 {datetime.fromtimestamp(ts).strftime('%Y-%m-%d')}"


def prepare_game_start(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    player_name = str(data.get("player_name") or data.get("name") or "未知玩家")
    appid = str(data.get("appid") or data.get("game_id") or data.get("gameid") or "").strip()
    game_name = str(data.get("game_name") or data.get("game_name_zh") or data.get("game_name_en") or "未知游戏")
    game_name_en = str(data.get("game_name_en") or "").strip()
    cover_url = sanitize_http_url(data.get("cover_url") or data.get("header_url")) or steam_header_url(appid)

    online_count = _to_int(data.get("online_count"))
    online_count_text = f"{online_count:,} 人当前在线" if online_count is not None and online_count >= 0 else ""
    timestamp = _format_timestamp(data.get("timestamp") or data.get("started_at"))
    status_badge = str(data.get("status_badge") or "正在游玩").strip() or "正在游玩"
    switch_note = str(data.get("switch_note") or "").strip()

    ctx = {
        "page_title": f"{player_name} {status_badge} {game_name}",
        "card_width": 680,
        "player_name": player_name,
        "player_initial": _initial_char(player_name),
        "avatar_url": sanitize_http_url(data.get("avatar_url")),
        "avatar_frame_url": sanitize_http_url(data.get("avatar_frame_url")),
        "game_name": game_name,
        "game_name_en": game_name_en,
        "appid": appid,
        "cover_url": cover_url,
        "online_count": online_count,
        "online_count_text": online_count_text,
        "timestamp": timestamp,
        "steam_id": str(data.get("steam_id") or data.get("steamid") or "").strip(),
        "group_name": str(data.get("group_name") or "").strip(),
        "status_badge": status_badge,
        "switch_note": switch_note,
    }

    title_part = f"《{game_name}》" + (f" ({game_name_en})" if game_name_en and game_name_en != game_name else "")
    lines = [f"🎮 {player_name} {status_badge} {title_part}"]
    if switch_note:
        lines.append(switch_note)
    meta_bits = [b for b in (online_count_text, timestamp) if b]
    if meta_bits:
        lines.append(" | ".join(meta_bits))
    return ctx, "\n".join(lines)


def prepare_game_end(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    player_name = str(data.get("player_name") or data.get("name") or "未知玩家")
    appid = str(data.get("appid") or data.get("game_id") or data.get("gameid") or "").strip()
    game_name = str(data.get("game_name") or data.get("game_name_zh") or data.get("game_name_en") or "未知游戏")
    game_name_en = str(data.get("game_name_en") or "").strip()
    cover_url = sanitize_http_url(data.get("cover_url") or data.get("header_url")) or steam_header_url(appid)

    duration_sec = data.get("duration_sec")
    duration_min = data.get("duration_min")
    if duration_sec is not None:
        dur_min_val = _to_float(duration_sec) / 60.0
    elif duration_min is not None:
        dur_min_val = _to_float(duration_min)
    else:
        dur_min_val = 0.0

    duration_text = str(data.get("duration_text") or "").strip() or _format_duration_cn(
        seconds=_to_float(duration_sec) if duration_sec is not None else None,
        minutes=_to_float(duration_min) if duration_min is not None else None,
    )
    timestamp = _format_timestamp(data.get("ended_at") or data.get("timestamp"))
    tip = str(data.get("tip") or "").strip() or end_game_tip(dur_min_val)

    ctx = {
        "page_title": f"{player_name} 结束了游玩 {game_name}",
        "card_width": 680,
        "player_name": player_name,
        "player_initial": _initial_char(player_name),
        "avatar_url": sanitize_http_url(data.get("avatar_url")),
        "avatar_frame_url": sanitize_http_url(data.get("avatar_frame_url")),
        "game_name": game_name,
        "game_name_en": game_name_en,
        "appid": appid,
        "cover_url": cover_url,
        "duration_text": duration_text,
        "timestamp": timestamp,
        "tip": tip,
        "group_name": str(data.get("group_name") or "").strip(),
    }

    lines = [f"🏁 {player_name} 结束了《{game_name}》的游玩"]
    meta = f"⏱ 本次时长：{duration_text}" + (f" | 结束时间：{timestamp}" if timestamp else "")
    lines.append(meta)
    if tip:
        lines.append(f"💬 {tip}")
    return ctx, "\n".join(lines)


def prepare_achievement(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    player_name = str(data.get("player_name") or data.get("name") or "未知玩家")
    appid = str(data.get("appid") or data.get("game_id") or data.get("gameid") or "").strip()
    game_name = str(data.get("game_name") or "未知游戏")
    cover_url = sanitize_http_url(data.get("cover_url") or data.get("header_url")) or steam_header_url(appid)
    timestamp = _format_timestamp(data.get("timestamp"))

    norm_achs: list[dict[str, Any]] = []
    for item in data.get("achievements") or []:
        if not isinstance(item, dict):
            continue
        display_name = str(item.get("display_name") or item.get("name") or item.get("apiname") or "未知成就")
        description = str(item.get("description") or "").strip()
        icon = sanitize_http_url(item.get("icon") or item.get("icon_url"))
        raw_pct = item.get("percent") if item.get("percent") is not None else item.get("global_percent")
        pct = _to_float(raw_pct, -1.0) if raw_pct is not None else None
        if pct is not None and pct < 0:
            pct = None
        is_rare = pct is not None and pct < 10.0
        norm_achs.append(
            {
                "display_name": display_name,
                "description": description,
                "icon": icon,
                "percent": pct,
                "percent_text": f"{pct:.1f}%" if pct is not None else "",
                "is_rare": is_rare,
            }
        )

    ctx = {
        "page_title": f"{player_name} 解锁了 {game_name} 成就",
        "card_width": 720,
        "player_name": player_name,
        "player_initial": _initial_char(player_name),
        "avatar_url": sanitize_http_url(data.get("avatar_url")),
        "avatar_frame_url": sanitize_http_url(data.get("avatar_frame_url")),
        "game_name": game_name,
        "appid": appid,
        "cover_url": cover_url,
        "timestamp": timestamp,
        "achievements": norm_achs,
    }

    lines = [f"🏆 {player_name} 在《{game_name}》解锁了 {len(norm_achs)} 项新成就："]
    for ach in norm_achs:
        rare_tag = (
            f" [★稀有 {ach['percent_text']}]"
            if ach["is_rare"]
            else (f" [全球 {ach['percent_text']}]" if ach["percent_text"] else "")
        )
        line = f"• {ach['display_name']}{rare_tag}"
        if ach["description"]:
            line += f" — {ach['description']}"
        lines.append(line)
    return ctx, "\n".join(lines)


def prepare_player_list(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    raw_players = data.get("players")
    if raw_players is None and isinstance(data.get("player"), dict):
        raw_players = [data["player"]]
    raw_players = raw_players or []

    is_single = bool(data.get("is_single", False))
    if not is_single and data.get("mode") == "single" and len(raw_players) == 1:
        is_single = True

    ingame_players: list[dict[str, Any]] = []
    online_players: list[dict[str, Any]] = []
    offline_players: list[dict[str, Any]] = []
    unknown_players: list[dict[str, Any]] = []

    for item in raw_players:
        if not isinstance(item, dict):
            continue
        pname = str(item.get("player_name") or item.get("name") or item.get("steam_id") or "未知玩家")
        sid = str(item.get("steam_id") or item.get("steamid") or "").strip()
        game_name = str(item.get("game_name") or item.get("gameextrainfo") or "").strip()
        game_id = str(item.get("game_id") or item.get("appid") or item.get("gameid") or "").strip()
        cover_url = sanitize_http_url(item.get("cover_url")) or steam_header_url(game_id)

        raw_status = str(item.get("status") or "").strip().lower()
        pstate = _to_int(item.get("personastate"))

        if game_name or raw_status in ("in_game", "ingame", "playing"):
            bucket, dot_class, default_status_text = "ingame", "ingame", "游戏中"
        elif raw_status in ("online", "away", "busy", "snooze", "looking_to_trade", "looking_to_play"):
            bucket = "online"
            dot_class = "away" if raw_status in ("away", "busy", "snooze") else "online"
            default_status_text = {
                "online": "在线",
                "away": "离开",
                "busy": "忙碌",
                "snooze": "打盹",
                "looking_to_trade": "想交易",
                "looking_to_play": "想玩游戏",
            }.get(raw_status, "在线")
        elif raw_status == "unknown":
            bucket, dot_class, default_status_text = "unknown", "offline", "状态未知"
        elif raw_status == "offline":
            bucket, dot_class, default_status_text = "offline", "offline", "离线"
        elif pstate is not None and pstate > 0:
            bucket = "online"
            dot_class = "away" if pstate in (2, 3, 4) else "online"
            default_status_text = PERSONA_STATE_LABELS.get(pstate, "在线")
        else:
            bucket, dot_class, default_status_text = "offline", "offline", "离线"

        status_text = str(item.get("status_text") or "").strip() or default_status_text
        dur_text = str(item.get("duration_text") or "").strip()
        if not dur_text and bucket == "ingame":
            elapsed = item.get("duration_sec") if item.get("duration_sec") is not None else item.get("elapsed_sec")
            if elapsed is not None:
                dur_text = _format_duration_cn(seconds=_to_float(elapsed), short=False)

        last_logoff_text = str(item.get("last_logoff_text") or "").strip()
        if not last_logoff_text and item.get("last_logoff"):
            last_logoff_text = _format_last_logoff(item.get("last_logoff"))
        if not last_logoff_text and item.get("lastlogoff"):
            last_logoff_text = _format_last_logoff(item.get("lastlogoff"))

        norm = {
            "player_name": pname,
            "initial": _initial_char(pname),
            "steam_id": sid,
            "avatar_url": sanitize_http_url(item.get("avatar_url") or item.get("avatarfull")),
            "avatar_frame_url": sanitize_http_url(item.get("avatar_frame_url")),
            "bucket": bucket,
            "dot_class": dot_class,
            "status_text": status_text,
            "game_name": game_name or ("未知游戏" if bucket == "ingame" else ""),
            "game_id": game_id,
            "cover_url": cover_url,
            "duration_text": dur_text,
            "last_logoff_text": last_logoff_text,
            "group_label": str(item.get("group_label") or "").strip(),
        }
        if bucket == "ingame":
            ingame_players.append(norm)
        elif bucket == "online":
            online_players.append(norm)
        elif bucket == "unknown":
            unknown_players.append(norm)
        else:
            offline_players.append(norm)

    all_players = ingame_players + online_players + offline_players + unknown_players
    raw_total = _to_int(data.get("total_count"))
    total_count = max(len(all_players), raw_total) if raw_total is not None else len(all_players)
    truncated = bool(data.get("truncated")) or total_count > len(all_players)
    default_title = "Steam 玩家实时状态" if is_single else "Steam 玩家状态"
    title = str(data.get("title") or default_title)
    group_label = str(data.get("group_label") or "").strip()
    subtitle = str(data.get("subtitle") or "").strip()
    timestamp = _format_timestamp(data.get("updated_at") or data.get("timestamp"))

    ctx = {
        "page_title": title,
        "card_width": 680 if is_single else 760,
        "title": title,
        "subtitle": subtitle,
        "group_label": group_label,
        "is_single": is_single,
        "timestamp": timestamp,
        "ingame_players": ingame_players,
        "online_players": online_players,
        "offline_players": offline_players,
        "unknown_players": unknown_players,
        "all_players": all_players,
        "total_count": total_count,
        "truncated": truncated,
    }

    lines = [f"📋 {title}" + (f" [{group_label}]" if group_label else "")]
    if not all_players:
        lines.append("当前没有监控中的 Steam 玩家。")
    else:
        if ingame_players:
            lines.append(f"🟢 正在游玩 ({len(ingame_players)})：")
            for p in ingame_players:
                dur = f" ({p['duration_text']})" if p["duration_text"] else ""
                grp = f" [{p['group_label']}]" if p["group_label"] else ""
                lines.append(f"  • {p['player_name']}{grp} — 《{p['game_name']}》{dur}")
        if online_players:
            lines.append(f"🔵 在线/离开 ({len(online_players)})：")
            for p in online_players:
                grp = f" [{p['group_label']}]" if p["group_label"] else ""
                lines.append(f"  • {p['player_name']}{grp} ({p['status_text']})")
        if unknown_players:
            lines.append("状态未知：" + "、".join(p["player_name"] for p in unknown_players))
        if offline_players:
            lines.append(f"⚪ 离线 ({len(offline_players)})：")
            for p in offline_players:
                grp = f" [{p['group_label']}]" if p["group_label"] else ""
                lo = f" · {p['last_logoff_text']}" if p["last_logoff_text"] else ""
                lines.append(f"  • {p['player_name']}{grp}{lo}")
    return ctx, "\n".join(lines)


def prepare_rank(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    title = str(data.get("title") or "游戏时长排行榜")
    date_label = str(data.get("date_label") or "").strip()
    if not date_label:
        start_d, end_d = str(data.get("start_date") or "").strip(), str(data.get("end_date") or "").strip()
        if start_d and end_d and start_d != end_d:
            date_label = f"{start_d} ~ {end_d}"
        else:
            date_label = start_d or end_d

    group_label = str(data.get("group_label") or "").strip()
    timestamp = _format_timestamp(data.get("generated_at") or data.get("timestamp"))
    raw_entries = data.get("entries")
    if raw_entries is None:
        raw_entries = data.get("rankings") if data.get("rankings") is not None else data.get("players")
    raw_entries = raw_entries or []

    parsed_entries: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_entries, start=1):
        if not isinstance(item, dict):
            continue
        pname = str(item.get("player_name") or item.get("name") or item.get("steam_id") or item.get("sid") or f"玩家{idx}")
        norm_games: list[dict[str, Any]] = []
        for g in item.get("games") or []:
            if not isinstance(g, dict):
                continue
            if g.get("seconds") is not None:
                g_sec = _to_float(g.get("seconds"))
            elif g.get("minutes") is not None:
                g_sec = _to_float(g.get("minutes")) * 60.0
            elif g.get("hours") is not None:
                g_sec = _to_float(g.get("hours")) * 3600.0
            else:
                g_sec = 0.0
            g_sec_f = max(0.0, g_sec)
            g_id = str(g.get("gameid") or g.get("game_id") or g.get("appid") or "").strip()
            g_name = str(g.get("name") or g.get("game_name") or (f"App {g_id}" if g_id else "未知游戏"))
            norm_games.append(
                {
                    "gameid": g_id,
                    "name": g_name,
                    "seconds": g_sec_f,
                    "duration_text": _format_duration_cn(seconds=g_sec_f, short=True),
                }
            )
        norm_games.sort(key=lambda x: x["seconds"], reverse=True)

        if item.get("total_seconds") is not None:
            total_sec = max(0.0, _to_float(item.get("total_seconds")))
        elif item.get("total_minutes") is not None:
            total_sec = max(0.0, _to_float(item.get("total_minutes")) * 60.0)
        elif item.get("total_hours") is not None:
            total_sec = max(0.0, _to_float(item.get("total_hours")) * 3600.0)
        else:
            total_sec = sum(g["seconds"] for g in norm_games)

        top_game_id = str(item.get("top_game_id") or item.get("top_appid") or "").strip()
        top_game_name = str(item.get("top_game_name") or "").strip()
        if norm_games:
            top_game_id = top_game_id or norm_games[0]["gameid"]
            top_game_name = top_game_name or norm_games[0]["name"]
        top_cover_url = sanitize_http_url(item.get("top_cover_url") or item.get("cover_url")) or steam_header_url(top_game_id)

        parsed_entries.append(
            {
                "rank": _to_int(item.get("rank"), idx) or idx,
                "player_name": pname,
                "initial": _initial_char(pname),
                "steam_id": str(item.get("steam_id") or item.get("sid") or "").strip(),
                "avatar_url": sanitize_http_url(item.get("avatar_url")),
                "total_seconds": total_sec,
                "total_hours": total_sec / 3600.0,
                "total_duration_text": _format_duration_cn(seconds=total_sec),
                "top_game_id": top_game_id,
                "top_game_name": top_game_name,
                "top_cover_url": top_cover_url,
                "games": norm_games,
            }
        )

    max_seconds = max((e["total_seconds"] for e in parsed_entries), default=0.0)
    for entry in parsed_entries:
        total_sec = entry["total_seconds"]
        ratio_pct = max(0.0, min(100.0, (total_sec / max_seconds * 100.0) if max_seconds > 0 else 0.0))
        entry["ratio_pct"] = ratio_pct
        entry["ratio_pct_text"] = f"{round(ratio_pct)}%"

        games = entry["games"]
        games_sum = sum(g["seconds"] for g in games)
        denom = games_sum if games_sum > 0 else total_sec
        segments: list[dict[str, Any]] = []
        for g_idx, g in enumerate(games):
            color = _RANK_PALETTE[g_idx % len(_RANK_PALETTE)]
            share = max(0.0, min(1.0, (g["seconds"] / denom) if denom > 0 else 0.0))
            g["color"] = color
            g["share_pct_text"] = f"{round(share * 100)}%"
            bar_w = max(0.0, ratio_pct * share)
            if bar_w > 0:
                segments.append({"color": color, "bar_width_pct": bar_w})
        if not segments and ratio_pct > 0:
            segments.append({"color": _RANK_PALETTE[0], "bar_width_pct": ratio_pct})

        seg_total = sum(s["bar_width_pct"] for s in segments)
        if seg_total > 100.0:
            scale = 100.0 / seg_total
            for s in segments:
                s["bar_width_pct"] = round(s["bar_width_pct"] * scale, 2)
        else:
            for s in segments:
                s["bar_width_pct"] = round(s["bar_width_pct"], 2)
        entry["segments"] = segments

    player_count = _to_int(data.get("player_count"))
    if player_count is None:
        player_count = len(parsed_entries)
    if data.get("total_hours") is not None:
        total_hours = max(0.0, _to_float(data.get("total_hours")))
    elif data.get("total_seconds") is not None:
        total_hours = max(0.0, _to_float(data.get("total_seconds")) / 3600.0)
    else:
        total_hours = sum(e["total_seconds"] for e in parsed_entries) / 3600.0
    total_hours_text = _format_hours_compact(total_hours)

    ctx = {
        "page_title": f"{title} ({date_label})" if date_label else title,
        "card_width": 800,
        "title": title,
        "date_label": date_label or "统计周期未知",
        "group_label": group_label,
        "player_count": player_count,
        "total_hours": total_hours,
        "total_hours_text": total_hours_text,
        "entries": parsed_entries,
        "timestamp": timestamp,
    }

    head = f"🏆 {title}" + (f" ({date_label})" if date_label else "") + (f" [{group_label}]" if group_label else "")
    lines = [head, f"共 {player_count} 人上榜 · 累计 {total_hours_text}"]
    if not parsed_entries:
        lines.append("该周期内暂无游玩记录。")
    else:
        for e in parsed_entries:
            top_str = f" | 主玩: {e['top_game_name']}" if e["top_game_name"] else ""
            lines.append(f"#{e['rank']} {e['player_name']} — {e['total_duration_text']} ({e['ratio_pct_text']}){top_str}")
    return ctx, "\n".join(lines)


TEMPLATE_PREPARERS: dict[str, Callable[[dict[str, Any]], tuple[dict[str, Any], str]]] = {
    "game_start.html": prepare_game_start,
    "game_end.html": prepare_game_end,
    "achievement.html": prepare_achievement,
    "player_list.html": prepare_player_list,
    "rank.html": prepare_rank,
}
