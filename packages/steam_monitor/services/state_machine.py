"""Pure deterministic session state machine, playtime aggregation, and formatting helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from typing import Any

from ..models import ActiveSession, SessionEvent

_EMPTY_GAME_IDS = frozenset({"", "0"})


def normalize_game_id(game_id: Any) -> str | None:
    if game_id is None:
        return None
    text = str(game_id).strip()
    return None if text in _EMPTY_GAME_IDS else text


def _build_closed_event(
    session: ActiveSession,
    *,
    ended_at: float,
    player_name: str = "",
    avatar_url: str = "",
    stale: bool = False,
) -> SessionEvent:
    eff_end = float(ended_at)
    return SessionEvent(
        kind="closed",
        steam_id=session.steam_id,
        game_id=session.game_id,
        game_name=session.game_name,
        started_at=float(session.started_at),
        ended_at=eff_end,
        duration_sec=max(0.0, eff_end - float(session.started_at)),
        player_name=player_name or session.player_name,
        avatar_url=avatar_url or session.avatar_url,
        stale=stale,
    )


def _open_session(
    *,
    steam_id: str,
    game_id: str,
    game_name: str,
    now: float,
    player_name: str,
    avatar_url: str,
    stale: bool = False,
) -> tuple[ActiveSession, SessionEvent]:
    now_f = float(now)
    resolved = str(game_name or "").strip() or game_id
    opened = ActiveSession(
        steam_id=steam_id,
        game_id=game_id,
        game_name=resolved,
        started_at=now_f,
        state="playing",
        exited_at=None,
        exit_deadline=None,
        last_seen_at=now_f,
        consecutive_failures=0,
        player_name=player_name,
        avatar_url=avatar_url,
    )
    event = SessionEvent(
        kind="started",
        steam_id=steam_id,
        game_id=game_id,
        game_name=resolved,
        started_at=now_f,
        ended_at=None,
        duration_sec=0.0,
        player_name=player_name,
        avatar_url=avatar_url,
        stale=stale,
    )
    return opened, event


def apply_poll_observation(
    session: ActiveSession | None,
    observed_game_id: str | int | None,
    *,
    now: float,
    steam_id: str,
    game_name: str = "",
    player_name: str = "",
    avatar_url: str = "",
    api_ok: bool = True,
    debounce_seconds: int = 180,
    max_stale_gap: float = 0.0,
) -> tuple[ActiveSession | None, list[SessionEvent]]:
    """Advance player session state deterministically from one poll observation.

    When ``api_ok=False``, freeze state completely (increment ``consecutive_failures``)
    and emit no events so transient Steam API outages never trigger false exits.
    """
    if not api_ok:
        if session is None:
            return None, []
        return replace(session, consecutive_failures=int(session.consecutive_failures) + 1), []

    now_f = float(now)
    debounce = max(0, int(debounce_seconds))
    sid = str(steam_id or (session.steam_id if session is not None else "")).strip()
    current_gid = normalize_game_id(observed_game_id)
    p_name = str(player_name or "") or (session.player_name if session is not None else "")
    a_url = str(avatar_url or "") or (session.avatar_url if session is not None else "")
    g_name = str(game_name or "").strip()

    if session is None:
        if current_gid is None:
            return None, []
        opened, ev = _open_session(
            steam_id=sid, game_id=current_gid, game_name=g_name, now=now_f, player_name=p_name, avatar_url=a_url
        )
        return opened, [ev]

    # Guard against inflated playtime across long bot downtime/restarts
    if (
        max_stale_gap > 0.0
        and session.last_seen_at > 0.0
        and (now_f - float(session.last_seen_at)) > float(max_stale_gap)
    ):
        stale_end = max(float(session.started_at), float(session.exited_at or session.last_seen_at))
        closed = _build_closed_event(
            session, ended_at=stale_end, player_name=p_name, avatar_url=a_url, stale=True
        )
        if current_gid is None:
            return None, [closed]
        opened, started = _open_session(
            steam_id=sid,
            game_id=current_gid,
            game_name=g_name,
            now=now_f,
            player_name=p_name,
            avatar_url=a_url,
            stale=(current_gid == session.game_id),
        )
        return opened, [closed, started]

    if session.state == "playing":
        if current_gid == session.game_id:
            return (
                replace(
                    session,
                    game_name=g_name or session.game_name,
                    last_seen_at=now_f,
                    consecutive_failures=0,
                    player_name=p_name,
                    avatar_url=a_url,
                ),
                [],
            )
        if current_gid is None:
            if debounce <= 0:
                return None, [_build_closed_event(session, ended_at=now_f, player_name=p_name, avatar_url=a_url)]
            return (
                replace(
                    session,
                    state="confirming_exit",
                    exited_at=now_f,
                    exit_deadline=now_f + float(debounce),
                    last_seen_at=now_f,
                    consecutive_failures=0,
                    player_name=p_name,
                    avatar_url=a_url,
                ),
                [],
            )
        closed = _build_closed_event(session, ended_at=now_f, player_name=p_name, avatar_url=a_url)
        opened, started = _open_session(
            steam_id=sid, game_id=current_gid, game_name=g_name, now=now_f, player_name=p_name, avatar_url=a_url
        )
        return opened, [closed, started]

    # confirming_exit
    deadline = float(session.exit_deadline) if session.exit_deadline is not None else now_f
    if session.consecutive_failures:
        # Only confirmed observations can advance the exit debounce.
        deadline += max(0.0, now_f - session.last_seen_at)
    eff_end = float(session.exited_at) if session.exited_at is not None else now_f

    if current_gid == session.game_id:
        if now_f <= deadline:
            resumed = replace(
                session,
                state="playing",
                game_name=g_name or session.game_name,
                exited_at=None,
                exit_deadline=None,
                last_seen_at=now_f,
                consecutive_failures=0,
                player_name=p_name,
                avatar_url=a_url,
            )
            fluct = SessionEvent(
                kind="fluctuation",
                steam_id=resumed.steam_id,
                game_id=resumed.game_id,
                game_name=resumed.game_name,
                started_at=float(resumed.started_at),
                ended_at=None,
                duration_sec=max(0.0, now_f - float(resumed.started_at)),
                player_name=p_name,
                avatar_url=a_url,
            )
            return resumed, [fluct]
        closed = _build_closed_event(session, ended_at=eff_end, player_name=p_name, avatar_url=a_url)
        opened, started = _open_session(
            steam_id=sid, game_id=current_gid, game_name=g_name, now=now_f, player_name=p_name, avatar_url=a_url
        )
        return opened, [closed, started]

    if current_gid is None:
        if now_f >= deadline:
            return None, [_build_closed_event(session, ended_at=eff_end, player_name=p_name, avatar_url=a_url)]
        return (
            replace(
                session,
                exit_deadline=deadline,
                last_seen_at=now_f,
                consecutive_failures=0,
                player_name=p_name,
                avatar_url=a_url,
            ),
            [],
        )

    closed = _build_closed_event(session, ended_at=eff_end, player_name=p_name, avatar_url=a_url)
    opened, started = _open_session(
        steam_id=sid, game_id=current_gid, game_name=g_name, now=now_f, player_name=p_name, avatar_url=a_url
    )
    return opened, [closed, started]


def should_skip_game(filter_mode: str, filter_ids_raw: Any, game_id: str | None) -> bool:
    gid = normalize_game_id(game_id)
    if gid is None:
        return False
    mode = str(filter_mode or "全部游戏").strip().lower()
    if mode in ("", "全部游戏", "all", "none", "off"):
        return False
    if isinstance(filter_ids_raw, (list, tuple, set, frozenset)):
        tokens = {str(x).strip() for x in filter_ids_raw if str(x).strip()}
    else:
        norm = str(filter_ids_raw or "").replace("，", ",").replace(";", ",").replace("；", ",").replace("\n", ",")
        tokens = {part.strip() for part in norm.split(",") if part.strip()}
    if not tokens:
        return False
    if mode in ("白名单", "whitelist", "allowlist"):
        return gid not in tokens
    if mode in ("黑名单", "blacklist", "blocklist", "denylist"):
        return gid in tokens
    return False


def format_duration(seconds: float) -> str:
    total_sec = int(round(max(0.0, float(seconds or 0.0))))
    if total_sec < 60:
        return f"{total_sec}秒"
    total_min = total_sec // 60
    hours, mins = divmod(total_min, 60)
    if hours == 0:
        return f"{mins}分钟"
    if mins == 0:
        return f"{hours}小时"
    return f"{hours}小时{mins}分钟"


def end_game_tip(duration_min: float) -> str:
    mins = max(0.0, float(duration_min or 0.0))
    if mins < 5.0:
        return "浅尝辄止，热身刚刚结束！"
    if mins < 30.0:
        return "小玩一局，轻松惬意~"
    if mins < 90.0:
        return "恰到好处的游戏时光，记得喝口水休息一下！"
    if mins < 180.0:
        return "火力全开！玩了这么久，起来活动一下肩颈吧~"
    if mins < 360.0:
        return "资深肝帝认证！快去歇歇眼睛，补充点能量吧！"
    return "传世级爆肝现场！赶紧好好休息！"


def _resolve_tz(tz: tzinfo | None) -> tzinfo:
    if tz is not None:
        return tz
    local_tz = datetime.now().astimezone().tzinfo
    assert local_tz is not None
    return local_tz


def natural_day_bounds(day_str: str, tz: tzinfo | None = None) -> tuple[float, float]:
    resolved_tz = _resolve_tz(tz)
    parsed = datetime.strptime(str(day_str).strip().replace("/", "-"), "%Y-%m-%d").date()
    next_day = parsed + timedelta(days=1)
    start_dt = datetime(parsed.year, parsed.month, parsed.day, 0, 0, 0, tzinfo=resolved_tz)
    end_dt = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=resolved_tz)
    try:
        start_ts = start_dt.timestamp()
    except (OSError, OverflowError, ValueError):
        start_ts = 0.0
    try:
        end_ts = end_dt.timestamp()
    except (OSError, OverflowError, ValueError):
        end_ts = 4102444800.0
    return start_ts, end_ts


def parse_rank_period(period: str, *, now_dt: datetime | None = None) -> tuple[str, str, str, str]:
    now_local = now_dt if now_dt is not None else datetime.now().astimezone()
    today = now_local.date()
    raw = str(period or "").strip().lower()
    if raw in ("", "today", "今日", "今天", "1", "1d"):
        day_s = today.strftime("%Y-%m-%d")
        return day_s, day_s, "今日", today.strftime("%Y/%m/%d")
    if raw in ("yesterday", "昨日", "昨天", "yd"):
        yday = today - timedelta(days=1)
        day_s = yday.strftime("%Y-%m-%d")
        return day_s, day_s, "昨日", yday.strftime("%Y/%m/%d")
    if raw in ("all", "全部", "总榜", "历史", "累计", "alltime", "all_time"):
        return "1970-01-01", "2099-12-31", "全部记录", "全部历史"
    if raw in ("week", "weekly", "周", "本周", "this_week", "thisweek"):
        start_date = today - timedelta(days=today.weekday())
        label = "本周"
    elif raw in ("近7天", "近7日", "7d", "7"):
        start_date = today - timedelta(days=6)
        label = "近7日"
    elif raw in ("month", "monthly", "月", "本月", "this_month", "thismonth"):
        start_date = today.replace(day=1)
        label = "本月"
    elif raw in ("近30天", "近30日", "30d", "30"):
        start_date = today - timedelta(days=29)
        label = "近30日"
    else:
        digits = raw.rstrip("d天日")
        if digits.isdigit():
            days = max(1, min(365, int(digits)))
            label = "今日" if days == 1 else f"近{days}日"
            start_date = today - timedelta(days=days - 1)
        else:
            day_s = today.strftime("%Y-%m-%d")
            return day_s, day_s, "今日", today.strftime("%Y/%m/%d")
    start_s, end_s = start_date.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")
    date_label = (
        today.strftime("%Y/%m/%d")
        if start_s == end_s
        else f"{start_date.strftime('%Y/%m/%d')} ~ {today.strftime('%Y/%m/%d')}"
    )
    return start_s, end_s, label, date_label


def aggregate_playtime_window(
    closed_sessions: Iterable[Mapping[str, Any]],
    active_sessions: Iterable[ActiveSession | Mapping[str, Any]],
    legacy_daily_rows: Iterable[Mapping[str, Any]],
    *,
    start_day: str,
    end_day: str,
    now_ts: float,
    target_sids: Iterable[str] | None = None,
    tz: tzinfo | None = None,
) -> list[dict[str, Any]]:
    """Aggregate exact playtime across ``[start_day, end_day]`` inclusive."""
    start_norm = str(start_day).strip().replace("/", "-")
    end_norm = str(end_day).strip().replace("/", "-")
    if end_norm < start_norm:
        return []
    resolved_tz = _resolve_tz(tz)
    window_start, _ = natural_day_bounds(start_norm, tz=resolved_tz)
    _, window_end = natural_day_bounds(end_norm, tz=resolved_tz)
    target_set = {str(s).strip() for s in target_sids if str(s).strip()} if target_sids is not None else None
    if target_set is not None and not target_set:
        return []

    per_player: dict[str, dict[str, dict[str, Any]]] = {}

    def _add(sid: str, gid: str, name: str, sec: float, order_ts: float) -> None:
        if sec <= 0.0 or not sid or not gid or (target_set is not None and sid not in target_set):
            return
        games = per_player.setdefault(sid, {})
        clean = str(name or "").strip() or gid
        entry = games.get(gid)
        if entry is None:
            games[gid] = {"seconds": float(sec), "name": clean, "latest_ts": float(order_ts)}
        else:
            entry["seconds"] += float(sec)
            if clean != gid and (entry["name"] == gid or order_ts >= entry["latest_ts"]):
                entry["name"] = clean
                entry["latest_ts"] = float(order_ts)

    for row in closed_sessions or ():
        sid = str(row.get("steam_id") or "").strip()
        gid = normalize_game_id(row.get("game_id"))
        if not sid or not gid:
            continue
        s_ts, e_ts = float(row.get("started_at") or 0.0), float(row.get("ended_at") or 0.0)
        ov_start, ov_end = max(s_ts, window_start), min(e_ts, window_end)
        if ov_end > ov_start:
            _add(sid, gid, str(row.get("game_name") or gid), ov_end - ov_start, e_ts)

    now_f = float(now_ts)
    for item in active_sessions or ():
        if isinstance(item, ActiveSession):
            sid, gid, gname, s_ts, state, exited_at = item.steam_id, normalize_game_id(item.game_id), item.game_name, item.started_at, item.state, item.exited_at
        else:
            sid = str(item.get("steam_id") or "").strip()
            gid = normalize_game_id(item.get("game_id"))
            gname = str(item.get("game_name") or "")
            s_ts = float(item.get("started_at") or 0.0)
            state = str(item.get("state") or "playing")
            exited_at = item.get("exited_at")
        if not sid or not gid:
            continue
        # A live session is only confirmed up to the most recent observation.
        seen = item.last_seen_at if isinstance(item, ActiveSession) else item.get("last_seen_at", now_f)
        upper = min(now_f, window_end, float(seen or s_ts))
        if state == "confirming_exit" and exited_at is not None:
            upper = min(float(exited_at), upper)
        ov_start = max(float(s_ts), window_start)
        if upper > ov_start:
            _add(sid, gid, gname or gid, upper - ov_start, upper)

    for row in legacy_daily_rows or ():
        day_norm = str(row.get("day_key") or "").strip().replace("/", "-")
        if not (start_norm <= day_norm <= end_norm):
            continue
        sid = str(row.get("steam_id") or "").strip()
        gid = normalize_game_id(row.get("game_id"))
        sec_f = float(row.get("seconds") or 0.0)
        if sid and gid and sec_f > 0.0:
            _add(sid, gid, str(row.get("game_name") or gid), sec_f, 0.0)

    results: list[dict[str, Any]] = []
    for sid, games_map in per_player.items():
        game_items = [
            {"game_id": gid, "name": info["name"], "seconds": float(info["seconds"]), "minutes": round(float(info["seconds"]) / 60.0, 1)}
            for gid, info in games_map.items()
            if float(info["seconds"]) > 0.0
        ]
        if not game_items:
            continue
        game_items.sort(key=lambda g: (-g["seconds"], g["game_id"]))
        total_sec = sum(g["seconds"] for g in game_items)
        results.append(
            {
                "steam_id": sid,
                "total_seconds": total_sec,
                "total_minutes": round(total_sec / 60.0, 1),
                "games": game_items,
                "top_game_id": game_items[0]["game_id"],
                "top_game_name": game_items[0]["name"],
            }
        )
    results.sort(key=lambda item: (-item["total_seconds"], item["steam_id"]))
    return results
