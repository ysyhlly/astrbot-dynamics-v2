"""JSON REST API registration under /api/dynamics/steam/* via SDK v2 PanelRouter."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import API_PREFIX, OFFICIAL_TAB_ID, OFFICIAL_TAB_ORDER, PERSONA_STATE_LABELS, build_steam_config_payload
from .services import (
    STEAM_COMMANDS_MANIFEST,
    STEAM_LLM_TOOLS_MANIFEST,
    SteamApiClient,
    SteamPollerService,
    aggregate_playtime_window,
    format_duration,
    natural_day_bounds,
    parse_rank_period,
)
from .services.html_render_cards import sanitize_http_url
from .store import SteamStore
from .store.subscriptions import group_limit


def _merge(
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for src in (query, body, extra):
        if isinstance(src, dict):
            merged.update(src)
    return merged


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def register_steam_api(
    handle: ExtensionHandle,
    *,
    store: SteamStore,
    client: SteamApiClient,
    poller: SteamPollerService,
    get_config_dict: Callable[[], dict[str, Any]],
    get_config_payload: Callable[[], dict[str, Any]],
    update_config: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """Register Steam Monitor official tab (order=50, icon='gamepad') and REST endpoints."""
    handle.register_official_tab(
        OFFICIAL_TAB_ID,
        "Steam 监控",
        icon="gamepad",
        order=OFFICIAL_TAB_ORDER,
        api_prefix=API_PREFIX,
    )

    def _build_groups_summary() -> list[dict[str, Any]]:
        groups = store.list_group_settings()
        active_sids = set(poller.current_sessions())
        out: list[dict[str, Any]] = []
        for g in groups:
            members = store.list_group_players(g.group_id)
            item = g.to_dict()
            item["player_count"] = len(members)
            item["playing_count"] = sum(1 for sid in members if sid in active_sids)
            out.append(item)
        return out

    def _build_overview() -> dict[str, Any]:
        cfg = get_config_dict()
        bindings = store.list_bindings_with_groups()
        monitored = bool(store.list_monitored_steam_ids())
        waiting = monitored and cfg.get("enabled", True) and poller.health.backing_off(cfg, time.time())
        active_players = poller.get_active_players_view()
        active_sids = {p["steam_id"] for p in active_players}
        online_count = sum(
            1
            for b in bindings
            if b["steam_id"] in active_sids
            or ((st := poller.status_for(b["steam_id"])) is not None and st.is_online)
        )
        return {
            "status": "ok",
            "enabled": bool(cfg.get("enabled", True)),
            "polling": poller.is_polling,
            "supports_poll_preview": True,
            "last_poll_at": poller.last_poll_at,
            "last_error": poller.last_error if monitored else "",
            "last_success_at": poller.health.success,
            "retry_at": poller.health.retry_at if waiting else 0.0,
            "unknown_count": poller.unknown_count(),
            "api_key_set": bool(str(cfg.get("steam_api_key") or "").strip()),
            "total_bindings": len(bindings),
            "online_count": online_count,
            "playing_count": len(active_players),
            "active_players": active_players,
            "groups": _build_groups_summary(),
        }

    async def get_overview(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        return await asyncio.to_thread(_build_overview)

    async def get_bindings(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        group_id = str(p.get("group_id") or "").strip()

        def _load() -> dict[str, Any]:
            now_ts = time.time()
            raw_items = store.list_bindings_with_groups(group_id=group_id)
            active_map = poller.current_sessions(now_ts)
            enriched: list[dict[str, Any]] = []
            for item in raw_items:
                sid = item["steam_id"]
                sess = active_map.get(sid)
                st = poller.status_for(sid)
                pstate = st.personastate if st is not None else (1 if sess else -1)
                enriched.append(
                    {
                        **item,
                        "online_state": pstate,
                        "online_label": "游戏中" if sess else PERSONA_STATE_LABELS.get(pstate, "未知"),
                        "last_confirmed_at": poller.health.confirmed.get(sid, 0),
                        "status_known": pstate >= 0,
                        "is_online": bool(sess or (st is not None and st.is_online)),
                        "is_playing": sess is not None,
                        "current_game_id": sess.game_id if sess else None,
                        "current_game_name": sess.game_name if sess else None,
                        "playing_duration_text": format_duration(now_ts - sess.started_at) if sess else "",
                    }
                )
            return {"status": "ok", "total": len(enriched), "items": enriched, "groups": _build_groups_summary()}

        return await asyncio.to_thread(_load)

    async def post_bindings(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        action = str(p.get("action") or "upsert").strip().lower()

        if action == "toggle_group":
            gid = str(p.get("group_id") or "").strip()
            if not gid:
                raise ValueError("group_id is required for toggle_group.")
            updated = await asyncio.to_thread(
                store.upsert_group_settings,
                gid,
                notify_session=str(p["notify_session"]).strip() if "notify_session" in p else None,
                monitor_enabled=_as_bool(p["monitor_enabled"]) if "monitor_enabled" in p else None,
                achievement_enabled=_as_bool(p["achievement_enabled"]) if "achievement_enabled" in p else None,
                rank_push_enabled=_as_bool(p["rank_push_enabled"]) if "rank_push_enabled" in p else None,
                rank_push_global=_as_bool(p["rank_push_global"]) if "rank_push_global" in p else None,
            )
            return {"status": "ok", "group": updated.to_dict(), "groups": await asyncio.to_thread(_build_groups_summary)}

        if action == "delete":
            sid = str(p.get("steam_id") or "").strip()
            if not sid:
                raise ValueError("steam_id is required for delete.")
            gid = str(p.get("group_id") or "").strip()
            deleted = await asyncio.to_thread(store.delete_binding, sid, group_id=gid)
            return {"status": "ok", "deleted": deleted, "steam_id": sid, "group_id": gid}

        if action != "upsert":
            raise ValueError(f"Unknown bindings action '{action}'. Expected upsert, delete, or toggle_group.")

        raw_id = str(p.get("steam_id") or p.get("steam_input") or "").strip()
        if not raw_id:
            raise ValueError("steam_id or steam_input is required.")
        resolved_sid = await client.resolve_steam_input(raw_id)
        if not resolved_sid:
            raise ValueError(f"Unable to resolve Steam identifier: {raw_id}")

        persona_name = str(p.get("last_persona_name") or "").strip() or None
        raw_avatar_url = str(p.get("last_avatar_url") or "").strip()
        if raw_avatar_url:
            avatar_url: str | None = sanitize_http_url(raw_avatar_url)
            if not avatar_url:
                raise ValueError("last_avatar_url must be a valid http:// or https:// URL.")
        else:
            avatar_url = None
        if not persona_name and client.api_key:
            statuses, _ = await client.get_player_summaries([resolved_sid])
            if resolved_sid in statuses:
                persona_name = statuses[resolved_sid].persona_name
                avatar_url = sanitize_http_url(statuses[resolved_sid].avatar_url) or avatar_url

        binding = await asyncio.to_thread(
            store.upsert_binding,
            resolved_sid,
            qq_id=str(p["qq_id"]).strip() if "qq_id" in p and p["qq_id"] is not None else None,
            nickname=str(p["nickname"]).strip() if "nickname" in p and p["nickname"] is not None else None,
            last_persona_name=persona_name,
            last_avatar_url=avatar_url,
            group_id=str(p.get("group_id") or "").strip() or None,
            notify_session=str(p.get("notify_session") or "").strip() or None,
            max_group_size=group_limit(get_config_dict()),
        )
        return {
            "status": "ok",
            "binding": binding.to_dict(),
            "groups": await asyncio.to_thread(_build_groups_summary),
        }

    async def get_sessions(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        group_id = str(p.get("group_id") or "").strip()
        steam_id = str(p.get("steam_id") or "").strip()
        limit = max(1, min(_as_int(p.get("limit"), 40), 200))
        offset = max(0, _as_int(p.get("offset"), 0))
        period_raw = str(p.get("period") or "30d").strip()

        def _load() -> dict[str, Any]:
            bindings_map = {b["steam_id"]: b for b in store.list_bindings_with_groups()}
            sids = store.list_group_players(group_id) if group_id else None
            if steam_id:
                sids = [steam_id] if sids is None or steam_id in sids else []

            if period_raw.lower() in ("all", "全部", "总榜", "历史", "累计", "alltime", "all_time"):
                sessions, total = store.list_play_sessions(
                    group_id=group_id, steam_id=steam_id, limit=limit, offset=offset
                )
                closed_rows = store.list_play_sessions_in_window(0.0, time.time() + 86400.0, steam_ids=sids)
                active_rows = store.list_active_sessions()
                legacy_rows = store.list_legacy_daily_in_window("1970-01-01", "2099-12-31", steam_ids=sids)
                ranked = aggregate_playtime_window(
                    closed_rows, active_rows, legacy_rows,
                    start_day="1970-01-01", end_day="2099-12-31", now_ts=time.time(), target_sids=sids,
                )
                period_label, date_label = "全部记录", "全部历史"
            else:
                start_day, end_day, period_label, date_label = parse_rank_period(period_raw)
                w_start, _ = natural_day_bounds(start_day)
                _, w_end = natural_day_bounds(end_day)
                sessions, total = store.list_play_sessions(
                    group_id=group_id,
                    steam_id=steam_id,
                    started_after=w_start,
                    ended_before=w_end,
                    limit=limit,
                    offset=offset,
                )
                closed_rows = store.list_play_sessions_in_window(w_start, w_end, steam_ids=sids)
                active_rows = store.list_active_sessions()
                legacy_rows = store.list_legacy_daily_in_window(start_day, end_day, steam_ids=sids)
                ranked = aggregate_playtime_window(
                    closed_rows, active_rows, legacy_rows,
                    start_day=start_day, end_day=end_day, now_ts=time.time(), target_sids=sids,
                )
                if not ranked and "period" not in p:
                    # Fallback to all-time leaderboard & sessions if no sessions fall in default 30d window
                    all_sessions, all_total = store.list_play_sessions(
                        group_id=group_id, steam_id=steam_id, limit=limit, offset=offset
                    )
                    if all_total > 0:
                        sessions, total = all_sessions, all_total
                        all_closed = store.list_play_sessions_in_window(0.0, time.time() + 86400.0, steam_ids=sids)
                        all_legacy = store.list_legacy_daily_in_window("1970-01-01", "2099-12-31", steam_ids=sids)
                        ranked = aggregate_playtime_window(
                            all_closed, active_rows, all_legacy,
                            start_day="1970-01-01", end_day="2099-12-31", now_ts=time.time(), target_sids=sids,
                        )
                        period_label, date_label = "累计历史", "全部历史"

            items = []
            for s in sessions:
                b = bindings_map.get(s.steam_id) or {}
                d = s.to_dict()
                d["player_name"] = b.get("display_name") or s.steam_id
                d["avatar_url"] = b.get("last_avatar_url") or ""
                d["duration_text"] = format_duration(s.duration_sec)
                items.append(d)

            game_totals: dict[str, dict[str, Any]] = {}
            leaderboard: list[dict[str, Any]] = []
            for row in ranked[:20]:
                b = bindings_map.get(row["steam_id"]) or {}
                leaderboard.append(
                    {
                        **row,
                        "player_name": b.get("display_name") or row["steam_id"],
                        "avatar_url": b.get("last_avatar_url") or "",
                        "duration_text": format_duration(row["total_seconds"]),
                    }
                )
            for row in ranked:
                for g in row["games"]:
                    ent = game_totals.setdefault(
                        g["game_id"],
                        {"game_id": g["game_id"], "game_name": g["name"], "total_seconds": 0.0, "player_count": 0},
                    )
                    ent["total_seconds"] += float(g["seconds"])
                    ent["player_count"] += 1

            top_games = sorted(game_totals.values(), key=lambda x: -x["total_seconds"])[:12]
            for g in top_games:
                g["total_minutes"] = round(g["total_seconds"] / 60.0, 1)
                g["duration_text"] = format_duration(g["total_seconds"])

            return {
                "status": "ok",
                "total": total,
                "limit": limit,
                "offset": offset,
                "period": period_raw,
                "period_label": period_label,
                "date_label": date_label,
                "items": items,
                "leaderboard": leaderboard,
                "top_games": top_games,
            }

        def _snapshot() -> dict[str, Any]:
            with store.read_snapshot():
                return _load()

        return await asyncio.to_thread(_snapshot)

    async def get_achievements(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        steam_id = str(p.get("steam_id") or "").strip()
        group_id = str(p.get("group_id") or "").strip()
        limit = max(1, min(_as_int(p.get("limit"), 40), 200))
        events = await asyncio.to_thread(
            store.list_achievement_events, steam_id=steam_id, group_id=group_id, limit=limit
        )
        return {"status": "ok", "total": len(events), "items": [e.to_dict() for e in events]}

    async def post_poll(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        if _as_bool(p.get("preview")):
            return {"status": "ok", **await poller.preview()}
        res = await poller.poll_once(notify=_as_bool(p.get("notify"), False), manual=True)
        overview = await asyncio.to_thread(_build_overview)
        return {"status": "ok", **res, "overview": overview}

    async def get_config(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        payload = get_config_payload() if callable(get_config_payload) else build_steam_config_payload({})
        return {"status": "ok", **payload}

    async def post_config(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        p = _merge(query, body, kwargs)
        payload = update_config(p)
        return {"status": "ok", **payload}

    async def get_commands(
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = _merge(query, body, kwargs)
        return {
            "status": "ok",
            "commands": list(STEAM_COMMANDS_MANIFEST),
            "llm_tools": list(STEAM_LLM_TOOLS_MANIFEST),
        }

    routes = [
        ("GET", f"{API_PREFIX}/overview", get_overview, "Steam 状态监控总览、活跃玩家与群组状态"),
        ("GET", f"{API_PREFIX}/bindings", get_bindings, "查询已绑定的 Steam 玩家列表（可按群筛选）"),
        ("POST", f"{API_PREFIX}/bindings", post_bindings, "新增/更新/删除 Steam 绑定或切换群监控开关"),
        ("GET", f"{API_PREFIX}/sessions", get_sessions, "查询近期游玩记录与游玩时长排行榜"),
        ("GET", f"{API_PREFIX}/achievements", get_achievements, "查询近期解锁的 Steam 成就动态"),
        ("POST", f"{API_PREFIX}/poll", post_poll, "手动立即触发一次 Steam 状态轮询"),
        ("GET", f"{API_PREFIX}/config", get_config, "获取 Steam 监控配置与 schema（密钥自动脱敏）"),
        ("POST", f"{API_PREFIX}/config", post_config, "更新或重置 Steam 监控配置"),
        ("GET", f"{API_PREFIX}/commands", get_commands, "查询 Steam 监控聊天指令与 LLM 工具清单"),
    ]
    for method, path, fn, summary in routes:
        handle.register_api(method, path, fn, summary=summary)
