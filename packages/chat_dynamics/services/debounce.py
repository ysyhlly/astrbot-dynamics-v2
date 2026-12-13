"""Sliding-window burst debounce aggregation (碎发聚合) with incompleteness stretching."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..defaults import (
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
    DEFAULT_DIRECT_TAIL_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_MAX_FRAGMENTS,
    DEFAULT_MAX_TURN_CHARS,
    DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
    DEFAULT_PENDING_INPUT_TIMEOUT,
)
from ..models import DebounceItem, DebounceResult
from .pending_input import PendingInputManager, SoftTimeoutCallback

logger = logging.getLogger("chat_dynamics.debounce")

_TOPIC_SHIFT_RE = re.compile(r"^(?:换个话题|另一个问题|另外问(?:个|一下)|说个别的|与此无关)")
ROOM_SLOT_KEY = "__room__"
_BUSY_RESUME_SHORT_DELAY = 0.05


class IncompletenessDetector:
    """Zero-dependency bilingual incompleteness detector for turn-taking debounce."""

    RE_ZH_CONJ = re.compile(
        r"(?:因为|所以|但是|但|而且|并且|如果|要是|假如|虽然|虽说|不过|然后|还有|以及|或者|或是|另外|话说|就是说|也就是|比如|譬如|哪怕|万一|既然|不仅|况且|除非|免得|以防|只要|只有)"
        r"[，,、:：…\.。 \t~～]*$",
        re.IGNORECASE,
    )
    RE_ZH_CONJ_EXEMPT = re.compile(r"(?:然后呢|所以呢|不过如此|知其所以然|理所当然)[？?。！!\s]*$")
    RE_EN_CONJ = re.compile(
        r"\b(?:and|or|but|because|so|if|then|although|even\s+though|also|plus|yet|while|when|since|unless|until|otherwise|cuz|cos)\b"
        r"[\s.,:;~…—\-_]*$",
        re.IGNORECASE,
    )
    RE_EN_CONJ_EXEMPT = re.compile(
        r"\b(?:think|hope|guess|suppose|believe|told\s+you|see\s+you|okay|ok|alright)\s+(?:so|then)\b[\s.!?]*$",
        re.IGNORECASE,
    )
    RE_HANGING_PUNCT = re.compile(r"(?:\.{2,}|…+|。{2,}|——+|—+|--+|[,，、\\:：;；])\s*$")
    RE_SUSPENSION = re.compile(
        r"^\s*(?:等一下|等等|稍等|稍等一下|等我一下|等下|等会|等会儿|慢着|别急|先别|马上来|"
        r"wait|hold\s+on|one\s+sec|sec|gimme\s+a\s+sec|brb)[\s.,!~…—\-]*$",
        re.IGNORECASE,
    )
    RE_HANGING_HEAD = re.compile(
        r"^\s*(?:我刚才|刚才|刚刚|关于|至于|对于|按照|根据|如果说|我想说|实际上|其实|你看|还有)[^。！？!?]+$"
    )
    AUTONOMOUS_COMPLETE = frozenset(
        {
            "好", "好的", "行", "不行", "可以", "收到", "明白", "对", "对的", "是的", "不是",
            "没问题", "知道", "知道了", "不用", "谢谢", "没事", "算了", "6", "666", "确实",
            "赞", "早", "晚安", "拜拜", "再见", "哈哈", "哈哈哈", "草",
            "ok", "okay", "kk", "yes", "no", "yep", "nope", "sure", "fine", "thanks", "ty", "lol",
        }
    )
    BRACKET_PAIRS = (("(", ")"), ("[", "]"), ("{", "}"), ("（", "）"), ("【", "】"), ("《", "》"), ("「", "」"))

    def is_incomplete(self, text: str) -> bool:
        clean = (text or "").strip()
        if not clean or clean.lower() in self.AUTONOMOUS_COMPLETE:
            return False
        if self.RE_SUSPENSION.match(clean) or clean.count("```") % 2 != 0:
            return True
        if any(clean.count(o) > clean.count(c) for o, c in self.BRACKET_PAIRS):
            return True
        if self.RE_ZH_CONJ.search(clean) and not self.RE_ZH_CONJ_EXEMPT.search(clean):
            return True
        if self.RE_EN_CONJ.search(clean) and not self.RE_EN_CONJ_EXEMPT.search(clean):
            return True
        return bool(self.RE_HANGING_PUNCT.search(clean) or (len(clean) <= 18 and self.RE_HANGING_HEAD.match(clean)))


@dataclass(slots=True)
class _DebounceSlot:
    umo: str
    user_id: str
    items: list[DebounceItem] = field(default_factory=list)
    start_time: float = 0.0
    cap_started_at: float = 0.0
    last_touch_time: float = 0.0
    due_at: float = 0.0
    eff_cap: float = DEFAULT_DEBOUNCE_MAX_CAP
    was_extended: bool = False
    has_direct_tail: bool = False
    deferred_while_busy: bool = False
    dropped_fragments: int = 0
    coalesce_count: int = 0
    input_deadline: float | None = None
    epoch: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timer_task: asyncio.Task[None] | None = None
    on_flush: Callable[[DebounceResult], Awaitable[None]] | None = None


class DebounceBuffer:
    """Sliding-window debounce supporting per-user and room-level batching with busy-pause."""

    def __init__(
        self,
        *,
        base_cooldown: float = DEFAULT_DEBOUNCE_SECONDS,
        extended_cooldown: float = DEFAULT_EXTENDED_COOLDOWN,
        max_cap: float = DEFAULT_DEBOUNCE_MAX_CAP,
        max_fragments: int = DEFAULT_MAX_FRAGMENTS,
        max_turn_chars: int = DEFAULT_MAX_TURN_CHARS,
        room_batch_enabled: bool = True,
        direct_tail_seconds: float = DEFAULT_DIRECT_TAIL_SECONDS,
        direct_complete_tail_seconds: float = DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
        pending_input_timeout: float = DEFAULT_PENDING_INPUT_TIMEOUT,
        pending_input_soft_timeout: float = DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        detector: IncompletenessDetector | None = None,
    ) -> None:
        self.base_cooldown = max(0.05, float(base_cooldown))
        self.extended_cooldown = max(self.base_cooldown, float(extended_cooldown))
        self.max_cap = max(self.base_cooldown, float(max_cap))
        self.max_fragments, self.max_turn_chars = max(1, int(max_fragments)), max(256, int(max_turn_chars))
        self.room_batch_enabled = bool(room_batch_enabled)
        self.direct_tail_seconds = max(0.0, min(10.0, float(direct_tail_seconds)))
        self.direct_complete_tail_seconds = max(0.0, min(10.0, float(direct_complete_tail_seconds)))
        self._clock = clock
        self.detector = detector or IncompletenessDetector()
        self.pending = PendingInputManager(
            pending_input_timeout=pending_input_timeout, pending_input_soft_timeout=pending_input_soft_timeout, clock=clock
        )
        self._slots: dict[tuple[str, str], _DebounceSlot] = {}
        self._busy_umos: set[str] = set()
        self._master_lock = asyncio.Lock()
        self._session_generations: dict[str, int] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def configure(
        self,
        *,
        base_cooldown: float | None = None,
        extended_cooldown: float | None = None,
        max_cap: float | None = None,
        max_fragments: int | None = None,
        room_batch_enabled: bool | None = None,
        direct_tail_seconds: float | None = None,
        direct_complete_tail_seconds: float | None = None,
        pending_input_timeout: float | None = None,
        pending_input_soft_timeout: float | None = None,
    ) -> None:
        if base_cooldown is not None:
            self.base_cooldown = max(0.05, float(base_cooldown))
        if extended_cooldown is not None:
            self.extended_cooldown = max(self.base_cooldown, float(extended_cooldown))
        elif base_cooldown is not None:
            self.extended_cooldown = max(self.base_cooldown, self.base_cooldown + 2.0)
        if max_cap is not None:
            self.max_cap = max(self.extended_cooldown, float(max_cap))
        if max_fragments is not None:
            self.max_fragments = max(1, min(64, int(max_fragments)))
        if room_batch_enabled is not None:
            self.room_batch_enabled = bool(room_batch_enabled)
        if direct_tail_seconds is not None:
            self.direct_tail_seconds = max(0.0, min(10.0, float(direct_tail_seconds)))
        if direct_complete_tail_seconds is not None:
            self.direct_complete_tail_seconds = max(0.0, min(10.0, float(direct_complete_tail_seconds)))
        self.pending.configure(pending_input_timeout=pending_input_timeout, pending_input_soft_timeout=pending_input_soft_timeout)

    def _effective_direct_tail(self, text: str) -> float:
        clean = (text or "").strip()
        if clean and clean != "[图片]" and (clean[-1] in "。！？?!" or len(clean) >= 10):
            return min(self.direct_complete_tail_seconds, self.direct_tail_seconds)
        return self.direct_tail_seconds

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    @staticmethod
    def _merge_texts(texts: list[str], *, max_chars: int) -> str:
        joined = "\n".join(t.strip() for t in texts if t and t.strip())
        if len(joined) <= max_chars:
            return joined
        half = max(64, max_chars // 2 - 4)
        return f"{joined[:half]}\n...\n{joined[-half:]}"

    def _consolidate_items(self, items: list[DebounceItem]) -> str:
        speakers: list[str] = []
        for it in items:
            uid = (it.user_id or "").strip()
            if uid and uid not in speakers:
                speakers.append(uid)
        if len(speakers) > 1:
            lines = [
                f"[{it.sender_name or it.user_id}]: {it.text.strip()}"
                for it in items
                if it.text and it.text.strip()
            ]
            return self._merge_texts(lines, max_chars=self.max_turn_chars)
        return self._merge_texts([it.text for it in items], max_chars=self.max_turn_chars)

    def _reset_slot_state_locked(self, slot: _DebounceSlot) -> None:
        slot.items.clear()
        slot.was_extended = False
        slot.has_direct_tail = False
        slot.deferred_while_busy = False
        slot.dropped_fragments = 0
        slot.coalesce_count = 0
        slot.input_deadline = None
        slot.start_time = 0.0
        slot.cap_started_at = 0.0
        slot.due_at = 0.0
        slot.eff_cap = self.max_cap

    def _extract_locked(self, slot: _DebounceSlot, now: float) -> DebounceResult | None:
        if not slot.items:
            return None
        items = list(slot.items)
        consolidated = self._consolidate_items(items)
        is_room = slot.user_id == ROOM_SLOT_KEY
        res_user_id = (items[-1].user_id or slot.user_id) if is_room else slot.user_id
        meta = {
            "start_time": slot.start_time,
            "end_time": now,
            "duration": max(0.0, round(now - slot.start_time, 3)),
            "was_extended": slot.was_extended,
            "has_direct_tail": slot.has_direct_tail,
            "room_batch": is_room,
            "dropped_fragments": slot.dropped_fragments,
            "coalesce_count": slot.coalesce_count,
            "input_deadline": slot.input_deadline,
            "pending_started_at": slot.start_time,
            "session_generation": self._session_generations.get(slot.umo, 0),
        }
        self._reset_slot_state_locked(slot)
        return DebounceResult(
            umo=slot.umo, user_id=res_user_id, consolidated_text=consolidated, items=items, metadata=meta
        )

    async def set_umo_busy(self, umo: str, busy: bool) -> None:
        """Pause flushes while a UMO is generating/sending, then dispatch accumulated items on idle."""
        slots: list[_DebounceSlot] = []
        async with self._master_lock:
            if self._closed:
                return
            if busy:
                self._busy_umos.add(umo)
                return
            self._busy_umos.discard(umo)
            slots = [slot for (s_umo, _), slot in self._slots.items() if s_umo == umo]

        now = float(self._clock())
        for slot in slots:
            async with slot.lock:
                if self._closed or not slot.items or umo in self._busy_umos:
                    continue
                was_deferred = slot.deferred_while_busy
                cap_expired = slot.cap_started_at > 0.0 and (now - slot.cap_started_at) >= slot.eff_cap
                remaining = max(0.0, slot.due_at - now) if slot.due_at > 0.0 else 0.0
                timer_alive = slot.timer_task is not None and not slot.timer_task.done()

                if was_deferred or cap_expired or not timer_alive or remaining <= _BUSY_RESUME_SHORT_DELAY:
                    slot.deferred_while_busy = False
                    last_uid = slot.items[-1].user_id
                    same_texts = [it.text for it in slot.items if not it.user_id or it.user_id == last_uid]
                    merged_same = self._merge_texts(same_texts, max_chars=self.max_turn_chars)
                    slot_incomplete = self.detector.is_incomplete(merged_same)
                    eff_dir = self._effective_direct_tail(merged_same)
                    target_tail = self.extended_cooldown if slot_incomplete else (min(eff_dir, self.base_cooldown) if slot.has_direct_tail else self.base_cooldown)
                    since_touch = max(0.0, now - slot.last_touch_time) if slot.last_touch_time > 0.0 else target_tail
                    touch_grace = max(0.0, target_tail - since_touch) if not cap_expired else 0.0
                    if cap_expired:
                        delay = _BUSY_RESUME_SHORT_DELAY
                    elif was_deferred or remaining <= _BUSY_RESUME_SHORT_DELAY:
                        delay = max(_BUSY_RESUME_SHORT_DELAY, touch_grace)
                    else:
                        delay = max(remaining, touch_grace)
                    if slot.has_direct_tail and not slot_incomplete:
                        delay = min(delay, max(_BUSY_RESUME_SHORT_DELAY, eff_dir))
                    slot.epoch += 1
                    epoch = slot.epoch
                    if slot.timer_task and not slot.timer_task.done():
                        slot.timer_task.cancel()
                    slot.due_at = now + delay
                    slot.timer_task = self._spawn(self._timer_worker(slot, epoch, delay))

    async def ingest(
        self,
        umo: str,
        user_id: str,
        text: str,
        event: Any,
        on_flush: Callable[[DebounceResult], Awaitable[None]],
        *,
        sender_name: str = "",
        msg_id: str = "",
        reply_to_id: str = "",
        mentioned_users: list[str] | None = None,
        image_attachments: list[dict[str, Any]] | None = None,
        immediate: bool = False,
        room_batch: bool = False,
        direct_tail: bool = False,
        base_cooldown: float | None = None,
        dispatch_async: bool = False,
    ) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        now = float(self._clock())
        use_room_slot = bool(room_batch and self.room_batch_enabled)
        slot_user_id = ROOM_SLOT_KEY if use_room_slot else user_id
        key = (umo, slot_user_id)
        flushed: DebounceResult | None = None
        separated: DebounceResult | None = None

        async with self._master_lock:
            if self._closed:
                raise RuntimeError("DebounceBuffer is closed.")
            slot = self._slots.get(key)
            if slot is None:
                if len(self._slots) >= 512:
                    idle_keys = [k for k, s in self._slots.items() if not s.items and (s.timer_task is None or s.timer_task.done())]
                    for k in idle_keys[:128]:
                        self._slots.pop(k, None)
                slot = _DebounceSlot(umo=umo, user_id=slot_user_id)
                self._slots[key] = slot

        async with slot.lock:
            if self._closed:
                raise RuntimeError("DebounceBuffer is closed.")
            is_busy = umo in self._busy_umos
            slot.on_flush = on_flush
            slot.last_touch_time = now

            topic_shift = bool(_TOPIC_SHIFT_RE.match(clean))
            if not is_busy and slot.items and topic_shift:
                separated = self._extract_locked(slot, now)

            if topic_shift:
                self.pending.clear_user(umo, user_id)
                prior_items, prior_start, prior_deadline, prior_coalesces = [], 0.0, None, 0
            else:
                prior_items, prior_start, prior_deadline, prior_coalesces = self.pending.claim_for_user(umo, user_id, now=now)
            if prior_items:
                if slot.items:
                    slot.items[:] = sorted([*prior_items, *slot.items], key=lambda it: it.timestamp)
                else:
                    slot.items[:] = prior_items
                    slot.cap_started_at = now
                if not slot.start_time or (prior_start > 0.0 and prior_start < slot.start_time):
                    slot.start_time = prior_start or now
                slot.input_deadline = prior_deadline
                slot.coalesce_count = max(slot.coalesce_count, prior_coalesces + 1)

            if not slot.items:
                slot.start_time = now
                slot.cap_started_at = now
                slot.was_extended = False
                slot.has_direct_tail = False
                slot.deferred_while_busy = False
                slot.dropped_fragments = 0
                slot.coalesce_count = 0
                slot.input_deadline = None

            if direct_tail:
                slot.has_direct_tail = True

            bounded_text = self._merge_texts([clean], max_chars=self.max_turn_chars)
            slot.items.append(
                DebounceItem(
                    text=bounded_text, event=event, timestamp=now, msg_id=msg_id, reply_to_id=reply_to_id,
                    mentioned_users=list(mentioned_users or ()), image_attachments=list(image_attachments or ()),
                    user_id=user_id, sender_name=sender_name or user_id,
                )
            )
            if len(slot.items) > self.max_fragments:
                slot.dropped_fragments += len(slot.items) - self.max_fragments
                del slot.items[: len(slot.items) - self.max_fragments]

            same_speaker_texts = [it.text for it in slot.items if not it.user_id or it.user_id == user_id]
            candidate = self._merge_texts(same_speaker_texts or [bounded_text], max_chars=self.max_turn_chars)
            incomplete = self.detector.is_incomplete(candidate)
            if incomplete:
                slot.was_extended = True

            eff_base = max(0.05, float(base_cooldown)) if base_cooldown is not None else self.base_cooldown
            eff_ext = max(eff_base, self.extended_cooldown if eff_base <= self.base_cooldown else eff_base + 1.5)
            eff_cap = max(eff_ext, self.max_cap)
            slot.eff_cap = eff_cap

            elapsed = now - slot.cap_started_at
            remaining_cap = eff_cap - elapsed

            desired = eff_ext if incomplete else eff_base
            if slot.has_direct_tail and not incomplete:
                desired = min(self._effective_direct_tail(candidate), desired)

            if is_busy:
                slot.epoch += 1
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()
                if immediate or remaining_cap <= 0.0:
                    slot.timer_task, slot.deferred_while_busy, slot.due_at = None, True, now
                else:
                    delay = max(0.0, min(desired, remaining_cap))
                    slot.due_at = now + delay
                    slot.timer_task = self._spawn(self._timer_worker(slot, slot.epoch, delay))
            elif immediate or remaining_cap <= 0.0:
                slot.epoch += 1
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()
                flushed = self._extract_locked(slot, now)
            else:
                delay = max(0.0, min(desired, remaining_cap))
                slot.epoch += 1
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()
                slot.due_at = now + delay
                slot.timer_task = self._spawn(self._timer_worker(slot, slot.epoch, delay))

        # Dispatch callbacks strictly outside slot.lock.
        if separated is not None:
            self._spawn(self._safe_dispatch(on_flush, separated))
        if flushed is not None:
            if dispatch_async:
                self._spawn(self._safe_dispatch(on_flush, flushed))
            else:
                await self._safe_dispatch(on_flush, flushed)

    async def _timer_worker(self, slot: _DebounceSlot, epoch: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        result: DebounceResult | None = None
        callback: Callable[[DebounceResult], Awaitable[None]] | None = None
        async with slot.lock:
            if self._closed or slot.epoch != epoch or not slot.items:
                return
            if slot.umo in self._busy_umos:
                slot.deferred_while_busy = True
                return
            result = self._extract_locked(slot, float(self._clock()))
            callback = slot.on_flush
            slot.timer_task = None
        if result is not None and callback is not None:
            await self._safe_dispatch(callback, result)

    async def _safe_dispatch(
        self, callback: Callable[[DebounceResult], Awaitable[None]], result: DebounceResult
    ) -> None:
        gen = int(result.metadata.get("session_generation", 0))
        if gen != self._session_generations.get(result.umo, 0):
            return
        try:
            await callback(result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Debounce flush callback failed for %s/%s: %s", result.umo, result.user_id, exc)

    def begin_judging(self, result: DebounceResult, *, user_id: str = "", items: list[DebounceItem] | None = None) -> None:
        self.pending.begin_judging(result, user_id=user_id or result.user_id, items=items or result.items)

    def is_turn_current(self, result: DebounceResult | None) -> bool:
        return self.pending.is_current(result)

    def finish_judging(self, result: DebounceResult | None) -> None:
        self.pending.finish_judging(result)

    def defer_pending_turn(
        self, result: DebounceResult, *, target_user_id: str, target_items: list[DebounceItem],
        use_soft_timeout: bool, on_soft_timeout: SoftTimeoutCallback | None,
    ) -> bool:
        if self._closed:
            return False
        return self.pending.defer_turn(
            result, target_user_id=target_user_id, target_items=target_items,
            use_soft_timeout=use_soft_timeout, on_soft_timeout=on_soft_timeout,
            spawn_fn=self._spawn, merge_fn=self._consolidate_items,
        )

    def evict_session(self, umo: str) -> None:
        """Synchronously evict slots and pending state for an LRU-evicted UMO."""
        self.pending.clear_session(umo)
        self._session_generations[umo] = self._session_generations.get(umo, 0) + 1
        self._busy_umos.discard(umo)
        for k in [k for k in self._slots if k[0] == umo]:
            slot = self._slots.pop(k)
            slot.epoch += 1
            if slot.timer_task and not slot.timer_task.done():
                slot.timer_task.cancel()

    async def reset_session(self, umo: str) -> None:
        self.pending.clear_session(umo)
        async with self._master_lock:
            self._session_generations[umo] = self._session_generations.get(umo, 0) + 1
            self._busy_umos.discard(umo)
            keys = [k for k in self._slots if k[0] == umo]
            slots = [self._slots.pop(k) for k in keys]
        for slot in slots:
            async with slot.lock:
                slot.epoch += 1
                self._reset_slot_state_locked(slot)
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()

    def active_slot_count(self, umo: str = "") -> int:
        if umo:
            return sum(1 for (s_umo, _), s in self._slots.items() if s_umo == umo and s.items)
        return sum(1 for s in self._slots.values() if s.items)

    def pending_fragment_count(self, umo: str = "") -> int:
        if umo:
            return sum(len(s.items) for (s_umo, _), s in self._slots.items() if s_umo == umo)
        return sum(len(s.items) for s in self._slots.values())

    async def flush_session(self, umo: str, user_id: str = "") -> int:
        """Manually flush pending debounce slots for a UMO (or single user) out-of-lock."""
        now = float(self._clock())
        async with self._master_lock:
            slots = [
                slot
                for (s_umo, s_uid), slot in self._slots.items()
                if s_umo == umo and (not user_id or s_uid == user_id)
            ]
        flushed: list[tuple[Callable[[DebounceResult], Awaitable[None]], DebounceResult]] = []
        for slot in slots:
            async with slot.lock:
                if not slot.items:
                    continue
                slot.epoch += 1
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()
                res = self._extract_locked(slot, now)
                if res is not None and slot.on_flush is not None:
                    flushed.append((slot.on_flush, res))
        for cb, res in flushed:
            await self._safe_dispatch(cb, res)
        return len(flushed)

    async def discard_user(self, umo: str, user_id: str) -> bool:
        """Cancel and clear pending debounce fragments for a single user without firing on_flush."""
        async with self._master_lock:
            per_user_slot = self._slots.get((umo, user_id))
            room_slot = self._slots.get((umo, ROOM_SLOT_KEY)) if user_id != ROOM_SLOT_KEY else None

        had = self.pending.clear_user(umo, user_id)
        if per_user_slot is not None:
            async with per_user_slot.lock:
                if per_user_slot.items:
                    had = True
                per_user_slot.epoch += 1
                self._reset_slot_state_locked(per_user_slot)
                if per_user_slot.timer_task and not per_user_slot.timer_task.done():
                    per_user_slot.timer_task.cancel()

        if room_slot is not None:
            async with room_slot.lock:
                kept = [it for it in room_slot.items if it.user_id != user_id]
                if len(kept) != len(room_slot.items):
                    had = True
                    if not kept:
                        room_slot.epoch += 1
                        self._reset_slot_state_locked(room_slot)
                        if room_slot.timer_task and not room_slot.timer_task.done():
                            room_slot.timer_task.cancel()
                    else:
                        room_slot.items[:] = kept
                        room_slot.start_time = kept[0].timestamp
        return had

    async def close(self) -> None:
        self._closed = True
        self.pending.close()
        async with self._master_lock:
            self._busy_umos.clear()
            slots = list(self._slots.values())
            self._slots.clear()
        for slot in slots:
            if slot.timer_task and not slot.timer_task.done():
                slot.timer_task.cancel()
        current = asyncio.current_task()
        pending = [t for t in list(self._background_tasks) if t is not current and not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
