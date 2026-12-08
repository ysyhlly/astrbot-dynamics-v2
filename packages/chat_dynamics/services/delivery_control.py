"""Barge-in delivery control, cancellable awaits, auto-quote resolution, and interruptible pacing."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..defaults import DEFAULT_INTER_BURST_INTERVAL, DEFAULT_PRIVATE_DELAY_SCALE
from ..sdk import ReplySentEvent
from .debounce import ROOM_SLOT_KEY
from .platform_send import extract_receipt_msg_ids

if TYPE_CHECKING:
    from ..models import GroupChatMode, PacedPlan, RoutingResult
    from .scheduler import CoreDialogueScheduler, UMOSession

logger = logging.getLogger("chat_dynamics.delivery")
_FALLBACK_PLATFORM_MSG_IDS: dict[tuple[int, str, str], list[str]] = {}
_MAX_STASH_ENTRIES = 64


def _extend_unique_ids(target: list[str], *sources: Any) -> None:
    seen = set(target)
    for src in sources:
        for mid in extract_receipt_msg_ids(src):
            if mid not in seen:
                seen.add(mid)
                target.append(mid)


def _stash_platform_msg_ids(scheduler: Any, umo: str, trigger_msg_id: str, ids: list[str]) -> None:
    if not ids:
        return
    try:
        stash = getattr(scheduler, "_delivery_platform_msg_ids", None)
        if not isinstance(stash, dict):
            stash = {}
            scheduler._delivery_platform_msg_ids = stash
        key = (umo, trigger_msg_id)
        stash.pop(key, None)
        stash[key] = list(ids)
        while len(stash) > _MAX_STASH_ENTRIES:
            stash.pop(next(iter(stash)), None)
    except Exception:
        fkey = (id(scheduler), umo, trigger_msg_id)
        _FALLBACK_PLATFORM_MSG_IDS.pop(fkey, None)
        _FALLBACK_PLATFORM_MSG_IDS[fkey] = list(ids)
        while len(_FALLBACK_PLATFORM_MSG_IDS) > _MAX_STASH_ENTRIES:
            _FALLBACK_PLATFORM_MSG_IDS.pop(next(iter(_FALLBACK_PLATFORM_MSG_IDS)), None)


def _pop_platform_msg_ids(scheduler: Any, umo: str, trigger_msg_id: str) -> list[str]:
    stash = getattr(scheduler, "_delivery_platform_msg_ids", None)
    if isinstance(stash, dict):
        return list(stash.pop((umo, trigger_msg_id), ()))
    return list(_FALLBACK_PLATFORM_MSG_IDS.pop((id(scheduler), umo, trigger_msg_id), ()))


@dataclass(slots=True, eq=False)
class ActiveDelivery:
    """Live per-turn cancellation handle supporting pre-send Stage 1 and mid-send Stage 2 barge-in."""

    cancel_ev: asyncio.Event
    umo: str
    target_speakers: set[str]
    is_private: bool = False
    can_barge_in_pre_send: bool = True
    sent_any: bool = False
    first_sent_ts: float = 0.0


def register_active_delivery(
    scheduler: CoreDialogueScheduler,
    *,
    umo: str,
    target_speakers: set[str],
    is_private: bool,
    can_barge_in_pre_send: bool,
) -> tuple[ActiveDelivery, set[tuple[str, str]]]:
    """Create and register an `ActiveDelivery` handle across target speaker keys."""
    dkeys = {(umo, u) for u in target_speakers if u}
    if not is_private:
        dkeys.add((umo, ROOM_SLOT_KEY))
    delivery = ActiveDelivery(
        cancel_ev=asyncio.Event(),
        umo=umo,
        target_speakers=set(target_speakers),
        is_private=is_private,
        can_barge_in_pre_send=can_barge_in_pre_send,
    )
    for dk in dkeys:
        scheduler._active_deliveries.setdefault(dk, set()).add(delivery)
    return delivery, dkeys


def unregister_active_delivery(
    scheduler: CoreDialogueScheduler, delivery: ActiveDelivery, dkeys: set[tuple[str, str]]
) -> None:
    """Remove an `ActiveDelivery` handle from active tracking maps."""
    for dk in dkeys:
        if (active := scheduler._active_deliveries.get(dk)) is not None:
            active.discard(delivery)
            if not active:
                scheduler._active_deliveries.pop(dk, None)


def cancel_active_delivery(scheduler: CoreDialogueScheduler, umo: str, user_id: str = "") -> bool:
    """Signal in-flight reply generations/pacings for `(umo, user_id)` or whole room (`""` / `__room__`) to stop."""
    cancelled = False
    if not user_id or user_id == ROOM_SLOT_KEY:
        targets = [ds for (k_umo, _), ds in list(scheduler._active_deliveries.items()) if k_umo == umo]
    else:
        targets = [scheduler._active_deliveries.get((umo, user_id)) or ()]
    for ds in targets:
        for d in list(ds):
            ev = d.cancel_ev if isinstance(d, ActiveDelivery) else d
            if not ev.is_set():
                ev.set()
                cancelled = True
    return cancelled


def trigger_user_barge_in(
    scheduler: CoreDialogueScheduler, *, umo: str, user_id: str, is_private: bool
) -> bool:
    """Signal active deliveries for the same speaker (or private UMO) to abort or stop remaining bubbles."""
    if is_private:
        groups = [ds for (k_umo, _), ds in list(scheduler._active_deliveries.items()) if k_umo == umo]
    else:
        uid = (user_id or "").strip()
        groups = [scheduler._active_deliveries.get((umo, uid)) or ()] if uid else []
    triggered = False
    seen: set[int] = set()
    for ds in groups:
        for d in list(ds):
            if id(d) in seen:
                continue
            seen.add(id(d))
            if isinstance(d, ActiveDelivery):
                if (d.sent_any or d.can_barge_in_pre_send) and not d.cancel_ev.is_set():
                    d.cancel_ev.set()
                    triggered = True
            elif not d.is_set():
                d.set()
                triggered = True
    return triggered


async def await_cancellable(coro: Any, cancel_ev: asyncio.Event | None) -> tuple[bool, Any]:
    """Await `coro` while aborting immediately when `cancel_ev` fires. Returns `(cancelled, result)`."""
    if cancel_ev is None:
        return False, await coro
    if cancel_ev.is_set():
        if inspect.iscoroutine(coro):
            coro.close()
        return True, None
    work = asyncio.create_task(coro)
    wait = asyncio.create_task(cancel_ev.wait())
    try:
        done, _ = await asyncio.wait({work, wait}, return_when=asyncio.FIRST_COMPLETED)
        if wait in done:
            if not work.done():
                work.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await work
            return True, None
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        return False, work.result()
    except asyncio.CancelledError:
        work.cancel()
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.gather(work, wait, return_exceptions=True)
        raise


def resolve_auto_quote_msg_id(
    sess: Any, *, msg_id: str, target_msg_ids: set[str], split_multi_direct: bool
) -> str:
    """Return `msg_id` to quote on first bubble in group chat when interleaved or multi-@ split."""
    mid = (msg_id or "").strip()
    if getattr(sess, "is_private", False) or not mid or mid.startswith(("m_", "t_", "b_")):
        return ""
    if split_multi_direct:
        return mid
    recent = sess.dag.get_recent_nodes(24)
    primary_idx = next((i for i, n in enumerate(recent) if n.msg_id == mid), -1)
    if primary_idx < 0:
        return ""
    for node in recent[primary_idx + 1 :]:
        if node.msg_id not in target_msg_ids:
            return mid
    return ""


async def _sleep_interruptible(
    scheduler: CoreDialogueScheduler, seconds: float, cancel_ev: asyncio.Event | None
) -> bool:
    if seconds <= 0:
        return bool(cancel_ev is not None and cancel_ev.is_set())
    if cancel_ev is None:
        await scheduler._sleep(seconds)
        return False
    if cancel_ev.is_set():
        return True
    if scheduler._sleep is asyncio.sleep:
        try:
            await asyncio.wait_for(cancel_ev.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return cancel_ev.is_set()
    sleep_task = asyncio.create_task(scheduler._sleep(seconds))
    cancel_task = asyncio.create_task(cancel_ev.wait())
    try:
        _, pending = await asyncio.wait({sleep_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return cancel_ev.is_set()
    except asyncio.CancelledError:
        sleep_task.cancel()
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.gather(sleep_task, cancel_task, return_exceptions=True)
        raise


async def deliver_paced_segments(
    scheduler: CoreDialogueScheduler,
    *,
    umo: str,
    group_id: str,
    plan: PacedPlan,
    attachments: list[dict[str, Any]],
    base_meta: dict[str, Any],
    cancel_ev: asyncio.Event | None = None,
    is_private: bool = False,
    delay_scale: float = 1.0,
    on_first_send: Callable[[float], None] | None = None,
    resolve_quote_msg_id: Callable[[], str] | None = None,
    sent_attachments_out: list[dict[str, Any]] | None = None,
    platform_msg_ids_out: list[str] | None = None,
) -> tuple[list[str], bool]:
    """Deliver text segments and sticker/image attachments as separate chat bubbles."""
    trigger_msg_id = str(base_meta.get("trigger_msg_id") or "")
    _pop_platform_msg_ids(scheduler, umo, trigger_msg_id)
    text_segs = [seg for seg in plan.segments if (seg.text or "").strip()]
    clean_atts = [dict(a) for a in (attachments or ()) if isinstance(a, dict)]
    total = len(text_segs) + len(clean_atts)
    if total == 0:
        return [], False

    sent_texts: list[str] = []
    sent_attachments = False
    sent_any = False
    platform_msg_ids: list[str] = []

    def _attach_quote_if_first(meta: dict[str, Any]) -> None:
        if not sent_any and callable(resolve_quote_msg_id) and (qid := resolve_quote_msg_id()):
            meta["reply_to_msg_id"] = qid

    def _mark_first_sent() -> None:
        nonlocal sent_any
        if sent_any:
            return
        sent_any = True
        if callable(on_first_send):
            on_first_send(time.time())

    for idx, seg in enumerate(text_segs):
        if await _sleep_interruptible(scheduler, seg.delay_seconds, cancel_ev):
            break
        meta = {**base_meta, "segment_index": idx, "segment_total": total, "attachments": [], "_platform_msg_ids": []}
        _attach_quote_if_first(meta)
        res: Any = None
        try:
            if scheduler._segment_sender is not None:
                res = await scheduler._segment_sender(umo, group_id, seg.text, meta)
        except Exception as exc:
            logger.warning("Text segment %d delivery failed for %s: %s", idx, umo, exc)
            break
        _extend_unique_ids(platform_msg_ids, meta.get("_platform_msg_ids"), res)
        _mark_first_sent()
        sent_texts.append(seg.text)

    if clean_atts and (cancel_ev is None or not cancel_ev.is_set()):
        raw_interval = float(getattr(scheduler.pacer, "inter_burst_interval", DEFAULT_INTER_BURST_INTERVAL))
        priv_scale = (
            float(getattr(scheduler.pacer, "private_delay_scale", DEFAULT_PRIVATE_DELAY_SCALE))
            if is_private
            else 1.0
        )
        eff_scale = max(0.0, min(2.5, float(delay_scale)))
        base_att_delay = (
            0.0
            if (raw_interval <= 0.0 or eff_scale <= 0.0)
            else round(max(0.4, min(1.5, raw_interval * 0.45)) * priv_scale * eff_scale, 3)
        )
        opening_att_delay = plan.segments[0].delay_seconds if (not text_segs and plan.segments) else 0.0
        for att_idx, att in enumerate(clean_atts):
            delay = base_att_delay if (sent_any or att_idx > 0) else opening_att_delay
            if await _sleep_interruptible(scheduler, delay, cancel_ev):
                break
            meta = {
                **base_meta,
                "segment_index": len(text_segs) + att_idx,
                "segment_total": total,
                "attachments": [att],
                "attachment_only": True,
                "_platform_msg_ids": [],
            }
            _attach_quote_if_first(meta)
            res = None
            try:
                if scheduler._segment_sender is not None:
                    res = await scheduler._segment_sender(umo, group_id, "", meta)
            except Exception as exc:
                logger.warning("Attachment %d delivery failed for %s: %s", att_idx, umo, exc)
                continue
            _extend_unique_ids(platform_msg_ids, meta.get("_platform_msg_ids"), res)
            _mark_first_sent()
            sent_attachments = True
            if sent_attachments_out is not None:
                sent_attachments_out.append(att)

    if platform_msg_ids:
        _stash_platform_msg_ids(scheduler, umo, trigger_msg_id, platform_msg_ids)
        if isinstance(base_meta.get("_platform_msg_ids"), list):
            _extend_unique_ids(base_meta["_platform_msg_ids"], platform_msg_ids)
        if platform_msg_ids_out is not None:
            _extend_unique_ids(platform_msg_ids_out, platform_msg_ids)

    if not sent_texts and sent_attachments:
        return [""], True
    return sent_texts, sent_attachments


def _coerce_int_list(raw: Any) -> list[int]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _coerce_unique_ints(*sources: Any) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for raw in sources:
        for val in _coerce_int_list(raw):
            if val not in seen:
                seen.add(val)
                out.append(val)
    return out


def _coerce_unique_strs(*sources: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in sources:
        if not isinstance(raw, (list, tuple, set)):
            continue
        for item in raw:
            val = str(item or "").strip()
            if val and val not in seen:
                seen.add(val)
                out.append(val)
    return out


def _sanitize_rollout_history(raw_history: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_history, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_history[-12:]:
        if not isinstance(row, dict):
            continue
        is_bot = bool(row.get("is_bot"))
        role = str(row.get("role") or ("assistant" if is_bot else "user"))
        ts_val = row.get("timestamp", 0.0)
        try:
            ts = float(ts_val) if ts_val is not None else 0.0
        except (TypeError, ValueError):
            ts = 0.0
        out.append({
            "role": role,
            "user_id": str(row.get("user_id") or ""),
            "sender_name": str(row.get("sender_name") or ""),
            "is_bot": is_bot,
            "text": str(row.get("text") or "")[:400],
            "timestamp": ts,
        })
    return out


def _build_reply_sent_metadata(
    *,
    sess: UMOSession,
    bot_msg_id: str,
    msg_id: str,
    vibe_mode: GroupChatMode,
    is_direct: bool,
    is_ongoing: bool,
    draft_text: str,
    sent_att_records: list[dict[str, Any]],
    reply_ctx: Any = None,
    platform_msg_ids: list[str] | None = None,
) -> dict[str, Any]:
    extra = getattr(reply_ctx, "extra", None)
    extra_map = extra if isinstance(extra, dict) else {}
    raw_rollout = extra_map.get("_rl_rollout")
    rollout = dict(raw_rollout) if isinstance(raw_rollout, dict) else {}
    rollout["history"] = _sanitize_rollout_history(getattr(reply_ctx, "history", None))
    rollout["reply_quote"] = str(extra_map.get("reply_text") or "")[:300]
    staged_sticker_ids = _coerce_unique_strs(
        extra_map.get("staged_sticker_ids"),
        [a.get("sticker_id") for a in sent_att_records if isinstance(a, dict)],
    )
    injected_memory_ids = _coerce_unique_ints(
        extra_map.get("injected_memory_ids"),
        extra_map.get("memory_injected_ids"),
    )
    return {
        "bot_msg_id": bot_msg_id,
        "trigger_msg_id": msg_id,
        "platform_msg_ids": list(platform_msg_ids or ()),
        "attachments": sent_att_records,
        "staged_sticker_ids": staged_sticker_ids,
        "injected_memory_ids": injected_memory_ids,
        "trigger_sender_id": str(getattr(reply_ctx, "sender_id", "") or ""),
        "trigger_sender_name": str(getattr(reply_ctx, "sender_name", "") or ""),
        "trigger_text": str(getattr(reply_ctx, "trigger_text", "") or "")[:1000],
        "vibe_mode": vibe_mode.value,
        "is_direct": bool(is_direct),
        "is_ongoing": bool(is_ongoing),
        "is_private": bool(sess.is_private),
        "draft_text": str(draft_text or "")[:4000],
        "feedback_injected_case_ids": _coerce_int_list(extra_map.get("feedback_injected_case_ids")),
        "feedback_injected_lesson_ids": _coerce_int_list(extra_map.get("feedback_injected_lesson_ids")),
        "rl_rollout": rollout,
    }


async def finalize_sent_reply(
    scheduler: CoreDialogueScheduler,
    *,
    sess: UMOSession,
    umo: str,
    group_id: str,
    msg_id: str,
    persona_id: str,
    vibe_mode: GroupChatMode,
    routing: RoutingResult,
    is_direct: bool,
    is_ongoing: bool,
    draft_text: str,
    sent_segments: list[str],
    sent_att_records: list[dict[str, Any]],
    first_sent_ts: float,
    reply_ctx: Any = None,
    platform_msg_ids: list[str] | None = None,
) -> None:
    """Record delivered reply into DAG, session store, room budget, and `after_reply_sent` bus."""
    reply_ts = first_sent_ts or time.time()
    bot_msg_id = f"b_{uuid.uuid4().hex[:12]}"
    sent_joined = "\n".join(s for s in sent_segments if s)
    scheduler.room_budget.record_bot_reply(umo, now=reply_ts, is_ambient=(not is_direct and not is_ongoing))
    async with sess.lock:
        sess.reply_count += 1
        sess.last_reply_at = sess.last_activity = max(sess.last_activity, reply_ts)
        bot_node = sess.dag.add_message(
            msg_id=bot_msg_id, user_id=sess.bot_id, sender_name=sess.bot_id,
            text=sent_joined, timestamp=reply_ts, reply_to_id=msg_id, is_bot=True,
        )
        if routing.topic_id:
            sess.dag.assign_topic(bot_node, routing.topic_id)
        scheduler._persist_session_locked(sess, vibe_mode)
    collected_ids: list[str] = []
    ctx_extra = getattr(reply_ctx, "extra", None)
    _extend_unique_ids(
        collected_ids,
        _pop_platform_msg_ids(scheduler, umo, msg_id),
        platform_msg_ids,
        ctx_extra.get("_platform_msg_ids") if isinstance(ctx_extra, dict) else None,
    )
    metadata = _build_reply_sent_metadata(
        sess=sess, bot_msg_id=bot_msg_id, msg_id=msg_id, vibe_mode=vibe_mode,
        is_direct=is_direct, is_ongoing=is_ongoing, draft_text=draft_text,
        sent_att_records=sent_att_records, reply_ctx=reply_ctx, platform_msg_ids=collected_ids,
    )
    await scheduler.hub.bus.emit(
        "after_reply_sent",
        ReplySentEvent(
            umo=umo, group_id=group_id, reply_text=sent_joined or draft_text, segments=sent_segments,
            persona_id=persona_id, timestamp=reply_ts, metadata=metadata,
        ),
    )
