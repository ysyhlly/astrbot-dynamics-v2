"""Full-schema config engine, Multi-Group Matrix, Turn Replay A/B Workbench, and Prompt X-Ray."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from ..models import CoreConfig, DecisionInput, GroupChatMode, PacedPlan, PacedSegment, RoomTelemetrics, RoutingResult
from ..sdk import ConfigSchemaManager, ReplyContext, ReplyDraft, ReplySentEvent
from .admin_ops import compute_config_warnings, load_group_profiles
from .pacer import BuiltinPacer, StyleShaper
from .scheduler import CoreDialogueScheduler

_SCHEMA_FILE = Path(__file__).resolve().parent.parent / "config_schema.json"
_CACHED_MGR: ConfigSchemaManager | None = None
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_BLOCK_HEADER_RE = re.compile(r"^\[([^\]]+)\]\n([\s\S]*)$")

_TAG_META: dict[str, tuple[str, str]] = {
    "memory": ("memory", "长期记忆召回"),
    "dynamics_memory": ("memory", "长期记忆召回"),
    "learning": ("learning", "社交与表达学习"),
    "dynamics_learning": ("learning", "社交与表达学习"),
    "chronicle": ("chronicle", "群聊史记与文化"),
    "world": ("world", "世界状态与角色时钟"),
    "dynamics_world": ("world", "世界状态与角色时钟"),
    "worldbook": ("world", "世界书词条注入"),
    "horizons": ("horizons", "见闻阅读与兴趣"),
    "visual": ("visual", "视觉工坊与表情策略"),
    "visual_media": ("visual", "视觉工坊与表情策略"),
    "dynamics_goal": ("core", "核心参与目标"),
}


def get_config_schema_manager() -> ConfigSchemaManager:
    global _CACHED_MGR
    if _CACHED_MGR is None:
        _CACHED_MGR = ConfigSchemaManager.from_file(_SCHEMA_FILE)
    return _CACHED_MGR


def load_full_core_config(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    """Load all ~142 schema-backed Core config keys merged with live CoreConfig."""
    mgr = get_config_schema_manager()
    stored = scheduler.store.get_kv("full_config", {})
    base = stored if isinstance(stored, dict) else {}
    merged = {**base, **scheduler.config.to_dict()}
    return mgr.normalize(merged)


def _sync_runtime_tuning(scheduler: CoreDialogueScheduler, cfg: dict[str, Any]) -> None:
    """Apply extended runtime knobs from all 142 schema keys to live scheduler components."""
    base_db = float(cfg.get("debounce_seconds", scheduler.config.debounce_seconds))
    ext_db = max(base_db, float(cfg.get("debounce_extended_cooldown", scheduler.config.extended_debounce_seconds)))
    cap_db = max(ext_db, float(cfg.get("debounce_max_cap", 12.0)))
    scheduler.debounce.configure(
        base_cooldown=base_db,
        extended_cooldown=ext_db,
        max_cap=cap_db,
        max_fragments=int(cfg.get("max_fragments", 32)),
    )
    scheduler.vibe.configure(
        window_seconds=float(cfg.get("telemetrics_window_seconds", 60.0)),
        fast_banter_enter_mpm=float(cfg.get("fast_banter_enter_mpm", 12.0)),
        chill_fade_enter_mpm=float(cfg.get("chill_fade_enter_mpm", 3.0)),
    )
    scheduler.router.configure(
        topic_window_seconds=float(cfg.get("topic_window_seconds", 900.0)),
        rerank_threshold=float(cfg.get("discussion_rerank_threshold", 0.65)),
        rerank_margin=float(cfg.get("discussion_rerank_margin", 0.10)),
        rerank_timeout=float(cfg.get("topic_reranker_timeout", 6.0)),
        llm_timeout=float(cfg.get("discussion_llm_timeout", 4.0)),
        enabled=bool(cfg.get("conversation_router_enabled", True)),
    )
    dec_timeout = float(
        cfg.get("jev_timeout", 6.0)
        if cfg.get("participation_backend") == "jev"
        else cfg.get("decision_llm_timeout", 6.0)
    )
    scheduler.decider.configure(
        backend=str(cfg.get("participation_backend") or scheduler.config.participation_backend),
        decision_provider=str(cfg.get("decision_provider") or ""),
        decision_llm_provider=str(cfg.get("decision_llm_provider") or ""),
        timeout=min(dec_timeout, float(cfg.get("decision_timeout", 8.0))),
        reply_probability_threshold=float(cfg.get("reply_probability_threshold", 70.0)),
        min_confidence=float(cfg.get("jev_min_confidence", 0.60)),
        decision_prompt=str(cfg.get("decision_prompt") or ""),
    )
    scheduler.pacer.configure(
        chars_per_second=float(cfg.get("chars_per_second", 20.0)),
        base_thinking_delay=float(cfg.get("base_thinking_delay", 0.8)),
        inter_burst_interval=float(cfg.get("inter_burst_interval", 1.2)),
        max_fragments=int(cfg.get("max_fragments", 6)),
        max_fragment_chars=int(cfg.get("max_fragment_chars", 120)),
        strip_markdown_in_banter=bool(cfg.get("strip_markdown_in_banter", True)),
    )
    scheduler.runtime_tuning.update(
        {
            "reply_prompt": str(cfg.get("reply_prompt") or "").strip(),
            "peer_bot_ids": [str(x).strip() for x in (cfg.get("peer_bot_ids") or ()) if str(x).strip()],
            "peer_bot_max_rounds": max(1, int(cfg.get("peer_bot_max_rounds", 3))),
            "proactive_quota_enabled": bool(cfg.get("proactive_quota_enabled", True)),
            "proactive_quota_per_hour": max(1, int(cfg.get("proactive_quota_per_hour", 2))),
            "deep_cooling_minutes": max(1.0, float(cfg.get("deep_cooling_minutes", 15.0))),
            "reply_timeout": max(5.0, float(cfg.get("reply_timeout", 60.0))),
            "command_prefix": str(cfg.get("command_prefix") or "/").strip() or "/",
        }
    )


def save_full_core_config(scheduler: CoreDialogueScheduler, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge partial config patch across all 142 keys, persist, and sync live Core runtime."""
    mgr = get_config_schema_manager()
    current = load_full_core_config(scheduler)
    updated = mgr.merge_patch(current, patch)
    scheduler.store.set_kv("full_config", updated)
    scheduler.apply_config(CoreConfig.from_mapping(updated), persist=True)
    _sync_runtime_tuning(scheduler, updated)
    return updated


