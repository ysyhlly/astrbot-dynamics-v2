"""Runtime tuning synchronization and batch turn helpers for scheduler & console_ops."""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING, Any

from ..defaults import (
    AMBIENT_BUDGET_PER_MINUTE,
    DEFAULT_AMBIENT_COOLDOWN_SECONDS,
    DEFAULT_BASE_THINKING_DELAY,
    DEFAULT_CHARS_PER_SECOND,
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DIRECT_TAIL_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_INTER_BURST_INTERVAL,
    DEFAULT_MAX_BARGE_IN_COALESCES,
    DEFAULT_MAX_FRAGMENT_CHARS,
    DEFAULT_MAX_FRAGMENTS,
    DEFAULT_MAX_REPLY_FRAGMENTS,
    DEFAULT_NAME_REPLY_THRESHOLD,
    DEFAULT_ONGOING_THREAD_WINDOW_SECONDS,
    DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
    DEFAULT_PENDING_INPUT_TIMEOUT,
    DEFAULT_PRIVATE_DELAY_SCALE,
    DEFAULT_QUOTE_REPLY_THRESHOLD,
    LENGTH_GOALS_ZH,
)
from .delivery_control import (
    ActiveDelivery,
    await_cancellable,
    cancel_active_delivery,
    deliver_paced_segments,
    register_active_delivery,
    resolve_auto_quote_msg_id,
    trigger_user_barge_in,
    unregister_active_delivery,
)
from .room_rhythm import SINGLE_POINT_BATCH_PROMPT_ZH

__all__ = [
    "ActiveDelivery",
    "apply_homeostatic_context",
    "apply_post_decision_gates",
    "await_cancellable",
    "build_reply_goal_block",
    "cancel_active_delivery",
    "canonicalize_turn_metadata",
    "collect_staged_attachments",
    "deliver_paced_segments",
    "evict_session_runtime",
    "handle_post_decision_wait",
    "is_ambient_skip_reply",
    "register_active_delivery",
    "resolve_auto_quote_msg_id",
    "resolve_batch_dag_node",
    "restore_persisted_state",
    "sync_runtime_tuning",
    "trigger_user_barge_in",
    "unregister_active_delivery",
]

if TYPE_CHECKING:
    from ..models import DebounceResult, ParticipationDecision
    from .graph import ConversationDAG, ConversationNode
    from .room_rhythm import BatchPlan
    from .scheduler import CoreDialogueScheduler


def restore_persisted_state(scheduler: CoreDialogueScheduler) -> None:
    """Restore diff-v2 config overrides and slot selections from store on startup."""
    from ..models import CoreConfig

    saved_cfg = scheduler.store.load_config_override()
    if saved_cfg:
        base = scheduler._base_config.to_dict()
        is_v2 = saved_cfg.get("_diff_version") == 2
        clean = {k: v for k, v in saved_cfg.items() if k in base}
        if not is_v2:
            pruned = {k: v for k, v in clean.items() if v != base.get(k)}
            scheduler.store.save_config_override({**pruned, "_diff_version": 2})
            clean = pruned
        if clean:
            scheduler.apply_config(CoreConfig.from_mapping({**base, **clean}), persist=False)
    for slot_id, active in scheduler.store.load_slot_selections().items():
        try:
            scheduler.hub.slots.set_desired_active(slot_id, active)
        except (KeyError, ValueError):
            pass


