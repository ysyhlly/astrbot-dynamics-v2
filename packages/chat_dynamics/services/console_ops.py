"""Full-schema config engine, Multi-Group Matrix, Turn Replay A/B Workbench, and Prompt X-Ray."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from ..models import CoreConfig, GroupChatMode, PacedPlan, PacedSegment, RoomTelemetrics
from ..sdk import ConfigSchemaManager, ReplyContext, ReplyDraft, ReplySentEvent
from .admin_ops import compute_config_warnings, load_group_profiles, validate_outreach_attachments
from .decision_replay import run_turn_replay as run_turn_replay
from .scheduler import CoreDialogueScheduler
from .tuning_sync import deliver_paced_segments
from .tuning_sync import sync_runtime_tuning as _sync_runtime_tuning

_SCHEMA_FILE = Path(__file__).resolve().parent.parent / "config_schema.json"
_CACHED_MGR: ConfigSchemaManager | None = None
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_BLOCK_HEADER_RE = re.compile(r"^\[([^\]]+)\]\n([\s\S]*)$")

_TAG_META: dict[str, tuple[str, str]] = {
    "memory": ("memory", "长期记忆召回"),
    "dynamics_memory": ("memory", "长期记忆召回"),
    "member_impression": ("memory", "成员印象与熟识度"),
    "expression_feedback": ("learning", "表达经验与纠偏反馈"),
    "followup_cue": ("memory", "自然回访线索"),
    "learning": ("learning", "社交与表达学习"),
    "dynamics_learning": ("learning", "社交与表达学习"),
    "chronicle": ("chronicle", "群聊史记与文化"),
    "world": ("world", "世界状态与角色时钟"),
    "dynamics_world": ("world", "世界状态与角色时钟"),
    "world_now": ("world", "当下时空与角色状态"),
    "world_cues": ("world", "世界情境线索"),
    "world_card": ("world", "角色设定卡"),
    "world_horizons": ("horizons", "见闻阅读与兴趣"),
    "worldbook": ("world", "世界书词条注入"),
    "horizons": ("horizons", "见闻阅读与兴趣"),
    "visual": ("visual", "视觉工坊与表情策略"),
    "visual_media": ("visual", "视觉工坊与表情策略"),
    "visual_stickers": ("visual", "表情包候选与策略"),
    "steam_playing": ("steam", "Steam 实时游玩动态"),
    "dynamics_goal": ("core", "核心参与目标"),
    "dynamics_style": ("core", "回复风格提示词"),
}


def get_config_schema_manager() -> ConfigSchemaManager:
    global _CACHED_MGR
    if _CACHED_MGR is None:
        _CACHED_MGR = ConfigSchemaManager.from_file(_SCHEMA_FILE)
    return _CACHED_MGR


def _is_private_umo(umo: str, group_id: str = "") -> bool:
    if group_id:
        return False
    low = str(umo or "").lower()
    if low.startswith("group:") or any(tok in low for tok in (":groupmessage:", ":group:")):
        return False
    return True


def _core_base_config(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    mgr = get_config_schema_manager()
    return mgr.normalize(scheduler._base_config.to_dict(), allow_empty_secrets=True)


def load_full_core_config(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    """Load all ~142 schema-backed Core config keys merged with live CoreConfig and self-healing diff v2."""
    mgr = get_config_schema_manager()
    base = _core_base_config(scheduler)
    stored = scheduler.store.get_kv("full_config", {})
    raw_stored = stored if isinstance(stored, dict) else {}
    if raw_stored and raw_stored.get("_diff_version") != 2:
        # One-time self-heal of legacy full-schema dumps against AstrBot base_config.
        valid_keys = mgr.items_by_key
        pruned = {
            k: v
            for k, v in raw_stored.items()
            if k in valid_keys
            and v != base.get(k)
            and not (k in mgr.secret_keys and not str(v or "") and str(base.get(k) or ""))
        }
        scheduler.store.set_kv("full_config", {**pruned, "_diff_version": 2})
        raw_stored = pruned
    clean_stored = {k: v for k, v in raw_stored.items() if k != "_diff_version"}
    merged = {**base, **clean_stored, **scheduler.config.to_dict()}
    return mgr.normalize(merged, existing=base, allow_empty_secrets=True)


def save_full_core_config(scheduler: CoreDialogueScheduler, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge partial config patch across all keys, persist diff-only override vs base_config, and sync runtime."""
    mgr = get_config_schema_manager()
    base = _core_base_config(scheduler)
    current = load_full_core_config(scheduler)
    updated = mgr.merge_patch(current, patch)
    diff = mgr.diff_from_base(updated, base)
    scheduler.store.set_kv("full_config", {**diff, "_diff_version": 2})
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
    base = _core_base_config(scheduler)
    current = load_full_core_config(scheduler)
    updated = mgr.reset_group(current, group_id or None)
    diff = mgr.diff_from_base(updated, base)
    scheduler.store.set_kv("full_config", {**diff, "_diff_version": 2})
    scheduler.apply_config(CoreConfig.from_mapping(updated), persist=True)
    _sync_runtime_tuning(scheduler, updated)
    if include_profiles and not group_id:
        scheduler.store.set_kv("group_profiles", {})
        scheduler.invalidate_group_profiles()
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
    live_by_group: dict[str, Any] = {}
    for sess in sorted(scheduler._sessions.values(), key=lambda s: s.last_activity, reverse=True):
        gid = sess.group_id or sess.umo
        live_by_group.setdefault(gid, sess)
    persisted_by_group: dict[str, dict[str, Any]] = {}
    for row in scheduler.store.list_sessions(limit=200).get("items", []):
        gid = str(row.get("group_id") or row.get("umo") or "").strip()
        if gid:
            persisted_by_group.setdefault(gid, row)
    all_groups = sorted(set(live_by_group) | set(persisted_by_group) | set(cfg.takeover_groups) | set(cfg.exclude_groups) | set(profiles))

    items: list[dict[str, Any]] = []
    for gid in all_groups:
        live = live_by_group.get(gid)
        persisted = persisted_by_group.get(gid)
        prof = profiles.get(gid) if isinstance(profiles.get(gid), dict) else None
        umo = live.umo if live is not None else str((persisted or {}).get("umo") or f"group:{gid}")
        is_private = (
            bool(live.is_private)
            if live is not None
            else ((not bool(persisted.get("group_id"))) if persisted is not None else _is_private_umo(umo, gid))
        )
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
                "is_private": is_private,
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
        ("steam", ("steam", "Steam 游戏动态")),
        ("followup", ("memory", "自然回访线索")),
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
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Safe proactive outreach delivery enforcing scope, cooldown, hourly quota, and pacing."""
    clean = (text or "").strip()
    clean_attachments = validate_outreach_attachments(scheduler, attachments) or []
    if not clean and not clean_attachments:
        raise ValueError("主动外联内容 'text' 不能为空。")
    existing_sess = scheduler._sessions.get(umo)
    persisted_sess = scheduler.store.get_session(umo) if existing_sess is None else None
    if existing_sess is not None:
        is_private = existing_sess.is_private
        gid = group_id or existing_sess.group_id
    elif persisted_sess is not None:
        gid = group_id or str(persisted_sess.get("group_id") or "")
        is_private = not bool(gid)
    else:
        is_private = _is_private_umo(umo, group_id)
        gid = "" if is_private else (group_id or umo.split(":")[-1])
    if not scheduler.config.is_scope_enabled(gid, is_private=is_private):
        return {"sent": False, "reason": "scope_disabled"}
    if scheduler.is_shadow_mode_for(gid):
        return {"sent": False, "reason": "shadow_mode"}
    now = time.time()
    sess = scheduler._get_or_create_session(umo, group_id=gid, is_private=is_private, persona_id=persona_id)
    if sess.cooldown_until > now:
        return {"sent": False, "reason": "cooldown_active"}
    quota_on = bool(scheduler.runtime_tuning.get("proactive_quota_enabled", True))
    hist: list[float] = []
    if quota_on:
        cap = max(1, int(scheduler.runtime_tuning.get("proactive_quota_per_hour", 2)))
        hist = [t for t in scheduler._outreach_timestamps.get(umo, ()) if now - t < 3600.0]
        if len(hist) >= cap:
            return {"sent": False, "reason": "hourly_quota_exceeded"}
    mode = scheduler.vibe.get_mode(umo, now=now)
    draft = ReplyDraft(
        umo=umo,
        group_id=gid,
        persona_id=persona_id or sess.persona_id,
        text=clean,
        attachments=list(clean_attachments),
        metadata={"proactive": True, "reason": reason},
    )
    draft = await scheduler.hub.bus.run_middleware("after_reply_draft", draft)
    draft.text = scheduler.pacer.style_shaper.clean_media_placeholders(draft.text)
    if draft.suppress or (not draft.text.strip() and not draft.attachments):
        return {"sent": False, "reason": "suppressed_by_middleware"}
    plan = (
        await scheduler._invoke_pacer(
            text=draft.text,
            mode=mode,
            input_text="",
            mpm=scheduler.vibe.get_telemetrics(umo, now=now).mpm,
            is_private=is_private,
        )
        if draft.text.strip()
        else PacedPlan(segments=[PacedSegment(text="", delay_seconds=0.0)], mode=mode.value)
    )
    sent_segments: list[str] = []

    async def _deliver() -> None:
        delivered_texts, _ = await deliver_paced_segments(
            scheduler,
            umo=umo,
            group_id=gid,
            plan=plan,
            attachments=draft.attachments,
            base_meta={"proactive": True},
            is_private=is_private,
        )
        sent_segments.extend(delivered_texts)

    await scheduler.budget.run("background", _deliver, provider_id="proactive")
    if quota_on:
        hist.append(time.time())
        scheduler._outreach_timestamps[umo] = hist
    await scheduler.hub.bus.emit(
        "after_reply_sent",
        ReplySentEvent(
            umo=umo, group_id=gid, reply_text=draft.text, segments=sent_segments,
            persona_id=draft.persona_id, timestamp=time.time(),
            metadata={"proactive": True, "reason": reason, "attachments": draft.attachments},
        ),
    )
    return {"sent": True, "segments": sent_segments, "attachments": draft.attachments, "reason": reason}
