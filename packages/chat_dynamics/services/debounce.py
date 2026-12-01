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
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_MAX_FRAGMENTS,
    DEFAULT_MAX_TURN_CHARS,
)
from ..models import DebounceItem, DebounceResult

logger = logging.getLogger("chat_dynamics.debounce")

_TOPIC_SHIFT_RE = re.compile(r"^(?:换个话题|另一个问题|另外问(?:个|一下)|说个别的|与此无关)")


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
    BRACKET_PAIRS = (
        ("(", ")"),
        ("[", "]"),
        ("{", "}"),
        ("（", "）"),
        ("【", "】"),
        ("《", "》"),
        ("「", "」"),
    )

    def is_incomplete(self, text: str) -> bool:
        clean = (text or "").strip()
        if not clean:
            return False
        if clean.lower() in self.AUTONOMOUS_COMPLETE:
            return False
        if self.RE_SUSPENSION.match(clean):
            return True
        if clean.count("```") % 2 != 0:
            return True
        for open_b, close_b in self.BRACKET_PAIRS:
            if clean.count(open_b) > clean.count(close_b):
                return True
        if self.RE_ZH_CONJ.search(clean) and not self.RE_ZH_CONJ_EXEMPT.search(clean):
            return True
        if self.RE_EN_CONJ.search(clean) and not self.RE_EN_CONJ_EXEMPT.search(clean):
            return True
        if self.RE_HANGING_PUNCT.search(clean):
            return True
        if len(clean) <= 18 and self.RE_HANGING_HEAD.match(clean):
            return True
        return False


@dataclass(slots=True)
class _DebounceSlot:
    umo: str
    user_id: str
    items: list[DebounceItem] = field(default_factory=list)
    start_time: float = 0.0
    cap_started_at: float = 0.0
    last_touch_time: float = 0.0
    was_extended: bool = False
    dropped_fragments: int = 0
    epoch: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timer_task: asyncio.Task[None] | None = None
    on_flush: Callable[[DebounceResult], Awaitable[None]] | None = None