def reset_full_core_config(
    scheduler: CoreDialogueScheduler,
    *,
    group_id: str | None = None,
    include_profiles: bool = False,
) -> dict[str, Any]:
    """Reset one config group (by `group_id`) or all groups back to schema defaults."""
    mgr = get_config_schema_manager()
    current = load_full_core_config(scheduler)
    updated = mgr.reset_group(current, group_id or None)
    scheduler.store.set_kv("full_config", updated)
    scheduler.apply_config(CoreConfig.from_mapping(updated), persist=True)
    _sync_runtime_tuning(scheduler, updated)
    if include_profiles and not group_id:
        scheduler.store.set_kv("group_profiles", {})
    return {
        "ok": True,
        "group_id": group_id or "",
        **mgr.to_api_payload(updated),
        "group_profiles": load_group_profiles(scheduler),
        "warnings": compute_config_warnings(scheduler.config),
    }


def build_group_matrix(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    """Multi-group status matrix combining live sessions, persisted sessions, and configured groups."""
    now = time.time()
    profiles = load_group_profiles(scheduler)
    cfg = scheduler.config

    # Map group_id -> live UMOSession (prefer most recently active UMO per group).
    live_by_group: dict[str, Any] = {}
    for sess in sorted(scheduler._sessions.values(), key=lambda s: s.last_activity, reverse=True):
        gid = sess.group_id or sess.umo
        if gid not in live_by_group:
            live_by_group[gid] = sess

    persisted_by_group: dict[str, dict[str, Any]] = {}
    for row in scheduler.store.list_sessions(limit=200).get("items", []):
        gid = str(row.get("group_id") or row.get("umo") or "").strip()
        if gid and gid not in persisted_by_group:
            persisted_by_group[gid] = row

    all_groups = sorted(
        set(live_by_group)
        | set(persisted_by_group)
        | set(cfg.takeover_groups)
        | set(cfg.exclude_groups)
        | set(profiles)
    )

    items: list[dict[str, Any]] = []
    for gid in all_groups:
        live = live_by_group.get(gid)
        persisted = persisted_by_group.get(gid)
        prof = profiles.get(gid) if isinstance(profiles.get(gid), dict) else None
        is_private = bool(live.is_private) if live is not None else False
        umo = live.umo if live is not None else str((persisted or {}).get("umo") or f"group:{gid}")
        tm = scheduler.vibe.get_telemetrics(umo, now=now) if live is not None else RoomTelemetrics()
        vibe = scheduler.vibe.get_mode(umo, now=now).value if live is not None else str((persisted or {}).get("vibe_mode") or GroupChatMode.CHILL_FADE.value)
        turns = int(live.turn_count if live is not None else (persisted or {}).get("turn_count", 0))
        replies = int(live.reply_count if live is not None else (persisted or {}).get("reply_count", 0))
        cooldown_until = float(live.cooldown_until if live is not None else (persisted or {}).get("cooldown_until", 0.0))
        cooldown_rem = round(max(0.0, cooldown_until - now), 1)
        eff_presence = str(prof.get("presence_knob")) if prof and prof.get("presence_knob") else cfg.presence_knob
        eff_shadow = bool(prof["shadow_mode"]) if prof and "shadow_mode" in prof else cfg.shadow_mode
        rate_series = scheduler.vibe.get_rate_series(umo, buckets=12, now=now) if live is not None else [0] * 12

        items.append(
            {
                "group_id": gid,
                "umo": umo,
                "takeover_enabled": cfg.is_scope_enabled(gid, is_private=is_private),
                "presence_knob": eff_presence,
                "vibe_mode": vibe,
                "msg_per_min": tm.mpm,
                "turns": turns,
                "replies": replies,
                "reply_rate": round(replies / turns, 3) if turns > 0 else 0.0,
                "cooldown_remaining_s": cooldown_rem,
                "shadow_mode": eff_shadow,
                "has_override": prof is not None,
                "profile_override": prof,
                "rate_series": rate_series,
                "live": live is not None,
            }
        )

    items.sort(key=lambda r: (not r["live"], not r["takeover_enabled"], -r["turns"], r["group_id"]))
    return {
        "items": items,
        "total": len(items),
        "summary": {
            "total_groups": len(items),
            "enabled_groups": sum(1 for r in items if r["takeover_enabled"]),
            "active_sessions": sum(1 for r in items if r["live"]),
            "cooling_groups": sum(1 for r in items if r["cooldown_remaining_s"] > 0),
        },
    }


async def _evaluate_side(
    scheduler: CoreDialogueScheduler,
    *,
    cfg_map: dict[str, Any],
    text: str,
    umo: str,
    user_id: str,
    mode: GroupChatMode,
    tm: RoomTelemetrics,
    history: list[dict[str, Any]],
    explicit_mention: bool,
    explicit_reply_to_bot: bool,
    sample_reply: str,
) -> dict[str, Any]:
    presence = str(cfg_map.get("presence_knob") or "sensible").strip().lower()
    if presence not in {"ghost", "sensible", "lively"}:
        presence = "sensible"
    shadow_mode = bool(cfg_map.get("shadow_mode", False))
    bot_names = tuple(str(x) for x in (cfg_map.get("bot_names") or ()) if str(x).strip())
    sess = scheduler._sessions.get(umo)

    routing = RoutingResult(
        bot_is_addressee=explicit_mention or explicit_reply_to_bot,
        explicit_mention=explicit_mention,
        explicit_reply_to_bot=explicit_reply_to_bot,
        addressee_confidence=1.0 if (explicit_mention or explicit_reply_to_bot) else 0.0,
        reason="replay_explicit" if (explicit_mention or explicit_reply_to_bot) else "replay_ambient",
    )
    inp = DecisionInput(
        umo=umo,
        group_id=sess.group_id if sess is not None else "replay",
        user_id=user_id,
        sender_name=user_id,
        text=text,
        msg_id="replay_msg",
        persona_id=sess.persona_id if sess is not None else "",
        vibe_mode=mode,
        telemetrics=tm,
        routing=routing,
        recent_history=history,
        explicit_mention=explicit_mention,
        explicit_reply_to_bot=explicit_reply_to_bot,
        presence_knob=presence,
        bot_names=bot_names,
    )
    decision = await scheduler._invoke_decider(inp, "replay_msg")
    dec_dict = decision.to_dict()
    prob_threshold = max(0.0, min(1.0, float(cfg_map.get("reply_probability_threshold", 70.0)) / 100.0))
    if dec_dict["should_reply"] and not explicit_mention and dec_dict["join_probability"] < prob_threshold:
        dec_dict["should_reply"] = False
        dec_dict["action"] = "ignore"
        dec_dict["reason"] = "below_probability_threshold"

    debounce_ms = 0 if explicit_mention else int(round(float(cfg_map.get("debounce_seconds", 3.5)) * 1000))
    cps = max(1.0, float(cfg_map.get("chars_per_second", 20.0)))
    temp_pacer = BuiltinPacer(
        style_shaper=StyleShaper(strip_markdown_in_banter=bool(cfg_map.get("strip_markdown_in_banter", True))),
        chars_per_second=cps,
        base_thinking_delay=max(0.0, float(cfg_map.get("base_thinking_delay", 0.8))),
        inter_burst_interval=max(0.0, float(cfg_map.get("inter_burst_interval", 1.2))),
    )
    max_frags = max(1, min(10, int(cfg_map.get("max_fragments", 6))))
    max_chars = max(30, min(500, int(cfg_map.get("max_fragment_chars", 120))))

    timeline: list[dict[str, Any]] = []
    total_ms = debounce_ms
    if dec_dict["should_reply"] and not shadow_mode:
        frags = temp_pacer.shape_and_fragment(sample_reply, mode, max_fragments=max_frags, max_fragment_chars=max_chars)
        plan = temp_pacer(text=sample_reply, mode=mode, input_text=text, mpm=tm.mpm, max_fragments=max_frags)
        segs = plan.segments if len(plan.segments) == len(frags) else plan.segments
        for seg in segs:
            delay_ms = int(round(seg.delay_seconds * 1000))
            typing_ms = int(round((len(seg.text) / cps) * 1000))
            total_ms += delay_ms
            timeline.append({"text": seg.text, "delay_ms": delay_ms, "typing_ms": typing_ms})

    return {
        "decision": dec_dict,
        "routing": routing.to_dict(),
        "shadow_blocked": bool(dec_dict["should_reply"] and shadow_mode),
        "debounce_ms": debounce_ms,
        "timeline": timeline,
        "total_ms": total_ms,
    }


async def run_turn_replay(scheduler: CoreDialogueScheduler, payload: dict[str, Any]) -> dict[str, Any]:
    """Side-by-side `current` vs `draft` replay evaluation + segmented pacing timeline."""
    text = str(payload.get("text") or "").strip()
    umo = str(payload.get("umo") or "").strip()
    user_id = str(payload.get("user_id") or "tester").strip()
    decision_id = payload.get("decision_id")

    if not text and decision_id is not None:
        row = scheduler.store.fetchone("SELECT * FROM decision_log WHERE id = ?", (int(decision_id),))
        if row is None:
            raise KeyError(f"未找到决策记录 #{decision_id}。")
        umo = umo or str(row.get("umo") or "")
        user_id = str(row.get("user_id") or user_id)
        sess_ref = scheduler._sessions.get(umo)
        node = sess_ref.dag.nodes.get(str(row.get("msg_id") or "")) if sess_ref else None
        text = node.text if node is not None else f"[历史消息 {row.get('msg_id', '')}]"

    if not text:
        raise ValueError("回放消息 'text' 不能为空。")
    umo = umo or "replay:sandbox"
    sess = scheduler._sessions.get(umo)
    raw_mode = str(payload.get("vibe_mode") or "").strip().lower()
    try:
        mode = GroupChatMode(raw_mode) if raw_mode else (scheduler.vibe.get_mode(umo) if sess else GroupChatMode.CHILL_FADE)
    except ValueError:
        mode = GroupChatMode.CHILL_FADE

    tm = scheduler.vibe.get_telemetrics(umo) if sess else RoomTelemetrics(mpm=6.0, sample_size=4)
    history = [
        {"id": n.msg_id, "user_id": n.user_id, "text": n.text[:240]}
        for n in (sess.dag.get_recent_nodes(8) if sess else ())
    ]
    explicit_mention = bool(payload.get("explicit_mention", False))
    explicit_reply = bool(payload.get("explicit_reply_to_bot", False))
    sample_reply = str(
        payload.get("sample_reply")
        or "收到啦，这边刚看了一下上下文。我觉得这个方向挺靠谱的，晚点我们再补一下细节就好。"
    ).strip()

    mgr = get_config_schema_manager()
    current_cfg = load_full_core_config(scheduler)
    draft_patch = payload.get("draft_config") if isinstance(payload.get("draft_config"), dict) else {}
    draft_cfg = mgr.merge_patch(current_cfg, draft_patch)

    cur_res = await _evaluate_side(
        scheduler, cfg_map=current_cfg, text=text, umo=umo, user_id=user_id, mode=mode,
        tm=tm, history=history, explicit_mention=explicit_mention, explicit_reply_to_bot=explicit_reply,
        sample_reply=sample_reply,
    )
    draft_res = await _evaluate_side(
        scheduler, cfg_map=draft_cfg, text=text, umo=umo, user_id=user_id, mode=mode,
        tm=tm, history=history, explicit_mention=explicit_mention, explicit_reply_to_bot=explicit_reply,
        sample_reply=sample_reply,
    )
    changed = (
        cur_res["decision"]["should_reply"] != draft_res["decision"]["should_reply"]
        or cur_res["decision"]["action"] != draft_res["decision"]["action"]
        or cur_res["debounce_ms"] != draft_res["debounce_ms"]
        or len(cur_res["timeline"]) != len(draft_res["timeline"])
        or cur_res["total_ms"] != draft_res["total_ms"]
    )
    return {
        "input": {"text": text, "umo": umo, "vibe_mode": mode.value, "explicit_mention": explicit_mention},
        "current": cur_res,
        "draft": draft_res,
        "changed": changed,
    }


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    words = len(_WORD_RE.findall(text))
    other = max(0, len(text) - cjk - words * 4)
    return max(1, int(round(cjk * 0.72 + words * 1.25 + other * 0.35)))


def _classify_block(raw_block: str, idx: int) -> tuple[str, str, str, str]:
    m = _BLOCK_HEADER_RE.match(raw_block.strip())
    tag = m.group(1).strip() if m else f"block_{idx}"
    content = m.group(2).strip() if m else raw_block.strip()
    low = tag.lower()
    if low in _TAG_META:
        source, title = _TAG_META[low]
        return source, tag, title, content
    for prefix, (src, ttl) in (
        ("memory", ("memory", "长期记忆召回")),
        ("learn", ("learning", "社交与表达学习")),
        ("chronicle", ("chronicle", "群聊史记与文化")),
        ("world", ("world", "世界与角色状态")),
        ("horizon", ("horizons", "见闻阅读与兴趣")),
        ("visual", ("visual", "视觉与表情策略")),
        ("sticker", ("visual", "表情包策略")),
    ):
        if prefix in low:
            return src, tag, ttl, content
    return "extension", tag, tag, content


async def run_peek_context(scheduler: CoreDialogueScheduler, payload: dict[str, Any]) -> dict[str, Any]:
    """Execute real `before_reply_context` middleware pipeline and break down injected blocks & tokens."""
    umo = str(payload.get("umo") or "").strip()
    if not umo:
        raise ValueError("参数 'umo' 不能为空。")
    sess = scheduler._sessions.get(umo)
    group_id = str(payload.get("group_id") or (sess.group_id if sess else umo.split(":")[-1])).strip()
    persona_id = str(payload.get("persona_id") or (sess.persona_id if sess else "")).strip()
    query = str(payload.get("query") or "大家最近在聊什么？").strip()
    sender_id = str(payload.get("sender_id") or "peek_admin").strip()
    sender_name = str(payload.get("sender_name") or "管理员透视").strip()
    history = [
        {"id": n.msg_id, "user_id": n.user_id, "text": n.text[:240]}
        for n in (sess.dag.get_recent_nodes(10) if sess else ())
    ]
    ctx = ReplyContext(
        umo=umo,
        group_id=group_id,
        persona_id=persona_id,
        trigger_text=query,
        sender_id=sender_id,
        sender_name=sender_name,
        history=history,
        extra={"peek_mode": True, "vibe_mode": scheduler.vibe.get_mode(umo).value if sess else "chill_fade"},
    )
    ctx = await scheduler.hub.bus.run_middleware("before_reply_context", ctx)

    parsed: list[dict[str, Any]] = []
    total_chars = 0
    total_tokens = 0
    for idx, raw_block in enumerate(ctx.system_blocks):
        if not raw_block or not raw_block.strip():
            continue
        source, tag, title, content = _classify_block(raw_block, idx)
        chars = len(content)
        est = _estimate_tokens(content)
        total_chars += chars
        total_tokens += est
        parsed.append(
            {
                "source": source,
                "tag": tag,
                "title": title,
                "content": content,
                "chars": chars,
                "est_tokens": est,
            }
        )

    for block in parsed:
        block["share_pct"] = round((block["est_tokens"] / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0

    return {
        "umo": umo,
        "group_id": group_id,
        "persona_id": persona_id,
        "query": query,
        "blocks": parsed,
        "block_count": len(parsed),
        "total_chars": total_chars,
        "total_est_tokens": total_tokens,
    }


async def dispatch_proactive_outreach(
    scheduler: CoreDialogueScheduler,
    *,
    umo: str,
    text: str,
    group_id: str = "",
    persona_id: str = "",
    reason: str = "proactive_outreach",
) -> dict[str, Any]:
    """Safe proactive outreach delivery enforcing scope, cooldown, hourly quota, and pacing."""
    clean = (text or "").strip()
    if not clean:
        raise ValueError("主动外联内容 'text' 不能为空。")
    gid = group_id or umo.split(":")[-1]
    is_private = not bool(group_id) and ":group:" not in umo
    if not scheduler.config.is_scope_enabled(gid, is_private=is_private):
        return {"sent": False, "reason": "scope_disabled"}
    if scheduler.config.shadow_mode:
        return {"sent": False, "reason": "shadow_mode"}
    now = time.time()
    sess = scheduler._get_or_create_session(umo, group_id=gid, is_private=is_private, persona_id=persona_id)
    if sess.cooldown_until > now:
        return {"sent": False, "reason": "cooldown_active"}
    if scheduler.runtime_tuning.get("proactive_quota_enabled", True):
        cap = max(1, int(scheduler.runtime_tuning.get("proactive_quota_per_hour", 2)))
        hist = [t for t in scheduler._outreach_timestamps.get(umo, ()) if now - t < 3600.0]
        if len(hist) >= cap:
            return {"sent": False, "reason": "hourly_quota_exceeded"}
        hist.append(now)
        scheduler._outreach_timestamps[umo] = hist

    mode = scheduler.vibe.get_mode(umo, now=now)
    draft = ReplyDraft(
        umo=umo,
        group_id=gid,
        persona_id=persona_id or sess.persona_id,
        text=clean,
        metadata={"proactive": True, "reason": reason},
    )
    draft = await scheduler.hub.bus.run_middleware("after_reply_draft", draft)
    if draft.suppress or (not draft.text.strip() and not draft.attachments):
        return {"sent": False, "reason": "suppressed_by_middleware"}
    plan = (
        await scheduler._invoke_pacer(text=draft.text, mode=mode, input_text="", mpm=scheduler.vibe.get_telemetrics(umo, now=now).mpm)
        if draft.text.strip()
        else PacedPlan(segments=[PacedSegment(text="", delay_seconds=0.0)], mode=mode.value)
    )
    sent_segments: list[str] = []

    async def _deliver() -> None:
        for idx, seg in enumerate(plan.segments):
            if seg.delay_seconds > 0:
                await scheduler._sleep(seg.delay_seconds)
            if scheduler._segment_sender is not None:
                meta = {
                    "segment_index": idx,
                    "segment_total": len(plan.segments),
                    "proactive": True,
                    "attachments": draft.attachments if idx == len(plan.segments) - 1 else [],
                }
                await scheduler._segment_sender(umo, gid, seg.text, meta)
            sent_segments.append(seg.text)

    await scheduler.budget.run("background", _deliver, provider_id="proactive")
    await scheduler.hub.bus.emit(
        "after_reply_sent",
        ReplySentEvent(
            umo=umo,
            group_id=gid,
            reply_text=draft.text,
            segments=sent_segments,
            persona_id=draft.persona_id,
            timestamp=time.time(),
            metadata={"proactive": True, "reason": reason},
        ),
    )
    return {"sent": True, "segments": sent_segments, "reason": reason}
