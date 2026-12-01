"""QQ chat command handlers, command manifest, and LLM tool implementation for Steam Monitor v2."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from ..defaults import PERSONA_STATE_LABELS
from ..store import SteamStore
from .poller import SteamPollerService, derive_scoped_group_id
from .state_machine import aggregate_playtime_window, format_duration, natural_day_bounds, parse_rank_period
from .steam_client import SteamApiClient

_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)\]|\[At:(\d+)\]|@[^\s()]*\((\d+)\)|@(\d{5,15})")

STEAM_COMMANDS_MANIFEST: tuple[dict[str, str], ...] = (
    {"command": "/steam 绑定", "permission": "member", "usage": "/steam 绑定 <SteamID|自定义链接|好友码> [昵称]", "description": "绑定自己的 Steam 账号并加入本群监控（别名：/steam bind）"},
    {"command": "/steam 解绑", "permission": "member", "usage": "/steam 解绑 [SteamID]", "description": "解除自己的 Steam 绑定并移出本群监控（别名：/steam unbind）"},
    {"command": "/steam 列表", "permission": "member", "usage": "/steam 列表", "description": "查看本群所有监控玩家的在线与游玩状态（别名：/steam list）"},
    {"command": "/steam 状态", "permission": "member", "usage": "/steam 状态 [@某人|SteamID]", "description": "查询指定群友或自己的 Steam 实时状态（别名：/steamwho / /steam 在干嘛）"},
    {"command": "/steam 游玩", "permission": "member", "usage": "/steam 游玩", "description": "查看本群当前正在游玩 Steam 游戏的玩家一览（别名：/steam playing）"},
    {"command": "/steam 统计", "permission": "member", "usage": "/steam 统计 [今日|昨日|week|month|天数]", "description": "查看本群 Steam 游玩时长排行榜（别名：/steam rank）"},
    {"command": "/steam 成就", "permission": "member", "usage": "/steam 成就 [@某人|SteamID]", "description": "查看近期解锁的 Steam 成就动态（别名：/steam achievement）"},
    {"command": "/steam 开关", "permission": "admin", "usage": "/steam 开关 [开|关|on|off]", "description": "管理员开启或关闭本群 Steam 状态监控推送（别名：/steam on / off）"},
    {"command": "/steam 帮助", "permission": "member", "usage": "/steam 帮助", "description": "查看 Steam 监控指令帮助（别名：/steam help）"},
)

STEAM_LLM_TOOLS_MANIFEST: tuple[dict[str, str], ...] = (
    {
        "name": "query_steam_playing",
        "description": "查询当前群聊或全局正在游玩 Steam 游戏的群友、游戏名称、已玩时长及近期游玩记录。",
    },
)


def extract_at_qq(text: str) -> str:
    m = _AT_RE.search(str(text or ""))
    if not m:
        return ""
    for grp in m.groups():
        if grp:
            return grp
    return ""


def _event_context(event: Any) -> tuple[str, str, str, str]:
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    gid = ""
    if callable(getattr(event, "get_group_id", None)):
        try:
            gid = str(event.get_group_id() or "").strip()
        except Exception:
            gid = ""
    scoped_gid = derive_scoped_group_id(umo, gid)
    sender_id = ""
    if callable(getattr(event, "get_sender_id", None)):
        try:
            sender_id = str(event.get_sender_id() or "").strip()
        except Exception:
            sender_id = ""
    sender_name = ""
    if callable(getattr(event, "get_sender_name", None)):
        try:
            sender_name = str(event.get_sender_name() or "").strip()
        except Exception:
            sender_name = ""
    return umo, scoped_gid, sender_id, sender_name


class SteamCommandService:
    """Implements all Chinese/English /steam commands and the query_steam_playing LLM tool."""

    def __init__(
        self,
        store: SteamStore,
        client: SteamApiClient,
        poller: SteamPollerService,
        config_getter: Any,
    ) -> None:
        self.store = store
        self.client = client
        self.poller = poller
        self._config_getter = config_getter

    def help_text(self) -> str:
        lines = ["🎮 Steam 状态监控 v2 指令帮助"]
        for item in STEAM_COMMANDS_MANIFEST:
            tag = "[管理员]" if item["permission"] == "admin" else ""
            lines.append(f"• {item['usage']}{tag} — {item['description']}")
        return "\n".join(lines)

    async def dispatch(self, event: Any, raw_args: str, *, is_admin: bool = False) -> dict[str, Any]:
        tokens = str(raw_args or "").strip().split()
        if not tokens:
            return {"ok": True, "text": self.help_text()}
        sub = tokens[0].lower()
        rest = tokens[1:]

        if sub in ("帮助", "help", "h", "?"):
            return {"ok": True, "text": self.help_text()}
        if sub in ("绑定", "bind", "addid"):
            return await self.cmd_bind(event, rest)
        if sub in ("解绑", "unbind", "delid"):
            return await self.cmd_unbind(event, rest)
        if sub in ("列表", "list", "alllist"):
            return await self.cmd_list(event, global_scope=(sub == "alllist"))
        if sub in ("状态", "who", "在干嘛", "status"):
            return await self.cmd_status(event, " ".join(rest))
        if sub in ("游玩", "playing", "now"):
            return await self.cmd_playing(event)
        if sub in ("统计", "rank", "stats", "排行"):
            return await self.cmd_stats(event, rest[0] if rest else "今日")
        if sub in ("成就", "achievement", "ach"):
            return await self.cmd_achievements(event, " ".join(rest))
        if sub in ("开关", "toggle", "on", "off"):
            if not is_admin:
                return {"ok": False, "text": "仅群管理员或 Bot 管理员可操作 /steam 开关。"}
            arg = sub if sub in ("on", "off") else (rest[0] if rest else "")
            return await self.cmd_toggle(event, arg)
        return {"ok": False, "text": f"未知子指令「{tokens[0]}」，发送 /steam 帮助 查看全部用法。"}

    async def cmd_bind(self, event: Any, args: list[str]) -> dict[str, Any]:
        if not args:
            return {"ok": False, "text": "用法：/steam 绑定 <SteamID64|自定义链接|好友码> [昵称]"}
        umo, gid, sender_id, sender_name = _event_context(event)
        raw_id = args[0]
        nickname = " ".join(args[1:]).strip() if len(args) > 1 else ""
        sid = await self.client.resolve_steam_input(raw_id)
        if not sid:
            return {"ok": False, "text": f"无法解析 Steam 标识「{raw_id}」，请提供 17 位 SteamID64、社区主页链接、自定义 ID 或好友码。"}

        max_size = max(1, int((self._config_getter() or {}).get("max_group_size", 30) or 30))
        if gid:
            cur_players = await asyncio.to_thread(self.store.list_group_players, gid)
            if sid not in cur_players and len(cur_players) >= max_size:
                return {"ok": False, "text": f"本群绑定人数已达上限（{max_size} 人），无法继续新增。"}

        persona_name, avatar_url = "", ""
        statuses, _ = await self.client.get_player_summaries([sid])
        if sid in statuses:
            persona_name = statuses[sid].persona_name
            avatar_url = statuses[sid].avatar_url

        binding = await asyncio.to_thread(
            self.store.upsert_binding,
            sid,
            qq_id=sender_id or None,
            nickname=nickname or (sender_name if not persona_name else None),
            last_persona_name=persona_name or None,
            last_avatar_url=avatar_url or None,
            group_id=gid or None,
            notify_session=umo or None,
        )
        return {
            "ok": True,
            "text": f"✅ 已绑定 Steam 账号：{binding.display_name}（{binding.steam_id}）" + (f"，并加入本群（{gid}）监控。" if gid else "。"),
            "binding": binding.to_dict(),
        }

    async def cmd_unbind(self, event: Any, args: list[str]) -> dict[str, Any]:
        _, gid, sender_id, _ = _event_context(event)
        target_sid = ""
        if args:
            target_sid = (await self.client.resolve_steam_input(args[0])) or args[0].strip()
        elif sender_id:
            found = await asyncio.to_thread(self.store.find_binding_by_qq, sender_id)
            if found:
                target_sid = found.steam_id
        if not target_sid:
            return {"ok": False, "text": "未找到你绑定的 Steam 账号，可使用 /steam 解绑 <SteamID> 指定解绑。"}
        deleted = await asyncio.to_thread(self.store.delete_binding, target_sid, group_id=gid)
        if not deleted:
            return {"ok": False, "text": f"未在当前范围找到 SteamID {target_sid} 的绑定记录。"}
        return {"ok": True, "text": f"✅ 已解除 SteamID {target_sid} 的监控绑定。"}

    async def cmd_list(self, event: Any, *, global_scope: bool = False) -> dict[str, Any]:
        _, gid, _, _ = _event_context(event)
        bindings = await asyncio.to_thread(self.store.list_bindings_with_groups, group_id="" if global_scope else gid)
        if not bindings:
            return {"ok": True, "text": "当前群聊尚未绑定任何 Steam 账号，使用 /steam 绑定 <SteamID> 添加。"}
        active = {s.steam_id: s for s in await asyncio.to_thread(self.store.list_active_sessions)}
        lines = [f"🎮 {'全局' if global_scope else '本群'} Steam 监控列表（共 {len(bindings)} 人）："]
        now_ts = time.time()
        for b in bindings[:30]:
            sid = b["steam_id"]
            name = b["display_name"]
            sess = active.get(sid)
            if sess and sess.state == "playing":
                dur = format_duration(now_ts - sess.started_at)
                lines.append(f"🟢 {name} — 正在玩《{sess.game_name}》（{dur}）")
            elif (st := self.poller.last_statuses.get(sid)) and st.is_online:
                lines.append(f"🔵 {name} — {PERSONA_STATE_LABELS.get(st.personastate, '在线')}")
            else:
                lines.append(f"⚪ {name} — 离线")
        return {"ok": True, "text": "\n".join(lines), "count": len(bindings)}

    async def cmd_status(self, event: Any, target_raw: str) -> dict[str, Any]:
        _, _, sender_id, _ = _event_context(event)
        raw = str(target_raw or "").strip()
        target_sid = ""
        if at_qq := extract_at_qq(raw):
            b = await asyncio.to_thread(self.store.find_binding_by_qq, at_qq)
            if b:
                target_sid = b.steam_id
        elif raw:
            target_sid = (await self.client.resolve_steam_input(raw)) or ""
        elif sender_id:
            b = await asyncio.to_thread(self.store.find_binding_by_qq, sender_id)
            if b:
                target_sid = b.steam_id
        if not target_sid:
            return {"ok": False, "text": "未找到目标玩家的 Steam 绑定，请先 /steam 绑定 <SteamID> 或指定 @群友/SteamID。"}

        statuses, _ = await self.client.get_player_summaries([target_sid])
        ps = statuses.get(target_sid) or self.poller.last_statuses.get(target_sid)
        binding = await asyncio.to_thread(self.store.get_binding, target_sid)
        name = (binding.display_name if binding else "") or (ps.persona_name if ps else target_sid)
        if ps is None:
            return {"ok": False, "text": f"暂无法获取 {name}（{target_sid}）的实时 Steam 状态（请检查 API Key 或网络）。"}
        if ps.game_id:
            gname = await self.client.get_game_name(ps.game_id, fallback=ps.game_name or ps.game_id)
            sess = await asyncio.to_thread(self.store.get_active_session, target_sid)
            dur = f"（已玩 {format_duration(time.time() - sess.started_at)}）" if sess and sess.game_id == ps.game_id else ""
            return {"ok": True, "text": f"🎮 {name} 正在游玩《{gname}》{dur}。"}
        state_lbl = PERSONA_STATE_LABELS.get(ps.personastate, "离线")
        recent = await self.client.get_recently_played_games(target_sid, count=3)
        recent_str = ""
        if recent:
            top = "、".join(f"《{g.get('name', '?')}》({round(int(g.get('playtime_2weeks', 0)) / 60, 1)}h)" for g in recent[:3])
            recent_str = f"\n近期常玩：{top}"
        return {"ok": True, "text": f"👤 {name} 当前状态：{state_lbl}（未在游戏中）。{recent_str}"}

    async def cmd_playing(self, event: Any) -> dict[str, Any]:
        _, gid, _, _ = _event_context(event)
        players = await asyncio.to_thread(self.poller.get_active_players_view, group_id=gid)
        if not players:
            return {"ok": True, "text": "本群目前没有正在游玩 Steam 游戏的监控玩家。"}
        lines = [f"🎮 本群当前正在游玩（{len(players)} 人）："]
        for p in players:
            lines.append(f"• {p['player_name']} — 《{p['game_name']}》（已玩 {p['duration_text']}）")
        return {"ok": True, "text": "\n".join(lines), "count": len(players)}

    async def cmd_stats(self, event: Any, period: str = "今日") -> dict[str, Any]:
        _, gid, _, _ = _event_context(event)
        start_day, end_day, label, date_label = parse_rank_period(period)
        sids = await asyncio.to_thread(self.store.list_group_players, gid) if gid else None
        w_start, _ = natural_day_bounds(start_day)
        _, w_end = natural_day_bounds(end_day)
        closed = await asyncio.to_thread(self.store.list_play_sessions_in_window, w_start, w_end, steam_ids=sids)
        active = await asyncio.to_thread(self.store.list_active_sessions)
        legacy = await asyncio.to_thread(self.store.list_legacy_daily_in_window, start_day, end_day, steam_ids=sids)
        ranked = aggregate_playtime_window(
            closed, active, legacy, start_day=start_day, end_day=end_day, now_ts=time.time(), target_sids=sids
        )
        if not ranked:
            return {"ok": True, "text": f"📊 {label}（{date_label}）暂无游玩时长记录。"}
        lines = [f"📊 Steam {label}游玩时长榜（{date_label}）："]
        for idx, row in enumerate(ranked[:10], start=1):
            b = await asyncio.to_thread(self.store.get_binding, row["steam_id"])
            pname = b.display_name if b else row["steam_id"]
            lines.append(f"{idx}. {pname} — {format_duration(row['total_seconds'])}（主打《{row['top_game_name']}》）")
        return {"ok": True, "text": "\n".join(lines), "count": len(ranked)}

    async def cmd_achievements(self, event: Any, target_raw: str) -> dict[str, Any]:
        _, _, sender_id, _ = _event_context(event)
        target_sid = ""
        if at_qq := extract_at_qq(target_raw):
            b = await asyncio.to_thread(self.store.find_binding_by_qq, at_qq)
            if b:
                target_sid = b.steam_id
        elif target_raw.strip():
            target_sid = (await self.client.resolve_steam_input(target_raw.strip())) or ""
        elif sender_id:
            b = await asyncio.to_thread(self.store.find_binding_by_qq, sender_id)
            if b:
                target_sid = b.steam_id
        events = await asyncio.to_thread(self.store.list_achievement_events, steam_id=target_sid, limit=10)
        if not events:
            return {"ok": True, "text": "🏆 暂无记录在案的 Steam 成就解锁动态（需在配置中开启成就轮询）。"}
        lines = ["🏆 近期 Steam 成就动态："]
        for ev in events[:10]:
            pct = f" ({ev.global_percent:.1f}%)" if ev.global_percent is not None else ""
            lines.append(f"• {ev.player_name or ev.steam_id} 在《{ev.game_name}》解锁「{ev.display_name}」{pct}")
        return {"ok": True, "text": "\n".join(lines), "count": len(events)}

    async def cmd_toggle(self, event: Any, arg: str) -> dict[str, Any]:
        umo, gid, _, _ = _event_context(event)
        if not gid:
            return {"ok": False, "text": "请在群聊中使用 /steam 开关。"}
        cur = await asyncio.to_thread(self.store.get_group_settings, gid)
        raw = str(arg or "").strip().lower()
        if raw in ("on", "开", "开启", "1", "true"):
            target_state = True
        elif raw in ("off", "关", "关闭", "0", "false"):
            target_state = False
        else:
            target_state = not cur.monitor_enabled
        updated = await asyncio.to_thread(
            self.store.upsert_group_settings,
            gid,
            monitor_enabled=target_state,
            notify_session=umo or cur.notify_session,
        )
        state_str = "已开启" if updated.monitor_enabled else "已关闭"
        return {"ok": True, "text": f"🎮 本群 Steam 状态监控{state_str}。", "group": updated.to_dict()}

    async def tool_query_steam_playing(self, *, group_id: str = "", umo: str = "", include_all: bool = False) -> dict[str, Any]:
        """Implementation for @filter.llm_tool('query_steam_playing')."""
        scoped = "" if include_all else derive_scoped_group_id(umo, group_id)
        players = await asyncio.to_thread(self.poller.get_active_players_view, group_id=scoped)
        if not players and group_id and group_id != scoped and not include_all:
            players = await asyncio.to_thread(self.poller.get_active_players_view, group_id=group_id)
        recent_sessions, _ = await asyncio.to_thread(self.store.list_play_sessions, group_id=scoped, limit=5)
        return {
            "ok": True,
            "scope_group": scoped or "global",
            "playing_count": len(players),
            "playing": players,
            "recent_sessions": [s.to_dict() for s in recent_sessions],
            "last_poll_at": self.poller.last_poll_at,
        }
