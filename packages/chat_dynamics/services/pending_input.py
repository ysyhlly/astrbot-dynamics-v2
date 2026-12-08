"""Per-speaker pending-input manager for semantic completion waits (`action=wait`)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..defaults import DEFAULT_PENDING_INPUT_SOFT_TIMEOUT, DEFAULT_PENDING_INPUT_TIMEOUT
from ..models import DebounceItem, DebounceResult

logger = logging.getLogger("chat_dynamics.pending")

SpawnFn = Callable[[Awaitable[Any]], asyncio.Task[Any]]
SoftTimeoutCallback = Callable[[DebounceResult], Awaitable[None]]


@dataclass(slots=True)
class PendingUtterance:
    """Retained fragments for a speaker while judging or waiting for completion."""

    umo: str
    user_id: str
    result: DebounceResult
    items: list[DebounceItem]
    started_at: float
    deadline: float
    awaiting_input: bool = False
    timer_task: asyncio.Task[None] | None = None
    epoch: int = 0
    coalesce_count: int = 0


class PendingInputManager:
    """Tracks in-flight judged turns and deferred incomplete utterances per `(umo, user_id)`."""

    def __init__(
        self,
        *,
        pending_input_timeout: float = DEFAULT_PENDING_INPUT_TIMEOUT,
        pending_input_soft_timeout: float = DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pending_input_timeout = max(1.0, min(300.0, float(pending_input_timeout)))
        self.pending_input_soft_timeout = max(0.0, min(60.0, float(pending_input_soft_timeout)))
        self._clock = clock
        self._entries: dict[tuple[str, str], PendingUtterance] = {}
        self._epoch = 0

    def configure(
        self,
        *,
        pending_input_timeout: float | None = None,
        pending_input_soft_timeout: float | None = None,
    ) -> None:
        if pending_input_timeout is not None:
            self.pending_input_timeout = max(1.0, min(300.0, float(pending_input_timeout)))
        if pending_input_soft_timeout is not None:
            self.pending_input_soft_timeout = max(0.0, min(60.0, float(pending_input_soft_timeout)))

    @staticmethod
    def is_current(result: DebounceResult | None) -> bool:
        return result is not None and not bool(result.metadata.get("superseded"))

    def begin_judging(
        self,
        result: DebounceResult,
        *,
        user_id: str,
        items: list[DebounceItem],
        now: float | None = None,
    ) -> None:
        uid = (user_id or result.user_id or "").strip()
        if not uid or not items or not self.is_current(result):
            return
        cur = float(self._clock()) if now is None else float(now)
        key = (result.umo, uid)
        prev = self._entries.get(key)
        if prev is not None and prev.result is not result:
            self._cancel_entry(prev)
        started_at = float(result.metadata.get("pending_started_at") or result.start_time or cur)
        raw_deadline = result.metadata.get("input_deadline")
        deadline = float(raw_deadline) if isinstance(raw_deadline, (int, float)) and raw_deadline > 0 else (started_at + self.pending_input_timeout)
        self._epoch += 1
        coalesce_count = int(result.metadata.get("coalesce_count") or 0)
        self._entries[key] = PendingUtterance(
            umo=result.umo,
            user_id=uid,
            result=result,
            items=list(items),
            started_at=started_at,
            deadline=deadline,
            awaiting_input=False,
            epoch=self._epoch,
            coalesce_count=coalesce_count,
        )

    def finish_judging(self, result: DebounceResult | None) -> None:
        if result is None:
            return
        for key, entry in list(self._entries.items()):
            if entry.result is result and not entry.awaiting_input:
                self._entries.pop(key, None)

    def claim_for_user(
        self, umo: str, user_id: str, *, now: float | None = None
    ) -> tuple[list[DebounceItem], float, float | None, int]:
        """Claim retained fragments when the same user sends a continuation; supersedes prior turn."""
        uid = (user_id or "").strip()
        if not uid:
            return [], 0.0, None, 0
        entry = self._entries.pop((umo, uid), None)
        if entry is None:
            return [], 0.0, None, 0
        cur = float(self._clock()) if now is None else float(now)
        if entry.timer_task and not entry.timer_task.done():
            entry.timer_task.cancel()
        entry.timer_task = None
        entry.result.metadata["superseded"] = True
        entry.result.metadata["awaiting_input"] = False
        if cur >= entry.deadline:
            return [], 0.0, None, 0
        return list(entry.items), entry.started_at, entry.deadline, entry.coalesce_count

    def defer_turn(
        self,
        result: DebounceResult,
        *,
        target_user_id: str,
        target_items: list[DebounceItem],
        use_soft_timeout: bool,
        on_soft_timeout: SoftTimeoutCallback | None,
        spawn_fn: SpawnFn,
        merge_fn: Callable[[list[DebounceItem]], str],
        now: float | None = None,
    ) -> bool:
        """Park judged fragments until continuation arrives or soft/hard timeout expires."""
        uid = (target_user_id or result.user_id or "").strip()
        if not uid or not target_items or not self.is_current(result):
            return False
        cur = float(self._clock()) if now is None else float(now)
        key = (result.umo, uid)
        existing = self._entries.get(key)
        started_at = (
            existing.started_at
            if existing is not None and existing.result is result
            else float(result.metadata.get("pending_started_at") or result.start_time or cur)
        )
        raw_deadline = result.metadata.get("input_deadline")
        deadline = float(raw_deadline) if isinstance(raw_deadline, (int, float)) and raw_deadline > 0 else (started_at + self.pending_input_timeout)
        remaining = deadline - cur
        if remaining <= 0.0:
            if existing is not None and existing.result is result:
                self._entries.pop(key, None)
            result.metadata["awaiting_input"] = False
            return False

        if existing is not None and existing.timer_task and not existing.timer_task.done():
            existing.timer_task.cancel()

        soft_val = self.pending_input_soft_timeout
        do_soft = bool(use_soft_timeout and on_soft_timeout is not None and soft_val > 0.0)
        delay = min(soft_val, remaining) if do_soft else remaining
        self._epoch += 1
        epoch = self._epoch
        entry = PendingUtterance(
            umo=result.umo,
            user_id=uid,
            result=result,
            items=list(target_items),
            started_at=started_at,
            deadline=deadline,
            awaiting_input=True,
            epoch=epoch,
            coalesce_count=int(result.metadata.get("coalesce_count") or 0),
        )
        result.metadata["awaiting_input"] = True
        result.metadata["input_deadline"] = deadline
        result.metadata["pending_started_at"] = started_at
        result.metadata["was_extended"] = True
        self._entries[key] = entry
        entry.timer_task = spawn_fn(
            self._wait_timer(key, epoch, delay, do_soft, on_soft_timeout, merge_fn)
        )
        return True

    async def _wait_timer(
        self,
        key: tuple[str, str],
        epoch: int,
        delay: float,
        soft: bool,
        on_soft_timeout: SoftTimeoutCallback | None,
        merge_fn: Callable[[list[DebounceItem]], str],
    ) -> None:
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            return
        entry = self._entries.get(key)
        if entry is None or entry.epoch != epoch or not self.is_current(entry.result):
            return
        self._entries.pop(key, None)
        entry.awaiting_input = False
        entry.timer_task = None
        entry.result.metadata["awaiting_input"] = False
        if not soft or on_soft_timeout is None:
            entry.result.metadata["superseded"] = True
            return
        retry_meta = {
            **entry.result.metadata,
            "awaiting_input": False,
            "superseded": False,
            "force_complete": True,
            "soft_timeout_fired": True,
            "end_time": float(self._clock()),
        }
        retry_turn = DebounceResult(
            umo=entry.umo,
            user_id=entry.user_id,
            consolidated_text=merge_fn(entry.items),
            items=list(entry.items),
            metadata=retry_meta,
        )
        try:
            await on_soft_timeout(retry_turn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Pending input soft-timeout callback failed for %s/%s: %s", entry.umo, entry.user_id, exc)

    @staticmethod
    def _cancel_entry(entry: PendingUtterance) -> None:
        if entry.timer_task and not entry.timer_task.done():
            entry.timer_task.cancel()
        entry.timer_task = None
        entry.awaiting_input = False
        entry.result.metadata["awaiting_input"] = False
        entry.result.metadata["superseded"] = True

    def clear_user(self, umo: str, user_id: str) -> bool:
        entry = self._entries.pop((umo, (user_id or "").strip()), None)
        if entry is None:
            return False
        self._cancel_entry(entry)
        return True

    def clear_session(self, umo: str) -> None:
        for key in [k for k in self._entries if k[0] == umo]:
            if (entry := self._entries.pop(key, None)) is not None:
                self._cancel_entry(entry)

    def close(self) -> None:
        for entry in list(self._entries.values()):
            self._cancel_entry(entry)
        self._entries.clear()

    def active_count(self, umo: str = "") -> int:
        if umo:
            return sum(1 for (s_umo, _), e in self._entries.items() if s_umo == umo and e.awaiting_input)
        return sum(1 for e in self._entries.values() if e.awaiting_input)
