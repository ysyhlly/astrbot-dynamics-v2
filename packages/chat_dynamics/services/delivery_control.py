"""Barge-in delivery control, cancellable awaits, auto-quote resolution, and interruptible pacing."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..defaults import DEFAULT_INTER_BURST_INTERVAL, DEFAULT_PRIVATE_DELAY_SCALE
from ..sdk import ReplySentEvent
from .debounce import ROOM_SLOT_KEY
from .graph_identity import bind_delivery
from .platform_send import DeliveryUncertain, extract_receipt_msg_ids
from .reply_metadata import _build_reply_sent_metadata
from .turn_input import explicit_stop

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
    decided_to_reply: bool = False
    sent_any: bool = False
    first_sent_ts: float = 0.0
    dispatch_started: bool = False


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
    scheduler: CoreDialogueScheduler,
    *,
    umo: str,
    user_id: str,
    is_private: bool,
    replied_out: list[bool] | None = None,
    incoming_text: str = "",
    bot_names=(),
) -> bool:
    """Coalesce new input before dispatch. An active reply needs an explicit stop from its recipient."""
    stop = explicit_stop(incoming_text, bot_names)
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
                if d.target_speakers and user_id not in d.target_speakers:
                    continue
                committed = d.dispatch_started or d.sent_any
                if (stop or (not committed and d.can_barge_in_pre_send)) and not d.cancel_ev.is_set():
                    d.cancel_ev.set()
                    triggered = True
                    if replied_out is not None and (d.decided_to_reply or d.sent_any):
                        replied_out.append(True)
            elif not d.is_set():
                d.set()
                triggered = True
    return triggered


async def await_cancellable(coro: Any, cancel_ev: asyncio.Event | None) -> tuple[bool, Any]:
    """Await `coro` (coroutine or Task) while aborting immediately when `cancel_ev` fires."""
    if cancel_ev is None:
        return False, await coro
    if cancel_ev.is_set():
        if isinstance(coro, asyncio.Task):
            if not coro.done():
                coro.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await coro
        elif inspect.iscoroutine(coro):
            coro.close()
        return True, None
    work = coro if isinstance(coro, asyncio.Task) else asyncio.create_task(coro)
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
    on_dispatch_cancelled: Callable[[], None] | None = None,
    resolve_quote_msg_id: Callable[[], str] | None = None,
    sent_attachments_out: list[dict[str, Any]] | None = None,
    platform_msg_ids_out: list[str] | None = None,
    timing_out: dict[str, float] | None = None,
    before_segment: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[list[str], bool]:
    """Deliver text segments and sticker/image attachments as separate chat bubbles."""
    trigger_msg_id = str(base_meta.get("trigger_msg_id") or "")
    if trigger_msg_id:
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
        t_sleep0 = time.monotonic()
        if await _sleep_interruptible(scheduler, seg.delay_seconds, cancel_ev):
            break
        if before_segment is not None and not await before_segment():
            break
        if timing_out is not None and not sent_any:
            timing_out["opening_sleep_ms"] = (time.monotonic() - t_sleep0) * 1000.0
        meta = {**base_meta, "segment_index": idx, "segment_total": total, "attachments": [], "_platform_msg_ids": []}
        _attach_quote_if_first(meta)
        res: Any = None
        t_send0 = time.monotonic()
        try:
            if scheduler._segment_sender is not None:
                res = await scheduler._segment_sender(umo, group_id, seg.text, meta)
                if res is False:
                    clean_atts.clear()
                    break
        except asyncio.CancelledError:
            # The call may have reached the platform. Pre-send waits and
            # admission checks are outside this block and can release normally.
            if not sent_any and on_dispatch_cancelled:
                on_dispatch_cancelled()
            raise
        except DeliveryUncertain:
            if not sent_any and base_meta.get("proactive"):
                raise
            clean_atts.clear()
            break
        except Exception as exc:
            logger.warning("Text segment %d delivery failed (%s)", idx, type(exc).__name__)
            clean_atts.clear()
            break
        if timing_out is not None and not sent_any:
            done_mono = time.monotonic()
            timing_out["first_send_ms"] = (done_mono - t_send0) * 1000.0
            timing_out["first_send_mono"] = done_mono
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
            t_sleep0 = time.monotonic()
            if await _sleep_interruptible(scheduler, delay, cancel_ev):
                break
            if before_segment is not None and not await before_segment():
                break
            if timing_out is not None and not sent_any:
                timing_out["opening_sleep_ms"] = (time.monotonic() - t_sleep0) * 1000.0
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
            t_send0 = time.monotonic()
            try:
                if scheduler._segment_sender is not None:
                    res = await scheduler._segment_sender(umo, group_id, "", meta)
                    if res is False:
                        continue
            except asyncio.CancelledError:
                if not sent_any and on_dispatch_cancelled:
                    on_dispatch_cancelled()
                raise
            except DeliveryUncertain:
                if not sent_any and base_meta.get("proactive"):
                    raise
                break
            except Exception as exc:
                logger.warning("Attachment %d delivery failed (%s)", att_idx, type(exc).__name__)
                continue
            if timing_out is not None and not sent_any:
                done_mono = time.monotonic()
                timing_out["first_send_ms"] = (done_mono - t_send0) * 1000.0
                timing_out["first_send_mono"] = done_mono
            receipts = [mid for mid in extract_receipt_msg_ids([meta.get("_platform_msg_ids"), res])
                        if mid not in platform_msg_ids]
            _extend_unique_ids(platform_msg_ids, receipts)
            _mark_first_sent()
            sent_attachments = True
            if sent_attachments_out is not None:
                sent_attachments_out.append({**att, "platform_msg_ids": receipts} if att.get("sticker_id") else att)

    if platform_msg_ids:
        if trigger_msg_id:
            _stash_platform_msg_ids(scheduler, umo, trigger_msg_id, platform_msg_ids)
        if isinstance(base_meta.get("_platform_msg_ids"), list):
            _extend_unique_ids(base_meta["_platform_msg_ids"], platform_msg_ids)
        if platform_msg_ids_out is not None:
            _extend_unique_ids(platform_msg_ids_out, platform_msg_ids)

    if not sent_texts and sent_attachments:
        return [""], True
    return sent_texts, sent_attachments


async def finalize_sent_reply(
    scheduler: CoreDialogueScheduler,
    *,
    sess: UMOSession, umo: str, group_id: str, msg_id: str, persona_id: str,
    vibe_mode: GroupChatMode, routing: RoutingResult, is_direct: bool, is_ongoing: bool,
    draft_text: str,
    sent_segments: list[str],
    sent_att_records: list[dict[str, Any]],
    first_sent_ts: float,
    reply_ctx: Any = None,
    platform_msg_ids: list[str] | None = None,
    defer_emit: bool = False,
) -> ReplySentEvent:
    """Record delivered reply into DAG, session store, room budget, and (unless deferred) `after_reply_sent` bus."""
    reply_ts = first_sent_ts or time.time()
    collected_ids = _pop_platform_msg_ids(scheduler, umo, msg_id)
    extra = getattr(reply_ctx, "extra", None)
    _extend_unique_ids(collected_ids, platform_msg_ids, extra.get("_platform_msg_ids") if isinstance(extra, dict) else None)
    bot_msg_id = f"b_{uuid.uuid4().hex[:12]}"
    if isinstance(extra, dict) and extra.get("_local_catchup"):
        draft_text, sent_segments = "〔本群记录查询〕", ["〔本群记录查询〕"]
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
        bind_delivery(sess.dag, bot_node, collected_ids, sent_segments, sent_att_records)
        scheduler._persist_session_locked(sess, vibe_mode)
    metadata = _build_reply_sent_metadata(
        sess=sess, bot_msg_id=bot_msg_id, msg_id=msg_id, vibe_mode=vibe_mode,
        is_direct=is_direct, is_ongoing=is_ongoing, draft_text=draft_text,
        sent_att_records=sent_att_records, reply_ctx=reply_ctx, platform_msg_ids=collected_ids,
    )
    sent_event = ReplySentEvent(
        umo=umo, group_id=group_id, reply_text=sent_joined or draft_text, segments=sent_segments,
        persona_id=persona_id, timestamp=reply_ts, metadata=metadata,
    )
    if not defer_emit:
        await scheduler.hub.bus.emit("after_reply_sent", sent_event)
    return sent_event


def _pacing_elapsed(ctx, trace, budget_enter: float, now: float, *, is_private: bool, short_close: bool) -> float:
    """Count time already spent reading and deciding once, for local public replies."""
    from ..sdk.model_profiles import backend

    elapsed = max(0.0, now - budget_enter)
    if is_private or short_close or not ctx.group_id:
        return elapsed
    rollout = ctx.extra.get("_rl_rollout")
    if (not isinstance(rollout, dict) or backend(
            rollout.get("provider_id"), rollout.get("model_name"), "text") != "llama.cpp"):
        return elapsed
    last = getattr(trace, "last_msg_mono", None)
    flushed = getattr(trace, "flush_mono", None)
    if (type(last) in (int, float) and type(flushed) in (int, float)
            and 0 < last <= flushed <= budget_enter <= now):
        # Only credit the configured aggregation window, not an ancient event timestamp.
        elapsed += flushed - last if flushed - last <= 10.0 else 0.0
        elapsed += budget_enter - flushed
    return elapsed


async def build_and_deliver_draft(
    scheduler: CoreDialogueScheduler,
    *,
    sess: UMOSession, turn: Any, batch_plan: Any, delivery: ActiveDelivery, ctx: Any,
    umo: str, group_id: str, msg_id: str, target_uid: str, target_text: str, persona_id: str,
    vibe_mode: GroupChatMode, mpm: float, routing: RoutingResult, decision: Any,
    draft_text: str, staged_atts: list[dict[str, Any]], short_close: bool,
    allow_ambient_skip: bool, is_direct: bool, is_ongoing: bool, snapshot_id: int,
    budget_enter: float, trace: Any, pending_sent: list[ReplySentEvent] | None,
) -> bool:
    """Run draft middleware, closure/skip gates, pacer, segment delivery, trace record, and finalize."""
    from ..models import PacedPlan, PacedSegment
    from ..sdk import ReplyDraft
    from . import latency_trace as lt
    from . import tuning_sync as ts
    from .image_context import guard_private_image_reaction, has_unsupported_punctuation_claim
    from .reply_clock import ground_clock_claim
    from .reply_output import public_text

    generation_dag = sess.dag
    cancel_ev = delivery.cancel_ev
    if not short_close and allow_ambient_skip and not staged_atts and ts.is_ambient_skip_reply(draft_text):
        scheduler.room_budget.record_ambient_skip(umo)
        scheduler.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False, action="ignore", reason="ambient_self_skip", backend="reply_gate", confidence=1.0)
        if snapshot_id > 0:
            scheduler.store.update_decision_snapshot_action(snapshot_id, action="ambient_self_skip", decision_json={**decision.to_dict(), "should_reply": False, "action": "ambient_self_skip", "reason": "ambient_self_skip"})
        return False
    draft = ReplyDraft(umo=umo, group_id=group_id, persona_id=persona_id, text=(draft_text or "").strip(), attachments=[] if short_close else staged_atts, metadata={"decision": decision.to_dict(), "trigger_msg_id": msg_id})
    if group_id and not sess.is_private:
        draft.metadata["visual_sticker_ids"] = tuple(ctx.extra.get("visual_sticker_candidates") or ())
        draft.metadata["visual_sticker_aliases"] = ctx.extra.get("visual_sticker_aliases") or {}
    t_draft0 = time.monotonic()
    draft = await scheduler.hub.bus.run_middleware("after_reply_draft", draft)
    trace.after_draft_ms = (time.monotonic() - t_draft0) * 1000.0
    draft.text = guard_private_image_reaction(ctx, scheduler.pacer.style_shaper.clean_media_placeholders(public_text(draft.text)))
    draft.text = ground_clock_claim(ctx, draft.text)
    if has_unsupported_punctuation_claim(ctx, draft.text):
        scheduler.store.record_decision(
            umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False, action="ignore",
            reason="unsupported_punctuation_claim", backend="reply_gate", confidence=1.0,
        )
        return False
    if not sess.is_private and not short_close and ts.is_ambient_skip_reply(draft.text):
        draft.text = ""
    if cancel_ev.is_set() or not scheduler.debounce.is_turn_current(turn) or draft.suppress or (not draft.text.strip() and not draft.attachments):
        return False
    if short_close:
        if not ts.is_short_group_closure(draft.text):
            reason = "closure_skip" if ts.is_ambient_skip_reply(draft.text) else "closure_invalid"
            scheduler.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False, action="close", reason=reason, backend="reply_gate", confidence=1.0)
            if snapshot_id > 0:
                scheduler.store.update_decision_snapshot_action(snapshot_id, action="close", decision_json={**decision.to_dict(), "should_reply": False, "reason": reason})
            return False
        draft.attachments = []
    if ctx.extra.get("_local_catchup") and draft.text.strip() and not short_close:
        draft.attachments.clear()
        plan = PacedPlan(segments=[PacedSegment(text=draft.text, delay_seconds=0.0)], mode=vibe_mode.value, backend="local_digest")
    elif draft.text.strip():
        plan = await scheduler._invoke_pacer(
            text=draft.text, mode=vibe_mode, input_text=target_text, mpm=mpm,
            elapsed_gen_seconds=_pacing_elapsed(ctx, trace, budget_enter, time.monotonic(),
                                                is_private=sess.is_private, short_close=short_close),
            delay_scale=decision.delay_scale,
            jitter_seed=f"{umo}:{msg_id}", target_length="brief" if short_close else decision.length, is_private=sess.is_private,
        )
        if short_close and (len(plan.segments) != 1 or not ts.is_short_group_closure(plan.segments[0].text)):
            return False
    else:
        plan = PacedPlan(segments=[PacedSegment(text="", delay_seconds=0.0)], mode=vibe_mode.value, backend="attachment_only")

    target_msg_ids = {msg_id, *batch_plan.merged_msg_ids}

    async def _before_send() -> bool:
        if (not scheduler.config.is_scope_enabled(group_id, is_private=sess.is_private, umo=umo)
                or scheduler.is_shadow_mode_for(group_id, umo=umo) or sess.cooldown_until > time.time()):
            return False
        if not delivery.dispatch_started:
            # A platform send can already be visible before its receipt is returned.
            delivery.dispatch_started = True
            scheduler.debounce.finish_judging(turn)
        return not cancel_ev.is_set()

    def _on_first_send(send_ts: float) -> None:
        delivery.sent_any, delivery.first_sent_ts = True, send_ts

    sent_att_records: list[dict[str, Any]] = []
    timing_out: dict[str, float] = {}
    sent_segments, sent_atts = await deliver_paced_segments(
        scheduler, umo=umo, group_id=group_id, plan=plan, attachments=draft.attachments, base_meta={"trigger_msg_id": msg_id},
        cancel_ev=cancel_ev, is_private=sess.is_private, delay_scale=decision.delay_scale, on_first_send=_on_first_send,
        resolve_quote_msg_id=lambda: resolve_auto_quote_msg_id(sess, msg_id=msg_id, target_msg_ids=target_msg_ids, split_multi_direct=batch_plan.split_multi_direct),
        sent_attachments_out=sent_att_records, timing_out=timing_out, before_segment=_before_send,
    )
    if sess.dag is not generation_dag:
        _pop_platform_msg_ids(scheduler, umo, msg_id)
        return False
    if not sent_segments and not sent_atts:
        return False
    trace.opening_sleep_ms, trace.first_send_ms = float(timing_out.get("opening_sleep_ms", 0.0)), float(timing_out.get("first_send_ms", 0.0))
    lt.finalize_trace_delivery(trace, first_send_mono=float(timing_out.get("first_send_mono", 0.0)), ctx_extra=ctx.extra)
    scheduler.latency_tracker.record(trace)
    sent_ev = await finalize_sent_reply(
        scheduler, sess=sess, umo=umo, group_id=group_id, msg_id=msg_id, persona_id=persona_id, vibe_mode=vibe_mode,
        routing=routing, is_direct=is_direct, is_ongoing=is_ongoing, draft_text=draft.text, sent_segments=sent_segments,
        sent_att_records=sent_att_records, first_sent_ts=delivery.first_sent_ts, reply_ctx=ctx, defer_emit=(pending_sent is not None),
    )
    if pending_sent is not None:
        pending_sent.append(sent_ev)
    return True
