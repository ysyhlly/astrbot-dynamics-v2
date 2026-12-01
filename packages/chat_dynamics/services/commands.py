"""Chat commands (/群间, /群间帮助, /dynamics, /dynamics_stop) and Commands/LLM-Tools catalog."""

from __future__ import annotations

import math
import time
from typing import Any

from ..store import TokenUsageStore
from .admin_ops import build_health_snapshot, load_group_profiles, save_group_profile, toggle_group_scope
from .scheduler import CoreDialogueScheduler

_PRESENCE_ALIASES = {"隐身": "ghost", "安静": "ghost", "懂事": "sensible", "自然": "sensible", "活跃": "lively"}

_OFFICIAL_COMMANDS: dict[str, list[dict[str, Any]]] = {
    "chat_dynamics": [
        {"command": "/群间", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群间 [自检]", "description": "查看群间生态状态卡；管理员加「自检」输出健康诊断"},
        {"command": "/群间帮助", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群间帮助", "description": "查看群间功能与常用指令说明"},
        {"command": "/dynamics_stop", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/dynamics_stop", "description": "停止并清空自己尚未发出的碎发待发队列"},
        {"command": "/dynamics", "plugin_id": "chat_dynamics", "permission": "admin", "usage": "/dynamics status|why|on|off|presence|shadow|cool|uncool|reset", "description": "群聊调度管理（状态监控、排障透镜、开关接管、分寸、冷却、重置）"},
    ],
    "dynamics_memory": [
        {"command": "/记忆", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/记忆 [关键词]", "description": "查看或检索本群长期记忆与状态"},
        {"command": "/群史", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/群史 [小传|列传|群梗]", "description": "查看群史卷册、成员传记与群梗词典"},
        {"command": "/学习状态", "plugin_id": "dynamics_memory", "permission": "admin", "usage": "/学习状态", "description": "查看社交与表达学习特征及待审核队列"},
    ],
    "dynamics_world": [
        {"command": "/世界", "plugin_id": "dynamics_world", "permission": "all", "usage": "/世界 [日程|作品|明信片|见闻]", "description": "查看角色时钟、今日日程、手写作品、明信片与见闻阅读"},
    ],
    "visual_media": [
        {"command": "/表情", "plugin_id": "visual_media", "permission": "all", "usage": "/表情 [搜索词]", "description": "检索表情包库或触发视觉工坊功能"},
    ],
}

_OFFICIAL_LLM_TOOLS: dict[str, list[dict[str, str]]] = {
    "dynamics_memory": [
        {"name": "memory_search", "plugin_id": "dynamics_memory", "description": "混合检索本群长期记忆与证据溯源"},
        {"name": "memory_store", "plugin_id": "dynamics_memory", "description": "记录重要事实或约定到长期记忆"},
        {"name": "chronicle_lookup", "plugin_id": "dynamics_memory", "description": "查询群聊史记事件、传记与群梗"},
    ],
    "dynamics_world": [
        {"name": "world_status", "plugin_id": "dynamics_world", "description": "读取角色当前时钟、心情、天气、位置与日程"},
        {"name": "world_postcard", "plugin_id": "dynamics_world", "description": "拍摄角色当前场景的实景/3D 明信片"},
        {"name": "horizons_notes", "plugin_id": "dynamics_world", "description": "查询角色近期阅读笔记与兴趣话题"},
    ],
    "visual_media": [
        {"name": "visual_search_stickers", "plugin_id": "visual_media", "description": "按语义与标签搜索本地表情包库"},
        {"name": "visual_send_sticker", "plugin_id": "visual_media", "description": "按 ID 附带发送指定表情包"},
        {"name": "visual_generate_image", "plugin_id": "visual_media", "description": "结合角色参考图生成新图片"},
        {"name": "visual_edit_image", "plugin_id": "visual_media", "description": "基于原图与参考图进行多模态修图"},
    ],
}


def build_commands_catalog(hub: Any, context: Any = None) -> dict[str, Any]:
    """Return active Dynamics chat commands and registered LLM tools across loaded plugins."""
    caps = hub.get_capabilities_payload()
    loaded_ids = [str(p["plugin_id"]) for p in caps.get("plugins", [])]
    loaded_set = set(loaded_ids)

    commands: list[dict[str, Any]] = []
    llm_tools: list[dict[str, str]] = []
    seen_tools: set[str] = set()

    for pid in loaded_ids:
        commands.extend(_OFFICIAL_COMMANDS.get(pid, ()))
        for tool in _OFFICIAL_LLM_TOOLS.get(pid, ()):
            llm_tools.append(dict(tool))
            seen_tools.add(tool["name"])

    # Discover any live AstrBot-registered tools on context (e.g. from 3rd-party plugins).
    prov_mgr = getattr(context, "provider_manager", None) if context is not None else None
    tool_mgr = getattr(prov_mgr, "llm_tools", None)
    func_list = getattr(tool_mgr, "func_list", None)
    if isinstance(func_list, list):
        for tool in func_list:
            name = str(getattr(tool, "name", "") or "").strip()
            if not name or name in seen_tools:
                continue
            if any(name.startswith(p) for p in ("dynamics_", "memory_", "chronicle_", "world_", "horizons_", "visual_")):
                desc = str(getattr(tool, "description", "") or "").strip()
                owner = next((p for p in loaded_set if p.split("_")[-1] in name), "chat_dynamics")
                llm_tools.append({"name": name, "plugin_id": owner, "description": desc or name})
                seen_tools.add(name)

    return {
        "commands": commands,
        "llm_tools": llm_tools,
        "total_commands": len(commands),
        "total_llm_tools": len(llm_tools),
    }


def _is_admin(event: Any) -> bool:
    fn = getattr(event, "is_admin", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


async def handle_qunjian_command(
    scheduler: CoreDialogueScheduler,
    token_store: TokenUsageStore,
    event: Any,
    subcommand: str = "",
) -> str:
    sub = str(subcommand or "").strip().lower()
    is_admin = _is_admin(event)
    if sub in {"自检", "health", "check", "diag"}:
        if not is_admin:
            return "仅管理员可使用 `/群间 自检`。"
        health = build_health_snapshot(scheduler)
        today = token_store.today_summary()
        warns = [w["message"] for w in health["warnings"]]
        lines = [
            "🩺 【群间 v2 系统自检报告】",
            f"• 总体健康：{'正常' if health['healthy'] else '存在熔断告警'}",
            f"• 已加载模块：{len(health['plugins'])} 个（{', '.join(p['title'] for p in health['plugins'])}）",
            f"• 活跃会话：{health['sessions']['total']}（冷却中 {health['sessions']['cooling']} / 碎发积压 {health['sessions']['pending_fragments']}）",
            f"• 并发预算：活跃 {health['budget']['active']}/{health['budget']['capacity']} | 排队 {health['budget']['queued']} | 熔断 {len(health['open_slot_circuits'])}",
            f"• 今日 Token：{today['today_tokens']} tokens（{today['today_calls']} 次调用）",
        ]
        if warns:
            lines.append("• 配置提醒：" + "；".join(warns))
        return "\n".join(lines)

    caps = scheduler.hub.get_capabilities_payload()
    group_id = str(event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "")
    enabled = scheduler.config.is_scope_enabled(group_id, is_private=not bool(group_id))
    plugins_str = " / ".join(p["title"] for p in caps.get("plugins", [])) or "群间核心"
    lines = [
        "🌿 【群间 · Chat Dynamics v2】",
        f"• 当前群接管：{'已开启' if enabled else '未开启'}（分寸：{scheduler.config.presence_knob}）",
        f"• 已协同插件：{plugins_str}",
        "• 成员可用：`/dynamics_stop`（停止自己的待发回复） · `/群间帮助`",
    ]
    if is_admin:
        lines.append("• 管理员可用：`/dynamics status|why|on|off|presence|shadow|cool|uncool|reset` · `/群间 自检`")
    return "\n".join(lines)


async def handle_dynamics_stop(scheduler: CoreDialogueScheduler, event: Any) -> str:
    group_id = str(event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "")
    is_private = not bool(group_id)
    if not scheduler.config.is_scope_enabled(group_id, is_private=is_private):
        return "当前会话尚未开启群间对话调度，没有需要停止的待发回复。"
    umo = str(getattr(event, "unified_msg_origin", "") or f"group:{group_id}")
    user_id = str(event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "")
    if not user_id:
        return "无法识别当前成员 ID。"
    had = await scheduler.debounce.discard_user(umo, user_id)
    return "已停止并清空你尚未发送的待发队列。" if had else "已确认：当前没有待发给你的碎发内容。"


async def handle_dynamics_admin(
    scheduler: CoreDialogueScheduler,
    token_store: TokenUsageStore,
    event: Any,
    action: str = "status",
    param: str = "",
) -> str:
    if not _is_admin(event):
        return "仅管理员可使用 `/dynamics` 指令。"
    group_id = str(event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "")
    if not group_id:
        return "此命令仅在群聊中有效。"
    umo = str(getattr(event, "unified_msg_origin", "") or f"group:{group_id}")
    act = str(action or "status").strip().lower()
    arg = str(param or "").strip()

    if act == "status":
        sess = scheduler._sessions.get(umo)
        tm = scheduler.vibe.get_telemetrics(umo)
        mode = scheduler.vibe.get_mode(umo).value
        profiles = load_group_profiles(scheduler)
        g_prof = profiles.get(group_id) or {}
        eff_p = g_prof.get("presence_knob") or scheduler.config.presence_knob
        eff_shadow = g_prof.get("shadow_mode", scheduler.config.shadow_mode)
        enabled = scheduler.config.is_scope_enabled(group_id)
        cool_rem = round(max(0.0, sess.cooldown_until - time.time()), 1) if sess else 0.0
        today = token_store.today_summary()
        return "\n".join(
            [
                "📊 【群聊动态状态监控】",
                f"• 本群接管：{'已开启' if enabled else '未开启'} | 氛围：{mode} | 速率：{tm.mpm} MPM",
                f"• 调度画像：分寸={eff_p} | 观察模式={'开' if eff_shadow else '关'}（{'本群独立覆写' if g_prof else '继承全局'}）",
                f"• 冷却剩余：{cool_rem}s | 活跃节点：{len(sess.dag.nodes) if sess else 0} | 碎发积压：{scheduler.debounce.pending_fragment_count(umo)}",
                f"• 累计轮次：{sess.turn_count if sess else 0} | 已回复：{sess.reply_count if sess else 0} | 今日 Token：{today['today_tokens']}",
            ]
        )

    if act == "why":
        try:
            limit = max(1, min(5, int(arg) if arg else 3))
        except ValueError:
            limit = 3
        rows = scheduler.store.recent_decisions(umo=umo, limit=limit)
        if not rows:
            return "🔍 【排障透镜】本群暂无近期参与决策记录。"
        lines = [f"🔍 【排障透镜 · 最近 {len(rows)} 条决策】"]
        for idx, r in enumerate(rows, 1):
            verdict = "回复" if r["should_reply"] else "静默"
            lines.append(
                f"{idx}. [{str(r['msg_id'])[:10]}] 结论={verdict} | 动作={r['action']} | 原因={r['reason']} | 置信={r['confidence']:.2f} ({r['backend']})"
            )
        return "\n".join(lines)

    if act in {"on", "off"}:
        desired = act == "on"
        toggle_group_scope(scheduler, group_id, desired)
        scheduler.store.record_audit(actor="command", domain="core", action="toggle_group", detail={"group_id": group_id, "enabled": desired})
        return "已为本群开启群间对话调度接管。" if desired else "已为本群暂停群间对话调度接管。"

    if act == "presence":
        clean_p = _PRESENCE_ALIASES.get(arg.lower(), arg.lower())
        if not clean_p:
            profiles = load_group_profiles(scheduler)
            cur_p = (profiles.get(group_id) or {}).get("presence_knob") or scheduler.config.presence_knob
            return f"当前本群分寸档位：{cur_p}。\n用法：/dynamics presence ghost|sensible|lively|reset"
        if clean_p in {"reset", "default", "全局"}:
            save_group_profile(scheduler, group_id, clear=True)
            return "已清除本群独立调度覆写，恢复继承全局设置。"
        if clean_p not in {"ghost", "sensible", "lively"}:
            return "分寸档位仅支持：ghost（隐身）| sensible（懂事）| lively（活跃）| reset（恢复全局）"
        save_group_profile(scheduler, group_id, presence_knob=clean_p)
        return f"已将本群独立分寸档位设为 {clean_p}。"

    if act == "shadow":
        low = arg.lower()
        if low in {"on", "1", "true", "开"}:
            save_group_profile(scheduler, group_id, shadow_mode=True)
            return "已为本群开启仅观察模式（记录决策与对话图，不发送回复）。"
        if low in {"off", "0", "false", "关"}:
            save_group_profile(scheduler, group_id, shadow_mode=False)
            return "已关闭本群仅观察模式，恢复正常发言。"
        return "用法：/dynamics shadow on|off"

    if act == "uncool":
        if umo in scheduler._sessions:
            await scheduler.set_cooldown(umo, 0.0)
        return "已立即解除本群的深度冷却期（对话图谱已保留）。"

    if act == "cool":
        default_min = float(scheduler.runtime_tuning.get("deep_cooling_minutes", 15.0))
        try:
            minutes = float(arg) if arg else default_min
            if not math.isfinite(minutes) or (minutes != 0.0 and not 1.0 <= minutes <= 180.0):
                raise ValueError
        except ValueError:
            return "冷却时间必须为 0（解除）或 1~180 之间的分钟数。"
        if minutes == 0.0:
            if umo in scheduler._sessions:
                await scheduler.set_cooldown(umo, 0.0)
            return "已立即解除本群深度冷却。"
        scheduler._get_or_create_session(umo, group_id=group_id)
        await scheduler.set_cooldown(umo, minutes * 60.0)
        return f"已为本群开启 {minutes:g} 分钟深度冷却期。"

    if act == "reset":
        await scheduler.reset_session(umo)
        return "已重置本群的对话图谱与防抖状态。"

    return (
        "【/dynamics 管理员指令帮助】\n"
        "• /dynamics status — 查看本群氛围、画像、冷却与今日 Token\n"
        "• /dynamics why [1-5] — 查看最近参与决策结论与原因\n"
        "• /dynamics on | off — 开启或暂停本群接管\n"
        "• /dynamics presence [ghost|sensible|lively|reset] — 设置本群独立分寸\n"
        "• /dynamics shadow [on|off] — 切换本群仅观察模式\n"
        "• /dynamics cool [分钟|0] | uncool — 开启或解除深度冷却\n"
        "• /dynamics reset — 重置本群对话图谱与状态"
    )