def sync_runtime_tuning(scheduler: CoreDialogueScheduler, cfg: dict[str, Any]) -> None:
    """Apply extended runtime knobs from schema keys to live scheduler components."""
    base_db = float(cfg.get("debounce_seconds", scheduler.config.debounce_seconds))
    raw_ext = float(cfg.get("debounce_extended_cooldown", DEFAULT_EXTENDED_COOLDOWN))
    ext_db = max(base_db + 1.5, raw_ext) if raw_ext <= base_db else raw_ext
    raw_cap = float(cfg.get("debounce_max_cap", 10.0))
    cap_db = max(ext_db, raw_cap if raw_cap >= ext_db else DEFAULT_DEBOUNCE_MAX_CAP)
    scheduler.debounce.configure(
        base_cooldown=base_db,
        extended_cooldown=ext_db,
        max_cap=cap_db,
        max_fragments=DEFAULT_MAX_FRAGMENTS,
        room_batch_enabled=bool(cfg.get("room_batch_debounce_enabled", True)),
        direct_tail_seconds=float(cfg.get("direct_tail_seconds", DEFAULT_DIRECT_TAIL_SECONDS)),
        pending_input_timeout=float(cfg.get("pending_input_timeout", DEFAULT_PENDING_INPUT_TIMEOUT)),
        pending_input_soft_timeout=float(cfg.get("pending_input_soft_timeout", DEFAULT_PENDING_INPUT_SOFT_TIMEOUT)),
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
        ongoing_thread_window=float(cfg.get("ongoing_thread_window_seconds", DEFAULT_ONGOING_THREAD_WINDOW_SECONDS)),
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
        quote_reply_threshold=float(cfg.get("quote_reply_threshold", DEFAULT_QUOTE_REPLY_THRESHOLD)),
        name_reply_threshold=float(cfg.get("name_reply_threshold", DEFAULT_NAME_REPLY_THRESHOLD)),
        semantic_completion_enabled=bool(cfg.get("semantic_completion_enabled", True)),
        decision_prompt=str(cfg.get("decision_prompt") or ""),
    )
    scheduler.pacer.configure(
        chars_per_second=float(cfg.get("chars_per_second", DEFAULT_CHARS_PER_SECOND)),
        base_thinking_delay=float(cfg.get("base_thinking_delay", DEFAULT_BASE_THINKING_DELAY)),
        inter_burst_interval=float(cfg.get("inter_burst_interval", DEFAULT_INTER_BURST_INTERVAL)),
        max_fragments=int(cfg.get("max_fragments", DEFAULT_MAX_REPLY_FRAGMENTS)),
        max_fragment_chars=int(cfg.get("max_fragment_chars", DEFAULT_MAX_FRAGMENT_CHARS)),
        private_delay_scale=float(cfg.get("private_delay_scale", DEFAULT_PRIVATE_DELAY_SCALE)),
        strip_markdown_in_banter=bool(cfg.get("strip_markdown_in_banter", True)),
    )
    scheduler.room_budget.configure(
        ambient_cooldown_seconds=float(cfg.get("ambient_cooldown_seconds", DEFAULT_AMBIENT_COOLDOWN_SECONDS)),
        budget_sensible=int(cfg.get("ambient_budget_per_minute_sensible", AMBIENT_BUDGET_PER_MINUTE["sensible"])),
        budget_lively=int(cfg.get("ambient_budget_per_minute_lively", AMBIENT_BUDGET_PER_MINUTE["lively"])),
        homeostatic_enabled=bool(cfg.get("homeostatic_pacing_enabled", True)),
    )
    scheduler.hub.llm.configure(concurrency_limit=scheduler.config.max_concurrent_agents)
    scheduler.runtime_tuning.update(
        {
            "reply_prompt": str(cfg.get("reply_prompt") or "").strip(),
            "peer_bot_ids": [str(x).strip() for x in (cfg.get("peer_bot_ids") or ()) if str(x).strip()],
            "peer_bot_max_rounds": max(1, int(cfg.get("peer_bot_max_rounds", 3))),
            "peer_bot_reset_seconds": max(60.0, float(cfg.get("peer_bot_reset_seconds", 1800.0))),
            "proactive_quota_enabled": bool(cfg.get("proactive_quota_enabled", True)),
            "proactive_quota_per_hour": max(1, int(cfg.get("proactive_quota_per_hour", 2))),
            "console_show_message_content": bool(cfg.get("console_show_message_content", False)),
            "discussion_llm_provider": str(cfg.get("discussion_llm_provider") or "").strip(),
            "private_reply_provider_id": str(cfg.get("private_reply_provider_id") or "").strip(),
            "deep_cooling_minutes": max(1.0, float(cfg.get("deep_cooling_minutes", 15.0))),
            "reply_timeout": max(5.0, float(cfg.get("reply_timeout", 60.0))),
            "command_prefix": str(cfg.get("command_prefix") or "/").strip() or "/",
            "debounce_extended_cooldown": ext_db,
            "max_context_images": max(1, min(8, int(cfg.get("max_context_images", 4)))),
            "image_lookback_seconds": max(15.0, float(cfg.get("image_lookback_seconds", 180.0))),
            "image_lead_in_seconds": max(5.0, float(cfg.get("image_lead_in_seconds", 60.0))),
        }
    )


