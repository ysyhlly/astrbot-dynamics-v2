"""Main Agent concurrency budget scheduler with reply reserve and circuit breaker."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

from ..defaults import (
    DEFAULT_AGENT_CONCURRENCY,
    DEFAULT_AGENT_MAX_QUEUE,
    DEFAULT_AGENT_REPLY_RESERVE,
    DEFAULT_CIRCUIT_BASE_COOLDOWN,
    DEFAULT_CIRCUIT_MAX_COOLDOWN,
    DEFAULT_CIRCUIT_THRESHOLD,
)

logger = logging.getLogger("chat_dynamics.budget")
T = TypeVar("T")

_PRIORITY_PURPOSES = frozenset({"reply", "routing", "decision"})
_LOCAL_ERROR_NAMES = frozenset({"ValueError", "KeyError", "TypeError", "AttributeError", "LookupError"})
_IN_FG_BUDGET: ContextVar[bool] = ContextVar("_dynamics_budget_fg", default=False)


@dataclass(slots=True)
class _BgTaskSlot:
    preempted: bool = False
    provider_id: str = ""
    is_local: bool = False
    resource_group: str = ""


_CURRENT_BG_SLOT: ContextVar[_BgTaskSlot | None] = ContextVar("_dynamics_budget_bg_slot", default=None)


def _norm_local_group(group: str) -> str:
    return str(group or "").strip().lower().removeprefix("local:")


def _matches_local_origin(fg_group: str, slot: _BgTaskSlot) -> bool:
    fg_key = _norm_local_group(fg_group)
    if not fg_key:
        return False
    slot_local = slot.is_local or slot.resource_group.strip().lower().startswith("local:")
    if not slot_local:
        return False
    slot_key = _norm_local_group(slot.resource_group)
    return bool(slot_key) and slot_key == fg_key


class BudgetBusyError(RuntimeError):
    """Raised when the concurrency admission queue is full or acquire times out."""


class BackgroundPreemptedError(BudgetBusyError):
    """Raised when an in-flight background task is preempted by a foreground request."""


class AgentBudgetScheduler:
    """Out-of-lock concurrency admission controller protecting 2G RAM hosts & interactive replies."""

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_AGENT_CONCURRENCY,
        reply_reserve: int = DEFAULT_AGENT_REPLY_RESERVE,
        max_queue: int = DEFAULT_AGENT_MAX_QUEUE,
        circuit_threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        circuit_base_cooldown: float = DEFAULT_CIRCUIT_BASE_COOLDOWN,
        circuit_max_cooldown: float = DEFAULT_CIRCUIT_MAX_COOLDOWN,
        bg_idle_grace_seconds: float = 0.0,
        preempt_local_same_origin: bool = True,
    ) -> None:
        self.capacity = max(1, int(capacity))
        self._configured_reply_reserve = max(0, int(reply_reserve))
        self.reply_reserve = min(self._configured_reply_reserve, max(0, self.capacity - 1))
        self.max_queue = max(1, int(max_queue))
        self.circuit_threshold = max(1, int(circuit_threshold))
        self.circuit_base_cooldown = max(1.0, float(circuit_base_cooldown))
        self.circuit_max_cooldown = max(self.circuit_base_cooldown, float(circuit_max_cooldown))
        self.bg_idle_grace_seconds = max(0.0, float(bg_idle_grace_seconds))
        self.preempt_local_same_origin = bool(preempt_local_same_origin)

        self._active_total = 0
        self._active_bg = 0
        self._last_foreground_mono = 0.0
        self._locality_resolver: Callable[[str], tuple[bool, str]] | None = None
        self._active_bg_tasks: dict[asyncio.Task[Any], _BgTaskSlot] = {}
        self._waiters: list[tuple[int, float, asyncio.Future[bool]]] = []
        # provider_id -> (consecutive_failures, open_until_mono, last_error)
        self._circuits: dict[str, tuple[int, float, str]] = {}
        self._probes: set[str] = set()
        self._stats = {"completed": 0, "rejected": 0, "circuit_skips": 0, "errors": 0, "preempted": 0}

    def configure(
        self,
        *,
        capacity: int | None = None,
        bg_idle_grace_seconds: float | None = None,
        preempt_local_same_origin: bool | None = None,
    ) -> None:
        if capacity is not None:
            self.capacity = max(1, int(capacity))
            self.reply_reserve = min(self._configured_reply_reserve, max(0, self.capacity - 1))
        if bg_idle_grace_seconds is not None:
            self.bg_idle_grace_seconds = max(0.0, float(bg_idle_grace_seconds))
        if preempt_local_same_origin is not None:
            self.preempt_local_same_origin = bool(preempt_local_same_origin)
        self._wake_waiters()

    def bind_locality_resolver(self, fn: Callable[[str], tuple[bool, str]] | None) -> None:
        """Bind a fail-open resolver ``(provider_id) -> (is_local, resource_group)``."""
        self._locality_resolver = fn

    def _resolve_locality(self, provider_id: str) -> tuple[bool, str]:
        if self._locality_resolver is None:
            return False, ""
        try:
            is_local, group = self._locality_resolver(str(provider_id or "").strip())
            return bool(is_local), str(group or "").strip()
        except Exception:
            return False, ""

    def register_bg_provider(self, provider_id: str) -> None:
        """Record the active background task's provider locality for same-origin preemption."""
        cur = asyncio.current_task()
        slot = self._active_bg_tasks.get(cur) if cur is not None else None
        if slot is None:
            slot = _CURRENT_BG_SLOT.get()
        if slot is None:
            return
        pid = str(provider_id or "").strip()
        if not pid and slot.resource_group:
            return
        is_local, group = self._resolve_locality(pid)
        if pid:
            slot.provider_id = pid
        if group or is_local:
            slot.is_local = is_local
            slot.resource_group = group

    def mark_foreground_activity(self) -> None:
        self._last_foreground_mono = time.monotonic()

    @staticmethod
    def is_in_foreground() -> bool:
        return bool(_IN_FG_BUDGET.get())

    def foreground_idle_remaining(self) -> float:
        if (self._active_total - self._active_bg) > 0 or any(p == 0 and not f.done() for p, _, f in self._waiters):
            return max(self.bg_idle_grace_seconds, 0.5)
        if self.bg_idle_grace_seconds <= 0.0 or self._last_foreground_mono <= 0.0:
            return 0.0
        return max(0.0, self.bg_idle_grace_seconds - (time.monotonic() - self._last_foreground_mono))

    def _preempt_local_same_origin(self, fg_group: str) -> int:
        count = 0
        for task, slot in list(self._active_bg_tasks.items()):
            if not task.done() and not slot.preempted and _matches_local_origin(fg_group, slot):
                slot.preempted = True
                task.cancel()
                self._stats["preempted"] += 1
                count += 1
        return count

    def _preempt_one_background(self, preferred_local_group: str = "") -> bool:
        if preferred_local_group and self._preempt_local_same_origin(preferred_local_group) > 0:
            return True
        for task, slot in list(self._active_bg_tasks.items()):
            if not task.done() and not slot.preempted:
                slot.preempted = True
                task.cancel()
                self._stats["preempted"] += 1
                return True
        return False

    @property
    def background_capacity(self) -> int:
        return max(1, self.capacity - self.reply_reserve)

    def _can_admit(self, purpose: str) -> bool:
        if self._active_total >= self.capacity:
            return False
        if purpose not in _PRIORITY_PURPOSES and self._active_bg >= self.background_capacity:
            return False
        return True

    def _wake_waiters(self) -> None:
        if not self._waiters:
            return
        # Priority ascending (0 = reply/routing, 1 = background), then FIFO timestamp.
        self._waiters.sort(key=lambda item: (item[0], item[1]))
        remaining: list[tuple[int, float, asyncio.Future[bool]]] = []
        for prio, ts, fut in self._waiters:
            if fut.done():
                continue
            purpose = "reply" if prio == 0 else "background"
            if self._can_admit(purpose):
                self._active_total += 1
                if prio != 0:
                    self._active_bg += 1
                fut.set_result(True)
            else:
                remaining.append((prio, ts, fut))
        self._waiters = remaining

    def is_circuit_open(self, provider_id: str) -> bool:
        entry = self._circuits.get(provider_id)
        return bool(entry and entry[1] > time.monotonic())

    def _record_success(self, provider_id: str) -> None:
        if provider_id:
            self._circuits.pop(provider_id, None)
            self._probes.discard(provider_id)

    def _record_failure(self, provider_id: str, exc: BaseException) -> None:
        if not provider_id or isinstance(exc, (asyncio.CancelledError, BudgetBusyError)):
            return
        if type(exc).__name__ in _LOCAL_ERROR_NAMES:
            return
        prev_count, _, _ = self._circuits.get(provider_id, (0, 0.0, ""))
        count = prev_count + 1
        open_until = 0.0
        if count >= self.circuit_threshold:
            exponent = min(count - self.circuit_threshold, 5)
            cooldown = min(self.circuit_max_cooldown, self.circuit_base_cooldown * (2**exponent))
            open_until = time.monotonic() + cooldown
        self._circuits[provider_id] = (count, open_until, f"{type(exc).__name__}: {exc}"[:160])

    async def run(
        self,
        purpose: str,
        fn: Callable[[], Awaitable[T]],
        *,
        provider_id: str = "default",
        acquire_timeout: float = 15.0,
    ) -> T:
        """Acquire concurrency budget outside session locks and run `fn` with circuit protection."""
        now = time.monotonic()
        owns_probe = False
        if provider_id:
            fails, open_until, _ = self._circuits.get(provider_id, (0, 0.0, ""))
            if open_until > now:
                self._stats["circuit_skips"] += 1
                raise BudgetBusyError(f"Circuit open for provider '{provider_id}'.")
            if fails >= self.circuit_threshold:
                if provider_id in self._probes:
                    self._stats["circuit_skips"] += 1
                    raise BudgetBusyError(f"Half-open probe already running for '{provider_id}'.")
                self._probes.add(provider_id)
                owns_probe = True

        prio = 0 if purpose in _PRIORITY_PURPOSES else 1
        fg_local_group = ""
        if prio == 0:
            self.mark_foreground_activity()
            if self.preempt_local_same_origin and self._active_bg > 0:
                fg_is_local, fg_group = self._resolve_locality(provider_id)
                if fg_is_local and fg_group:
                    fg_local_group = fg_group
        acquired = False
        try:
            if self._can_admit(purpose):
                if fg_local_group:
                    self._preempt_local_same_origin(fg_local_group)
                self._active_total += 1
                if prio != 0:
                    self._active_bg += 1
                acquired = True
            else:
                if prio == 0 and self._active_bg > 0:
                    self._preempt_one_background(preferred_local_group=fg_local_group)
                if len(self._waiters) >= self.max_queue:
                    self._stats["rejected"] += 1
                    raise BudgetBusyError("Agent concurrency queue is full.")
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[bool] = loop.create_future()
                entry = (prio, time.monotonic(), fut)
                self._waiters.append(entry)
                try:
                    await asyncio.wait_for(fut, timeout=max(0.1, float(acquire_timeout)))
                    acquired = True
                except asyncio.TimeoutError as exc:
                    if fut.done() and not fut.cancelled():
                        acquired = True
                    elif entry in self._waiters:
                        self._waiters.remove(entry)
                    self._stats["rejected"] += 1
                    raise BudgetBusyError("Timed out waiting for agent concurrency budget.") from exc
                except asyncio.CancelledError:
                    if fut.done() and not fut.cancelled():
                        acquired = True
                    elif entry in self._waiters:
                        self._waiters.remove(entry)
                    raise

            if prio != 0:
                init_local, init_group = self._resolve_locality(provider_id) if provider_id else (False, "")
                slot = _BgTaskSlot(
                    preempted=False,
                    provider_id=str(provider_id or "").strip(),
                    is_local=init_local,
                    resource_group=init_group,
                )

                async def _run_bg() -> T:
                    tok = _CURRENT_BG_SLOT.set(slot)
                    try:
                        return await fn()
                    finally:
                        _CURRENT_BG_SLOT.reset(tok)

                bg_task = asyncio.create_task(_run_bg())
                self._active_bg_tasks[bg_task] = slot
                try:
                    result = await bg_task
                except asyncio.CancelledError as exc:
                    if not bg_task.done():
                        bg_task.cancel()
                    if slot.preempted:
                        raise BackgroundPreemptedError("Background task preempted by foreground reply.") from exc
                    raise
                finally:
                    self._active_bg_tasks.pop(bg_task, None)
            else:
                fg_tok = _IN_FG_BUDGET.set(True)
                try:
                    result = await fn()
                finally:
                    _IN_FG_BUDGET.reset(fg_tok)
            self._stats["completed"] += 1
            self._record_success(provider_id)
            return result
        except Exception as exc:
            if not isinstance(exc, BudgetBusyError):
                self._stats["errors"] += 1
                self._record_failure(provider_id, exc)
            raise
        finally:
            if owns_probe:
                self._probes.discard(provider_id)
            if acquired:
                self._active_total = max(0, self._active_total - 1)
                if prio != 0:
                    self._active_bg = max(0, self._active_bg - 1)
                else:
                    self.mark_foreground_activity()
                self._wake_waiters()

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        open_circuits = {
            pid: {"failures": cnt, "remaining_seconds": round(max(0.0, until - now), 1), "last_error": err}
            for pid, (cnt, until, err) in self._circuits.items()
            if until > now
        }
        return {
            "capacity": self.capacity,
            "reply_reserve": self.reply_reserve,
            "bg_idle_grace_seconds": self.bg_idle_grace_seconds,
            "preempt_local_same_origin": self.preempt_local_same_origin,
            "active": self._active_total,
            "active_background": self._active_bg,
            "queued": len(self._waiters),
            "open_circuits": open_circuits,
            **self._stats,
        }
