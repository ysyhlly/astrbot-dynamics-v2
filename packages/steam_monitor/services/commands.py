"""QQ chat command handlers, command manifest, and LLM tool implementation for Steam Monitor v2."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from ..defaults import PERSONA_STATE_LABELS
from ..store import SteamStore
from .html_renderer import SteamCardRenderer, enrich_rank_entries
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
    {"command": "/steam 统计", "permission": "member", "usage": "/steam 统计 [今日|昨日|本周|本月|7d|30d|全部]", "description": "查看本群 Steam 游玩时长排行榜（别名：/steam rank）"},
    {"command": "/steam 成就", "permission": "member", "usage": "/steam 成就 [@某人|SteamID]", "description": "查看近期解锁的 Steam 成就动态（别名：/steam achievement）"},
    {"command": "/steam 开关", "permission": "admin", "usage": "/steam 开关 [开|关|on|off]", "description": "Bot 管理员开启或关闭本群 Steam 状态监控推送（别名：/steam on / off）"},
    {"command": "/steam 帮助", "permission": "member", "usage": "/steam 帮助", "description": "查看 Steam 监控指令帮助（别名：/steam help）"},
)

STEAM_LLM_TOOLS_MANIFEST: tuple[dict[str, str], ...] = (
    {
        "name": "query_steam_playing",
        "description": "查询当前群聊或全局正在游玩 Steam 游戏的群友、游戏名称、已玩时长及近期游玩记录。",
    },
    {
        "name": "steam_search_games",
        "description": "在 Steam 商店搜索游戏，返回 AppID、中文名、国区/指定区当前价格、折扣力度和商店链接。",
    },
    {
        "name": "steam_get_game_details",
        "description": "查询 Steam 游戏详情：价格折扣、实时在线人数、好评率、开发商、联机特性与中文简介。",
    },
    {
        "name": "steam_get_game_news",
        "description": "获取指定 Steam 游戏的最新官方更新公告、补丁日志（Patch Notes）与版本动态。",
    },
    {
        "name": "steam_get_player_library",
        "description": "查询指定群友（支持自己/昵称/QQ号/SteamID）的 Steam 在线状态、近期常玩及已购游戏库时长排行。",
    },
    {
        "name": "steam_find_common_games",
        "description": "对比两位或多位群友（或本群全部绑定玩家）的 Steam 游戏库，找出共同拥有的游戏用于开黑选游。",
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


def _extract_at_from_event(event: Any, text: str = "") -> str:
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
    if isinstance(chain, list):
        self_id = str(getattr(msg_obj, "self_id", "") or "").strip()
        for seg in chain:
            if type(seg).__name__.lower() == "at":
                for attr in ("qq", "target_id", "user_id", "id"):
                    val = str(getattr(seg, attr, "") or "").strip()
                    if val and val != "all" and (not self_id or val != self_id):
                        return val
    return extract_at_qq(text)


def _display_group_label(scoped_gid: str) -> str:
    raw = str(scoped_gid or "").strip()
    if ":" in raw:
        return raw.rsplit(":", 1)[-1].strip() or raw
    return raw


def _privacy_warning(visibility: int | None) -> str:
    if visibility is not None and visibility != 3:
        return "\n⚠️ 检测到该 Steam 账号的「个人资料」或「游戏详情」未设为公开，机器人无法获取在线与游玩状态，请前往 Steam 隐私设置改为公开。"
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


def _attach_image(payload: dict[str, Any], image_ref: str | None) -> dict[str, Any]:
    ref = str(image_ref or "").strip()
    if ref:
        payload["image_ref"] = ref
        payload["image_path"] = ref
    return payload


class SteamCommandService:
    """Implements all Chinese/English /steam commands and the query_steam_playing LLM tool."""

    def __init__(
        self,
        store: SteamStore,
        client: SteamApiClient,
        poller: SteamPollerService,
        config_getter: Any,
        *,
        renderer: SteamCardRenderer | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self.poller = poller
        self._config_getter = config_getter
        self.renderer = renderer if renderer is not None else getattr(poller, "renderer", None) or SteamCardRenderer()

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
            return await self.cmd_bind(event, rest, is_admin=is_admin)
        if sub in ("解绑", "unbind", "delid"):
            return await self.cmd_unbind(event, rest, is_admin=is_admin)
        if sub in ("列表", "list", "alllist"):
            if sub == "alllist" and not is_admin:
                return {"ok": False, "text": "仅管理员可查看全局 Steam 监控列表（/steam alllist）。"}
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
                return {"ok": False, "text": "仅 Bot 管理员可操作 /steam 开关。"}
            arg = sub if sub in ("on", "off") else (rest[0] if rest else "")
            return await self.cmd_toggle(event, arg)
        return {"ok": False, "text": f"未知子指令「{tokens[0]}」，发送 /steam 帮助 查看全部用法。"}

    async def cmd_bind(self, event: Any, args: list[str], *, is_admin: bool = False) -> dict[str, Any]:
        if not args:
            return {"ok": False, "text": "用法：/steam 绑定 <SteamID64|自定义链接|好友码> [昵称]"}
        umo, gid, sender_id, sender_name = _event_context(event)
        raw_id = args[0]
        nickname = " ".join(args[1:]).strip() if len(args) > 1 else ""
        sid = await self.client.resolve_steam_input(raw_id)
        if not sid:
            if not self.client.api_key and not raw_id.strip().isdigit():
                return {
                    "ok": False,
                    "text": f"无法解析自定义主页/ID「{raw_id}」：管理员尚未配置 Steam Web API Key。请先在后台配置 Steam API Key，或直接提供 17 位 SteamID64 / 好友码。",
                }
            return {"ok": False, "text": f"无法解析 Steam 标识「{raw_id}」，请提供 17 位 SteamID64、社区主页链接、好友邀请短链（s.team/p/...）、自定义 ID 或好友码。"}

        max_size = max(1, int((self._config_getter() or {}).get("max_group_size", 30) or 30))
        if gid:
            cur_players = await asyncio.to_thread(self.store.list_group_players, gid)
            if sid not in cur_players and len(cur_players) >= max_size:
                return {"ok": False, "text": f"本群绑定人数已达上限（{max_size} 人），无法继续新增。"}

        existing = await asyncio.to_thread(self.store.get_binding, sid)
        is_foreign_owner = bool(
            existing is not None
            and not is_admin
            and (not existing.qq_id or not sender_id or existing.qq_id != sender_id)
        )

        persona_name, avatar_url = "", ""
        visibility: int | None = None
        if self.client.api_key:
            statuses, _ = await self.client.get_player_summaries([sid])
            if sid in statuses:
                persona_name = statuses[sid].persona_name
                avatar_url = statuses[sid].avatar_url
                visibility = statuses[sid].visibility

        binding = await asyncio.to_thread(
            self.store.upsert_binding,
            sid,
            qq_id=None if is_foreign_owner else (sender_id or None),
            nickname=None if is_foreign_owner else (nickname or (sender_name if not persona_name else None)),
            last_persona_name=persona_name or None,
            last_avatar_url=avatar_url or None,
            group_id=gid or None,
            notify_session=umo or None,
        )
        notes = ""
        if is_foreign_owner:
            if existing is not None and not existing.qq_id:
                notes += "\nℹ️ 该 Steam 账号为管理员/面板托管的无归属账号，已保留原绑定信息（如需认领请联系管理员）。"
            else:
                notes += "\nℹ️ 该 Steam 账号已关联其他群友，已加入本群监控但保留原绑定人信息。"
        if not self.client.api_key:
            notes += "\n⚠️ 提示：管理员尚未配置 Steam Web API Key，后台轮询与实时通知暂不会生效。"
        notes += _privacy_warning(visibility)
        grp_text = f"，并加入本群（{_display_group_label(gid)}）监控。" if gid else "。"
        return {
            "ok": True,
            "text": f"✅ 已绑定 Steam 账号：{binding.display_name}（{binding.steam_id}）{grp_text}{notes}",
            "binding": binding.to_dict(),
        }

    async def cmd_unbind(self, event: Any, args: list[str], *, is_admin: bool = False) -> dict[str, Any]:
        _, gid, sender_id, _ = _event_context(event)
        target_sid = ""
        at_qq = _extract_at_from_event(event, " ".join(args))
        if at_qq:
            found = await asyncio.to_thread(self.store.find_binding_by_qq, at_qq)
            if not found:
                return {"ok": False, "text": "该群友尚未绑定 Steam 账号。"}
            target_sid = found.steam_id
        elif args:
            target_sid = (await self.client.resolve_steam_input(args[0])) or args[0].strip()
        elif sender_id:
            found = await asyncio.to_thread(self.store.find_binding_by_qq, sender_id)
            if found:
                target_sid = found.steam_id
        if not target_sid:
            return {"ok": False, "text": "未找到你绑定的 Steam 账号，可使用 /steam 解绑 <SteamID> 指定解绑。"}
        existing = await asyncio.to_thread(self.store.get_binding, target_sid)
        if existing is not None and not is_admin:
            if not existing.qq_id:
                return {"ok": False, "text": "该 Steam 账号为无归属托管账号，仅限管理员执行解绑。"}
            if not sender_id or existing.qq_id != sender_id:
                return {"ok": False, "text": "仅允许解绑自己绑定的 Steam 账号，或由管理员执行解绑。"}
        deleted = await asyncio.to_thread(self.store.delete_binding, target_sid, group_id=gid)
        if not deleted:
            return {"ok": False, "text": f"未在当前范围找到 SteamID {target_sid} 的绑定记录。"}
        return {"ok": True, "text": f"✅ 已解除 SteamID {target_sid} 的监控绑定。"}

    async def cmd_list(self, event: Any, *, global_scope: bool = False) -> dict[str, Any]:
        _, gid, _, _ = _event_context(event)
        if not global_scope and not gid:
            return {"ok": False, "text": "请在群聊中使用 /steam 列表，或由管理员使用 /steam alllist 查看全局列表。"}
        bindings = await asyncio.to_thread(self.store.list_bindings_with_groups, group_id="" if global_scope else gid)
        if not bindings:
            scope_label = "全局" if global_scope else "当前群聊"
            return {"ok": True, "text": f"{scope_label}尚未绑定任何 Steam 账号，使用 /steam 绑定 <SteamID> 添加。"}
        active = await asyncio.to_thread(self.poller.current_sessions)
        total_count = len(bindings)
        display_limit = 30
        truncated = total_count > display_limit
        lines = [f"🎮 {'全局' if global_scope else '本群'} Steam 监控列表（共 {total_count} 人）："]
        rows: list[dict[str, Any]] = []
        now_ts = time.time()
        for b in bindings[:display_limit]:
            sid, name = b["steam_id"], b["display_name"]
            sess = active.get(sid)
            st = self.poller.status_for(sid)
            avatar_url = (sess.avatar_url if sess and sess.avatar_url else "") or b.get("last_avatar_url") or (st.avatar_url if st else "")
            grp_lbl = ""
            if global_scope and b.get("groups"):
                grp_lbl = f"群 {_display_group_label(b['groups'][0])}" + (f" +{len(b['groups']) - 1}" if len(b["groups"]) > 1 else "")
            if sess and sess.state == "playing":
                dur_sec = max(0.0, now_ts - sess.started_at)
                lines.append(f"🟢 {name} — 正在玩《{sess.game_name}》（{format_duration(dur_sec)}）")
                rows.append({
                    "player_name": name, "steam_id": sid, "avatar_url": avatar_url, "status": "in_game",
                    "game_name": sess.game_name, "game_id": sess.game_id, "cover_url": await self.client.get_cover_url(sess.game_id),
                    "duration_sec": dur_sec, "group_label": grp_lbl,
                })
            elif st and st.is_online:
                lbl = PERSONA_STATE_LABELS.get(st.personastate, "在线")
                lines.append(f"🔵 {name} — {lbl}")
                rows.append({"player_name": name, "steam_id": sid, "avatar_url": avatar_url, "personastate": st.personastate, "status_text": lbl, "group_label": grp_lbl})
            elif st is None:
                lines.append(f"⚪ {name} — 状态未知")
                rows.append({"player_name": name, "steam_id": sid, "avatar_url": avatar_url, "status": "unknown", "group_label": grp_lbl})
            else:
                lines.append(f"⚪ {name} — 离线")
                rows.append({"player_name": name, "steam_id": sid, "avatar_url": avatar_url, "personastate": 0, "last_logoff": st.last_logoff if st else None, "group_label": grp_lbl})
        if truncated:
            lines.append(f"…… 仅展示前 {display_limit} 位（共 {total_count} 位），可在 Web 控制台查看完整列表。")
        img_ref: str | None = None
        if self.renderer.has_html_renderer:
            img_ref, _ = await self.renderer.render_player_list({
                "title": "全局 Steam 玩家实时状态" if global_scope else "本群 Steam 玩家实时状态",
                "group_label": "全群监控" if global_scope else (f"群 {_display_group_label(gid)}" if gid else ""),
                "is_single": False, "updated_at": now_ts, "players": rows,
                "total_count": total_count, "truncated": truncated,
            })
        return _attach_image({"ok": True, "text": "\n".join(lines), "count": total_count, "truncated": truncated}, img_ref)

    async def cmd_status(self, event: Any, target_raw: str) -> dict[str, Any]:
        _, _, sender_id, _ = _event_context(event)
        raw = str(target_raw or "").strip()
        target_sid = ""
        if at_qq := _extract_at_from_event(event, raw):
            b = await asyncio.to_thread(self.store.find_binding_by_qq, at_qq)
            if not b:
                return {"ok": False, "text": "该群友尚未绑定 Steam 账号。"}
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
        ps = statuses.get(target_sid)
        binding = await asyncio.to_thread(self.store.get_binding, target_sid)
        name = (binding.display_name if binding else "") or (ps.persona_name if ps else target_sid)
        if ps is None:
            hint = "请检查 Steam Web API Key 或网络连接"
            return {"ok": False, "text": f"暂无法获取 {name}（{target_sid}）的实时 Steam 状态（{hint}）。"}

        avatar_url = ps.avatar_url or (binding.last_avatar_url if binding else "")
        now_ts = time.time()
        subtitle = ""
        if ps.game_id:
            gname = await self.client.get_game_name(ps.game_id, fallback=ps.game_name or ps.game_id)
            sess = (await asyncio.to_thread(self.poller.current_sessions, now_ts)).get(target_sid)
            dur_sec = max(0.0, now_ts - sess.started_at) if sess and sess.game_id == ps.game_id else None
            dur = f"（已玩 {format_duration(dur_sec)}）" if dur_sec is not None else ""
            text = f"🎮 {name} 正在游玩《{gname}》{dur}。"
            row: dict[str, Any] = {
                "player_name": name, "steam_id": target_sid, "avatar_url": avatar_url, "status": "in_game",
                "game_name": gname, "game_id": ps.game_id, "cover_url": await self.client.get_cover_url(ps.game_id),
                "duration_sec": dur_sec,
            }
        else:
            state_lbl = PERSONA_STATE_LABELS.get(ps.personastate, "离线")
            recent = await self.client.get_recently_played_games(target_sid, count=3)
            recent_str = ""
            if recent:
                top = "、".join(f"《{g.get('name', '?')}》({round(int(g.get('playtime_2weeks', 0)) / 60, 1)}h)" for g in recent[:3])
                recent_str = f"\n近期常玩：{top}"
                subtitle = f"近期常玩：{top}"
            priv_hint = _privacy_warning(ps.visibility)
            if priv_hint and not subtitle:
                subtitle = "该账号个人资料/游戏详情未设为公开"
            text = f"👤 {name} 当前状态：{state_lbl}（未在游戏中）。{recent_str}{priv_hint}"
            row = {
                "player_name": name, "steam_id": target_sid, "avatar_url": avatar_url,
                "personastate": ps.personastate, "status_text": state_lbl, "last_logoff": ps.last_logoff,
            }

        img_ref: str | None = None
        if self.renderer.has_html_renderer:
            img_ref, _ = await self.renderer.render_player_list({
                "title": f"{name} 在干嘛？", "subtitle": subtitle, "is_single": True, "updated_at": now_ts, "players": [row],
            })
        return _attach_image({"ok": True, "text": text}, img_ref)

    async def cmd_playing(self, event: Any) -> dict[str, Any]:
        _, gid, _, _ = _event_context(event)
        if not gid:
            return {"ok": False, "text": "请在群聊中使用 /steam 游玩，或使用 /steam 状态 [SteamID] 查询指定玩家。"}
        players = await asyncio.to_thread(self.poller.get_active_players_view, group_id=gid)
        unknown = await asyncio.to_thread(self.poller.unknown_count, gid)
        if not players and unknown:
            return {"ok": True, "text": f"本群有 {unknown} 位玩家的 Steam 状态暂时未知，暂无已确认的游玩记录。"}
        if not players:
            return {"ok": True, "text": "本群目前没有正在游玩 Steam 游戏的监控玩家。"}
        lines = [f"🎮 本群当前正在游玩（{len(players)} 人）："]
        for p in players:
            lines.append(f"• {p['player_name']} — 《{p['game_name']}》（已玩 {p['duration_text']}）")
        img_ref: str | None = None
        if self.renderer.has_html_renderer:
            img_ref, _ = await self.renderer.render_player_list({
                "title": "本群当前正在游玩",
                "group_label": f"群 {_display_group_label(gid)}" if gid else "",
                "is_single": False, "updated_at": time.time(), "players": players,
            })
        return _attach_image({"ok": True, "text": "\n".join(lines), "count": len(players)}, img_ref)

    async def cmd_stats(self, event: Any, period: str = "今日") -> dict[str, Any]:
        _, gid, _, _ = _event_context(event)
        if not gid:
            return {"ok": False, "text": "请在群聊中使用 /steam 统计查看本群游玩时长榜。"}
        start_day, end_day, label, date_label = parse_rank_period(period)
        sids = await asyncio.to_thread(self.store.list_group_players, gid) if gid else None
        w_start, _ = natural_day_bounds(start_day)
        _, w_end = natural_day_bounds(end_day)
        closed = await asyncio.to_thread(self.store.list_play_sessions_in_window, w_start, w_end, steam_ids=sids)
        active = await asyncio.to_thread(self.store.list_active_sessions)
        legacy = await asyncio.to_thread(self.store.list_legacy_daily_in_window, start_day, end_day, steam_ids=sids)
        now_ts = time.time()
        ranked = aggregate_playtime_window(
            closed, active, legacy, start_day=start_day, end_day=end_day, now_ts=now_ts, target_sids=sids
        )
        if not ranked:
            return {"ok": True, "text": f"📊 {label}（{date_label}）暂无游玩时长记录。"}
        entries = await enrich_rank_entries(
            ranked, store=self.store, client=self.client, last_statuses=self.poller.last_statuses, limit=15
        )
        lines = [f"📊 Steam {label}游玩时长榜（{date_label}）："]
        for e in entries:
            lines.append(f"{e['rank']}. {e['player_name']} — {format_duration(e['total_seconds'])}（主打《{e['top_game_name']}》）")
        img_ref: str | None = None
        if self.renderer.has_html_renderer:
            img_ref, _ = await self.renderer.render_rank({
                "title": f"Steam {label}游玩时长榜",
                "date_label": date_label,
                "group_label": f"群 {_display_group_label(gid)}" if gid else "全群汇总",
                "player_count": len(ranked),
                "total_seconds": sum(float(r["total_seconds"]) for r in ranked),
                "timestamp": now_ts,
                "entries": entries,
            })
        return _attach_image({"ok": True, "text": "\n".join(lines), "count": len(ranked)}, img_ref)

    cmd_rank = cmd_stats

    async def cmd_achievements(self, event: Any, target_raw: str) -> dict[str, Any]:
        _, gid, sender_id, _ = _event_context(event)
        target_sid = ""
        if at_qq := _extract_at_from_event(event, target_raw):
            b = await asyncio.to_thread(self.store.find_binding_by_qq, at_qq)
            if not b:
                return {"ok": False, "text": "该群友尚未绑定 Steam 账号。"}
            target_sid = b.steam_id
        elif target_raw.strip():
            target_sid = (await self.client.resolve_steam_input(target_raw.strip())) or ""
            if not target_sid:
                return {"ok": False, "text": f"无法解析目标玩家「{target_raw.strip()}」，请指定 @群友 或有效 SteamID。"}
        elif sender_id:
            b = await asyncio.to_thread(self.store.find_binding_by_qq, sender_id)
            if b:
                target_sid = b.steam_id
        if not target_sid and not gid:
            return {"ok": False, "text": "私聊查询成就请先绑定 Steam 账号，或使用 /steam 成就 <SteamID> 指定玩家。"}
        events = await asyncio.to_thread(
            self.store.list_achievement_events,
            steam_id=target_sid,
            group_id="" if target_sid else gid,
            limit=10,
        )
        if not events:
            return {"ok": True, "text": "🏆 暂无记录在案的 Steam 成就解锁动态（需在配置中开启成就轮询）。"}
        lines = ["🏆 近期 Steam 成就动态："]
        for ev in events[:10]:
            pct = f" ({ev.global_percent:.1f}%)" if ev.global_percent is not None else ""
            lines.append(f"• {ev.player_name or ev.steam_id} 在《{ev.game_name}》解锁「{ev.display_name}」{pct}")
        img_ref: str | None = None
        if self.renderer.has_html_renderer:
            first = events[0]
            unique_sids = {e.steam_id for e in events[:10]}
            unique_gids = {e.game_id for e in events[:10]}
            single_player = len(unique_sids) == 1
            single_game = len(unique_gids) == 1
            binding = await asyncio.to_thread(self.store.get_binding, first.steam_id) if single_player else None
            ach_items: list[dict[str, Any]] = []
            for ev in events[:10]:
                desc = ev.description
                if not single_player or not single_game:
                    prefix = f"{ev.player_name or ev.steam_id} · 《{ev.game_name}》"
                    desc = f"{prefix} — {desc}" if desc else prefix
                ach_items.append({
                    "display_name": ev.display_name, "description": desc, "icon": ev.icon_url, "percent": ev.global_percent,
                })
            img_ref, _ = await self.renderer.render_achievement({
                "player_name": (first.player_name or first.steam_id) if single_player else "群友近期成就动态",
                "avatar_url": binding.last_avatar_url if binding else "",
                "game_name": first.game_name if single_game else f"{first.game_name} 等 {len(unique_gids)} 款游戏",
                "appid": first.game_id if single_game else "",
                "cover_url": await self.client.get_cover_url(first.game_id),
                "timestamp": first.unlocked_at,
                "achievements": ach_items,
            })
        return _attach_image({"ok": True, "text": "\n".join(lines), "count": len(events)}, img_ref)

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

    async def tool_query_steam_playing(
        self,
        *,
        group_id: str = "",
        umo: str = "",
        include_all: bool = False,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """Implementation for @filter.llm_tool('query_steam_playing')."""
        effective_all = bool(include_all and is_admin)
        scoped = "" if effective_all else derive_scoped_group_id(umo, group_id)
        if not effective_all and not scoped:
            return {
                "ok": True,
                "scope_group": "private",
                "playing_count": 0,
                "playing": [],
                "recent_sessions": [],
                "last_poll_at": self.poller.last_poll_at,
            }
        players = await asyncio.to_thread(self.poller.get_active_players_view, group_id=scoped)
        if not players and group_id and group_id != scoped and not effective_all:
            players = await asyncio.to_thread(self.poller.get_active_players_view, group_id=group_id)
        recent_sessions, _ = await asyncio.to_thread(self.store.list_play_sessions, group_id=scoped, limit=5)

        safe_playing = [
            {
                "player_name": p.get("player_name") or "",
                "game_id": p.get("game_id") or "",
                "game_name": p.get("game_name") or "",
                "started_at": p.get("started_at"),
                "duration_sec": p.get("duration_sec", 0.0),
                "duration_text": p.get("duration_text") or "",
            }
            for p in players
        ]
        safe_recent: list[dict[str, Any]] = []
        for s in recent_sessions:
            binding = await asyncio.to_thread(self.store.get_binding, s.steam_id)
            safe_recent.append(
                {
                    "player_name": binding.display_name if binding else "未知玩家",
                    "game_id": s.game_id,
                    "game_name": s.game_name,
                    "started_at": float(s.started_at),
                    "ended_at": float(s.ended_at),
                    "duration_sec": float(s.duration_sec),
                    "duration_min": round(float(s.duration_sec) / 60.0, 1),
                }
            )
        return {
            "ok": True,
            "scope_group": "global" if effective_all else scoped,
            "playing_count": len(safe_playing),
            "unknown_count": await asyncio.to_thread(self.poller.unknown_count, scoped),
            "status_note": "只列已确认的玩家，未知不代表离线。",
            "playing": safe_playing,
            "recent_sessions": safe_recent,
            "last_poll_at": self.poller.last_poll_at,
        }