def apply_homeostatic_context(
    scheduler: CoreDialogueScheduler,
    dec_input: Any,
    *,
    umo: str,
    presence_knob: str,
    is_direct: bool,
    is_ongoing: bool,
    now: float,
) -> None:
    """Compute homeostatic & adaptive feedback deltas and inject `rhythm_state` into `dec_input.context_blocks`."""
    ctx_blocks = getattr(dec_input, "context_blocks", None)
    extra = getattr(dec_input, "extra", None)
    world_state = ctx_blocks.get("world_state") if isinstance(ctx_blocks, dict) else None
    timing_miss_rate: Any = extra.get("timing_miss_rate") if isinstance(extra, dict) else None
    if timing_miss_rate is None and isinstance(ctx_blocks, dict):
        timing_miss_rate = ctx_blocks.get("timing_miss_rate")
        if timing_miss_rate is None and isinstance(mem_sig := ctx_blocks.get("memory_signals"), dict):
            timing_miss_rate = mem_sig.get("timing_miss_rate")
    join_delta, conf_delta, rhythm_ctx = scheduler.room_budget.compute_homeostatic_adjustment(
        umo,
        presence_knob=presence_knob,
        is_direct=is_direct,
        is_ongoing=is_ongoing,
        world_state=world_state,
        timing_miss_rate=timing_miss_rate,
        now=now,
    )
    dec_input.homeostatic_join_delta = join_delta
    dec_input.homeostatic_conf_delta = conf_delta
    if isinstance(ctx_blocks, dict):
        ctx_blocks["rhythm_state"] = rhythm_ctx


def apply_post_decision_gates(
    scheduler: CoreDialogueScheduler,
    decision: ParticipationDecision,
    *,
    umo: str,
    target_uid: str,
    presence_knob: str,
    is_direct: bool,
    is_ongoing: bool,
    now: float,
) -> tuple[bool, set[str]]:
    """Apply room ambient cooldown/budget and peer-bot limits; returns `(blocked, peer_bots)`."""
    peer_bots = set(scheduler.runtime_tuning.get("peer_bot_ids") or ())
    if not decision.should_reply:
        return False, peer_bots
    allowed, block_reason = scheduler.room_budget.check_ambient_allowed(
        umo, presence_knob=presence_knob, is_direct=is_direct, is_ongoing=is_ongoing, now=now,
    )
    if not allowed:
        decision.should_reply, decision.action, decision.reason = False, "ignore", block_reason
        return True, peer_bots
    if target_uid in peer_bots:
        pkey = (umo, target_uid)
        used, last_ts = scheduler._peer_bot_rounds.get(pkey, (0, 0.0))
        reset_sec = max(60.0, float(scheduler.runtime_tuning.get("peer_bot_reset_seconds", 1800.0)))
        if last_ts and (now - last_ts) >= reset_sec:
            used = 0
        if used >= int(scheduler.runtime_tuning.get("peer_bot_max_rounds", 3)):
            scheduler._peer_bot_rounds[pkey] = (used, now)
            decision.should_reply, decision.action, decision.reason = False, "ignore", "peer_bot_limit"
            return True, peer_bots
    return False, peer_bots


_AMBIENT_SKIP_RE = re.compile(
    r"^\s*(?:\[\s*(?:skip|silent|pass|silence|沉默|跳过)\s*\]|<\s*(?:skip|silent)\s*>|【\s*(?:skip|沉默|跳过)\s*】|skip)\s*[。!！.?？~～]*\s*$",
    re.IGNORECASE,
)
AMBIENT_SKIP_PROMPT_ZH = (
    "【宁缺毋滥兜底】本轮为非点名主动插话：若你对当前话题不熟、或只想得出客套附和/换词复读，请只输出 [SKIP] 保持沉默，绝不硬凑附和。"
)


def is_ambient_skip_reply(text: str) -> bool:
    """Return True when the reply model intentionally invoked the ambient silence escape hatch."""
    return bool(text and _AMBIENT_SKIP_RE.match(text))


def build_reply_goal_block(
    decision: ParticipationDecision,
    *,
    multi_speaker_ambient: bool = False,
    allow_ambient_skip: bool = False,
) -> str:
    """Compose the `dynamics_goal` block with action goal, length cap, and batch focus cue."""
    lines = [f"action={decision.action} length={decision.length}"]
    if decision.goal:
        lines.append(decision.goal)
    if length_hint := LENGTH_GOALS_ZH.get(decision.length):
        lines.append(f"篇幅要求：{length_hint}")
    if multi_speaker_ambient:
        lines.append(SINGLE_POINT_BATCH_PROMPT_ZH)
    if allow_ambient_skip:
        lines.append(AMBIENT_SKIP_PROMPT_ZH)
    if len(lines) > 1:
        lines.append("直接输出自然聊天文本，不要手写「[图片]」「[表情]」「[表情包]」等媒体占位符。")
        return "\n".join(lines)
    return ""