class DebounceBuffer:
    """Per-(umo, user_id) sliding-window debounce with dynamic incompleteness stretching."""

    def __init__(
        self,
        *,
        base_cooldown: float = DEFAULT_DEBOUNCE_SECONDS,
        extended_cooldown: float = DEFAULT_EXTENDED_COOLDOWN,
        max_cap: float = DEFAULT_DEBOUNCE_MAX_CAP,
        max_fragments: int = DEFAULT_MAX_FRAGMENTS,
        max_turn_chars: int = DEFAULT_MAX_TURN_CHARS,
        clock: Callable[[], float] = time.monotonic,
        detector: IncompletenessDetector | None = None,
    ) -> None:
        self.base_cooldown = max(0.05, float(base_cooldown))
        self.extended_cooldown = max(self.base_cooldown, float(extended_cooldown))
        self.max_cap = max(self.base_cooldown, float(max_cap))
        self.max_fragments = max(1, int(max_fragments))
        self.max_turn_chars = max(256, int(max_turn_chars))
        self._clock = clock
        self.detector = detector or IncompletenessDetector()
        self._slots: dict[tuple[str, str], _DebounceSlot] = {}
        self._master_lock = asyncio.Lock()
        self._session_generations: dict[str, int] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def configure(
        self,
        *,
        base_cooldown: float,
        extended_cooldown: float | None = None,
        max_cap: float | None = None,
        max_fragments: int | None = None,
    ) -> None:
        self.base_cooldown = max(0.05, float(base_cooldown))
        self.extended_cooldown = max(self.base_cooldown, float(extended_cooldown or (self.base_cooldown + 2.0)))
        if max_cap is not None:
            self.max_cap = max(self.extended_cooldown, float(max_cap))
        if max_fragments is not None:
            self.max_fragments = max(1, min(64, int(max_fragments)))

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

    def _extract_locked(self, slot: _DebounceSlot, now: float) -> DebounceResult | None:
        if not slot.items:
            return None
        items = list(slot.items)
        consolidated = self._merge_texts([it.text for it in items], max_chars=self.max_turn_chars)
        meta = {
            "start_time": slot.start_time,
            "end_time": now,
            "duration": max(0.0, round(now - slot.start_time, 3)),
            "was_extended": slot.was_extended,
            "dropped_fragments": slot.dropped_fragments,
            "session_generation": self._session_generations.get(slot.umo, 0),
        }
        slot.items.clear()
        slot.was_extended = False
        slot.dropped_fragments = 0
        slot.start_time = 0.0
        slot.cap_started_at = 0.0
        return DebounceResult(umo=slot.umo, user_id=slot.user_id, consolidated_text=consolidated, items=items, metadata=meta)

    async def ingest(
        self,
        umo: str,
        user_id: str,
        text: str,
        event: Any,
        on_flush: Callable[[DebounceResult], Awaitable[None]],
        *,
        msg_id: str = "",
        reply_to_id: str = "",
        mentioned_users: list[str] | None = None,
        immediate: bool = False,
    ) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        now = float(self._clock())
        key = (umo, user_id)
        flushed: DebounceResult | None = None
        separated: DebounceResult | None = None

        async with self._master_lock:
            if self._closed:
                raise RuntimeError("DebounceBuffer is closed.")
            slot = self._slots.get(key)
            if slot is None:
                slot = _DebounceSlot(umo=umo, user_id=user_id)
                self._slots[key] = slot

        async with slot.lock:
            if self._closed:
                raise RuntimeError("DebounceBuffer is closed.")
            slot.on_flush = on_flush
            slot.last_touch_time = now

            if slot.items and _TOPIC_SHIFT_RE.match(clean):
                separated = self._extract_locked(slot, now)

            if not slot.items:
                slot.start_time = now
                slot.cap_started_at = now
                slot.was_extended = False
                slot.dropped_fragments = 0

            bounded_text = self._merge_texts([clean], max_chars=self.max_turn_chars)
            slot.items.append(
                DebounceItem(
                    text=bounded_text,
                    event=event,
                    timestamp=now,
                    msg_id=msg_id,
                    reply_to_id=reply_to_id,
                    mentioned_users=list(mentioned_users or ()),
                )
            )
            if len(slot.items) > self.max_fragments:
                slot.dropped_fragments += len(slot.items) - self.max_fragments
                del slot.items[: len(slot.items) - self.max_fragments]

            candidate = self._merge_texts([it.text for it in slot.items], max_chars=self.max_turn_chars)
            incomplete = self.detector.is_incomplete(candidate)
            if incomplete:
                slot.was_extended = True

            elapsed = now - slot.cap_started_at
            remaining_cap = self.max_cap - elapsed

            if immediate or remaining_cap <= 0.0:
                slot.epoch += 1
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()
                flushed = self._extract_locked(slot, now)
            else:
                desired = self.extended_cooldown if incomplete else self.base_cooldown
                delay = max(0.0, min(desired, remaining_cap))
                slot.epoch += 1
                epoch = slot.epoch
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()
                slot.timer_task = self._spawn(self._timer_worker(slot, epoch, delay))

        # Dispatch callbacks strictly outside slot.lock.
        if separated is not None:
            self._spawn(self._safe_dispatch(on_flush, separated))
        if flushed is not None:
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
            result = self._extract_locked(slot, float(self._clock()))
            callback = slot.on_flush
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

    async def reset_session(self, umo: str) -> None:
        async with self._master_lock:
            self._session_generations[umo] = self._session_generations.get(umo, 0) + 1
            keys = [k for k in self._slots if k[0] == umo]
            slots = [self._slots.pop(k) for k in keys]
        for slot in slots:
            async with slot.lock:
                slot.epoch += 1
                slot.items.clear()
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
        key = (umo, user_id)
        async with self._master_lock:
            slot = self._slots.get(key)
        if slot is None:
            return False
        async with slot.lock:
            had = bool(slot.items)
            slot.epoch += 1
            slot.items.clear()
            slot.was_extended = False
            slot.dropped_fragments = 0
            if slot.timer_task and not slot.timer_task.done():
                slot.timer_task.cancel()
        return had

    async def close(self) -> None:
        self._closed = True
        async with self._master_lock:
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