def canonicalize_turn_metadata(
    extra_meta: dict[str, Any],
    *,
    reply_to_id: str,
    mentioned_users: list[str],
    is_private: bool,
    quoted_node: Any = None,
    bot_id: str = "",
    quoted_bot: bool = False,
) -> tuple[dict[str, Any], str]:
    """Populate canonical `reply_to_*`, `mentioned_ids`, `bot_id`, `reply_to_bot`, `mentions_bot` for TurnEvent & DAG."""
    meta = dict(extra_meta or {})
    r_sid = str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or "").strip()
    r_sname = str(meta.get("reply_to_sender_name") or meta.get("reply_sender_name") or "").strip()
    r_text = str(meta.get("reply_to_text") or meta.get("reply_text") or "").strip()
    if quoted_node is not None:
        r_sid = r_sid or str(getattr(quoted_node, "user_id", "") or "").strip()
        r_sname = r_sname or str(getattr(quoted_node, "sender_name", "") or "").strip()
        r_text = r_text or str(getattr(quoted_node, "text", "") or "").strip()[:400]
    if r_sid:
        meta["reply_to_sender_id"] = meta["reply_sender_id"] = r_sid
    if r_sname:
        meta["reply_to_sender_name"] = meta["reply_sender_name"] = r_sname
    if r_text:
        meta["reply_to_text"] = meta["reply_text"] = r_text
    raw_mentions = list(mentioned_users or ())
    if isinstance(meta.get("mentioned_ids"), (list, tuple)):
        for m in meta["mentioned_ids"]:
            if (s := str(m or "").strip()) and s not in raw_mentions:
                raw_mentions.append(s)
    clean_mentions = list(dict.fromkeys(str(m).strip() for m in raw_mentions if str(m).strip()))
    clean_bot_id = str(bot_id or "").strip()
    meta["mentioned_ids"] = clean_mentions
    meta["reply_to_id"] = str(reply_to_id or "").strip()
    meta["is_private"] = bool(is_private)
    meta["bot_id"] = clean_bot_id
    meta["mentions_bot"] = bool(clean_bot_id and clean_bot_id in clean_mentions)
    meta["reply_to_bot"] = bool(quoted_bot or (clean_bot_id and r_sid and r_sid == clean_bot_id))
    return meta, r_sid


def collect_staged_attachments(staged_turn: Any, ctx_extra: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect deduplicated tool-staged attachments from ActiveTurnStaging and ctx.extra."""
    raw: list[dict[str, Any]] = []
    if staged_turn is not None and isinstance(getattr(staged_turn, "attachments", None), list):
        raw.extend(a for a in staged_turn.attachments if isinstance(a, dict))
    for key in ("staged_attachments", "_staged_attachments"):
        if isinstance(vals := ctx_extra.get(key), list):
            raw.extend(a for a in vals if isinstance(a, dict))
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for att in raw:
        sig = (
            str(att.get("type") or ""),
            str(att.get("sticker_id") or ""),
            str(att.get("file_path") or ""),
            str(att.get("url") or ""),
        )
        if sig not in seen:
            seen.add(sig)
            out.append(dict(att))
    return out


def evict_session_runtime(scheduler: CoreDialogueScheduler, umo: str) -> None:
    """Clear per-UMO runtime caches (vibe, budget, outreach, peer-bot counters)."""
    scheduler.vibe.reset_session(umo)
    scheduler.room_budget.reset_session(umo)
    scheduler._outreach_timestamps.pop(umo, None)
    for pkey in [k for k in scheduler._peer_bot_rounds if k[0] == umo]:
        scheduler._peer_bot_rounds.pop(pkey, None)


def resolve_batch_dag_node(
    dag: ConversationDAG,
    plan: BatchPlan,
    turn: DebounceResult,
    *,
    bot_id: str,
    now: float,
) -> tuple[ConversationNode, str, str, dict[str, Any]]:
    """Resolve/update the primary DAG node for a planned batch without polluting multi-speaker nodes."""
    primary = plan.primary_item
    target_uid = primary.user_id or turn.user_id
    primary_mid = primary.msg_id or turn.last_msg_id
    target_text = plan.consolidated_text or turn.consolidated_text
    same_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid]
    first_reply_id = next((it.reply_to_id for it in same_items if it.reply_to_id), "")
    if not first_reply_id:
        first_reply_id = primary.reply_to_id or ("" if plan.multi_speaker_ambient else turn.first_reply_to_id)
    merged_mentions = list(dict.fromkeys(u for it in same_items for u in it.mentioned_users))
    if plan.has_direct_anchor and bot_id and bot_id not in merged_mentions:
        if any(bot_id in it.mentioned_users for it in plan.target_items):
            merged_mentions.append(bot_id)

    node = dag.nodes.get(primary_mid)
    if node is None:
        node = dag.add_message(
            msg_id=primary_mid or f"t_{uuid.uuid4().hex[:10]}",
            user_id=target_uid,
            sender_name=primary.sender_name or target_uid,
            text=target_text,
            timestamp=now,
            reply_to_id=first_reply_id,
            mentioned_users=merged_mentions,
        )
    else:
        target_speakers = {it.user_id for it in plan.target_items if it.user_id}
        if not plan.multi_speaker_ambient and len(target_speakers) <= 1:
            # Exclude items kept as standalone nodes in DAG (e.g. unmerged `[图片]` nodes) so
            # `[Recent Conversation]` does not duplicate `[图片]` or inject synthetic `[图片]\n<text>`.
            dag_items = [
                it
                for it in plan.target_items
                if it.msg_id == primary_mid
                or it.msg_id in plan.merged_msg_ids
                or not (it.msg_id and it.msg_id in dag.nodes)
            ]
            dag_text = "\n".join(it.text.strip() for it in dag_items if it.text and it.text.strip())
            node.text = dag_text or target_text
        node.mentioned_users = list(dict.fromkeys([*node.mentioned_users, *merged_mentions]))
        if not node.reply_to_id and first_reply_id:
            node.reply_to_id = first_reply_id
        if not (node.metadata.get("reply_to_sender_id") or node.metadata.get("reply_sender_id")):
            for it in same_items:
                if it.msg_id and (prev_n := dag.nodes.get(it.msg_id)) is not None and (prev_n.metadata.get("reply_to_sender_id") or prev_n.metadata.get("reply_sender_id") or prev_n.metadata.get("reply_image_attachments")):
                    for rk in ("reply_to_sender_id", "reply_to_sender_name", "reply_to_text", "reply_sender_id", "reply_sender_name", "reply_text", "reply_image_attachments"):
                        if prev_n.metadata.get(rk):
                            node.metadata.setdefault(rk, prev_n.metadata[rk])
                    break

    reply_meta = {
        k: node.metadata[k]
        for k in ("reply_to_sender_id", "reply_to_sender_name", "reply_to_text", "reply_sender_id", "reply_sender_name", "reply_text", "reply_image_attachments")
        if node.metadata.get(k)
    }
    if node.reply_to_id:
        reply_meta["reply_to_id"] = node.reply_to_id
    if node.mentioned_users:
        reply_meta["mentioned_ids"] = list(node.mentioned_users)
    return node, target_uid, target_text, reply_meta


async def handle_post_decision_wait(
    scheduler: CoreDialogueScheduler,
    sess: Any,
    turn: DebounceResult,
    plan: BatchPlan,
    decision: ParticipationDecision,
    *,
    msg_id: str,
    target_uid: str,
    is_direct: bool,
    is_ongoing: bool,
    eff_shadow: bool,
    vibe_mode: Any,
    keep_judging_on_reply: bool = False,
    dec_input: Any = None,
) -> bool:
    """Handle superseding or semantic `wait_for_completion` deferral; returns True if turn stops here."""
    if not scheduler.debounce.is_turn_current(turn):
        return True
    if not decision.wait_for_completion:
        if not (keep_judging_on_reply and decision.should_reply and not eff_shadow):
            scheduler.debounce.finish_judging(turn)
        return False

    coalesce_n = int(turn.metadata.get("coalesce_count") or 0)
    if plan.multi_speaker_ambient or coalesce_n >= DEFAULT_MAX_BARGE_IN_COALESCES:
        scheduler.debounce.finish_judging(turn)
        return False
    own_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid] or [plan.primary_item]
    deferred = scheduler.debounce.defer_pending_turn(
        turn,
        target_user_id=target_uid,
        target_items=own_items,
        use_soft_timeout=(is_direct or is_ongoing),
        on_soft_timeout=scheduler._on_turn_flushed,
    )
    action = "wait" if deferred else "ignore"
    reason = "waiting_for_completion" if deferred else "incomplete_expired"
    decision.should_reply = False
    decision.action = action
    decision.reason = reason
    scheduler.store.record_decision(
        umo=turn.umo,
        msg_id=msg_id,
        user_id=target_uid,
        should_reply=False,
        action=action,
        reason=reason,
        backend=f"{decision.backend}:shadow" if eff_shadow else decision.backend,
        confidence=decision.confidence,
    )
    if dec_input is not None:
        from .decision_replay import capture_decision_snapshot

        capture_decision_snapshot(scheduler, dec_input, decision, action_override=action)
    async with sess.lock:
        sess.last_decision = decision
        scheduler._persist_session_locked(sess, vibe_mode)
    return True
