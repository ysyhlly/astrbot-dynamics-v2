"""Fail-open Event Bus and Pipeline Middleware for Dynamics SDK v2."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, TypeVar

logger = logging.getLogger("chat_dynamics.sdk.bus")
EVENT_NAMES = ("on_turn_ingested", "after_reply_sent", "on_idle_tick", "on_persona_changed")
MIDDLEWARE_NAMES = ("before_decision_context", "before_reply_context", "finalize_reply_context", "after_reply_draft")
T = TypeVar("T")


class _CapturedBlocks:
    """Per-hook view over ``system_blocks`` isolating concurrent appends for deterministic merge."""

    __slots__ = ("_initial", "_captured")

    def __init__(self, initial: tuple[str, ...], captured: list[str]) -> None:
        self._initial = initial
        self._captured = captured

    def append(self, item: str) -> None:
        self._captured.append(item)

    def extend(self, items: Iterable[str]) -> None:
        self._captured.extend(items)

    def __iadd__(self, items: Iterable[str]) -> _CapturedBlocks:
        self._captured.extend(items)
        return self

    def __iter__(self) -> Iterator[str]:
        yield from self._initial
        yield from self._captured

    def __len__(self) -> int:
        return len(self._initial) + len(self._captured)

    def __bool__(self) -> bool:
        return bool(self._initial or self._captured)

    def __contains__(self, item: object) -> bool:
        return item in self._initial or item in self._captured

    def __getitem__(self, index: Any) -> Any:
        return (list(self._initial) + self._captured)[index]

    def copy(self) -> list[str]:
        return list(self._initial) + list(self._captured)


class _ContextBlockProxy:
    """Lightweight proxy around context objects capturing ``system_blocks`` writes per hook."""

    __slots__ = ("_target", "_initial", "_captured", "_blocks")

    def __init__(self, target: Any) -> None:
        initial = tuple(getattr(target, "system_blocks", ()))
        captured: list[str] = []
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_initial", initial)
        object.__setattr__(self, "_captured", captured)
        object.__setattr__(self, "_blocks", _CapturedBlocks(initial, captured))

    @property
    def system_blocks(self) -> _CapturedBlocks:
        return self._blocks

    @system_blocks.setter
    def system_blocks(self, new_blocks: Iterable[str]) -> None:
        items = list(new_blocks)
        init_len = len(self._initial)
        if items[:init_len] == list(self._initial):
            self._captured[:] = items[init_len:]
        else:
            self._captured[:] = items

    def add_block(self, tag: str, content: str) -> None:
        if text := str(content or "").strip():
            self._captured.append(f"[{tag}]\n{text}")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)

    def __setattr__(self, name: str, val: Any) -> None:
        if name == "system_blocks":
            type(self).system_blocks.fset(self, val)  # type: ignore[union-attr]
        else:
            setattr(self._target, name, val)


@dataclass(slots=True)
class _Hook:
    plugin_id: str
    handler: Callable[..., Any]
    priority: int
    seq: int


async def _call(handler: Callable[..., Any], arg: Any, timeout: float) -> Any:
    res = handler(arg)
    return await asyncio.wait_for(res, timeout=timeout) if inspect.isawaitable(res) else res


class EventBus:
    """Ordered, fail-open lifecycle event bus and reply pipeline middleware."""

    def __init__(self, default_timeout: float = 12.0) -> None:
        self._timeout = default_timeout
        self._seq = 0
        self._events: dict[str, list[_Hook]] = {k: [] for k in EVENT_NAMES}
        self._mw: dict[str, list[_Hook]] = {k: [] for k in MIDDLEWARE_NAMES}

    def _add(self, buckets: dict[str, list[_Hook]], name: str, plugin_id: str, handler: Callable[..., Any], priority: int) -> Callable[[], None]:
        if name not in buckets:
            raise ValueError(f"Unknown hook '{name}'. Expected one of {tuple(buckets)}.")
        self._seq += 1
        hook = _Hook(plugin_id, handler, priority, self._seq)
        bucket = buckets[name]
        bucket.append(hook)
        bucket.sort(key=lambda h: (h.priority, h.seq))
        return lambda: bucket.remove(hook) if hook in bucket else None

    def subscribe(self, event_name: str, plugin_id: str, handler: Callable[..., Any], *, priority: int = 100) -> Callable[[], None]:
        return self._add(self._events, event_name, plugin_id, handler, priority)

    def use(self, stage: str, plugin_id: str, handler: Callable[..., Any], *, priority: int = 100) -> Callable[[], None]:
        return self._add(self._mw, stage, plugin_id, handler, priority)

    async def emit(
        self,
        event_name: str,
        payload: Any,
        *,
        timeout: float | None = None,
        concurrent: bool = False,
    ) -> list[tuple[str, str]]:
        if event_name not in self._events:
            raise ValueError(f"Unknown event '{event_name}'.")
        limit = self._timeout if timeout is None else timeout
        hooks = list(self._events[event_name])
        if concurrent and len(hooks) > 1:
            async def _run_one(hook: _Hook) -> tuple[str, str] | None:
                try:
                    await _call(hook.handler, payload, limit)
                    return None
                except Exception as exc:
                    msg = f"{type(exc).__name__}: {exc}"
                    logger.warning("Event '%s' from '%s' failed: %s", event_name, hook.plugin_id, msg)
                    return (hook.plugin_id, msg)

            results = await asyncio.gather(*(_run_one(h) for h in hooks))
            return [r for r in results if r is not None]

        errors: list[tuple[str, str]] = []
        for hook in hooks:
            try:
                await _call(hook.handler, payload, limit)
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                logger.warning("Event '%s' from '%s' failed: %s", event_name, hook.plugin_id, msg)
                errors.append((hook.plugin_id, msg))
        return errors

    async def run_middleware(
        self,
        stage: str,
        value: T,
        *,
        timeout: float | None = None,
        concurrent: bool = False,
        hook_timings: dict[str, float] | None = None,
        timed_out_plugins: list[str] | None = None,
    ) -> T:
        if stage not in self._mw:
            raise ValueError(f"Unknown middleware stage '{stage}'.")
        limit = self._timeout if timeout is None else timeout
        hooks = list(self._mw[stage])

        def _record_timing(plugin_id: str, elapsed_ms: float) -> None:
            if hook_timings is not None:
                hook_timings[plugin_id] = round(hook_timings.get(plugin_id, 0.0) + elapsed_ms, 2)

        def _record_timeout(plugin_id: str, exc: Exception) -> None:
            if timed_out_plugins is not None and isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                if plugin_id not in timed_out_plugins:
                    timed_out_plugins.append(plugin_id)

        if concurrent and len(hooks) > 1:
            use_proxy = hasattr(value, "system_blocks") and isinstance(getattr(value, "system_blocks", None), list)

            async def _run_one(hook: _Hook) -> tuple[Any, _ContextBlockProxy | None]:
                proxy = _ContextBlockProxy(value) if use_proxy else None
                arg = proxy if proxy is not None else value
                t0 = time.perf_counter()
                try:
                    updated = await _call(hook.handler, arg, limit)
                except Exception as exc:
                    _record_timeout(hook.plugin_id, exc)
                    logger.warning("Middleware '%s' from '%s' failed: %s", stage, hook.plugin_id, exc)
                    updated = None
                finally:
                    _record_timing(hook.plugin_id, (time.perf_counter() - t0) * 1000.0)
                return updated, proxy

            results = await asyncio.gather(*(_run_one(h) for h in hooks))
            current: Any = value
            for updated, proxy in results:
                if proxy is not None and proxy._captured:
                    value.system_blocks.extend(proxy._captured)  # type: ignore[attr-defined]
                if updated is not None and updated is not value and updated is not proxy:
                    current = updated
            return current

        current = value
        for hook in hooks:
            t0 = time.perf_counter()
            try:
                if (updated := await _call(hook.handler, current, limit)) is not None:
                    current = updated
            except Exception as exc:
                _record_timeout(hook.plugin_id, exc)
                logger.warning("Middleware '%s' from '%s' failed: %s", stage, hook.plugin_id, exc)
            finally:
                _record_timing(hook.plugin_id, (time.perf_counter() - t0) * 1000.0)
        return current

    def remove_plugin(self, plugin_id: str) -> None:
        for bucket in (*self._events.values(), *self._mw.values()):
            bucket[:] = [h for h in bucket if h.plugin_id != plugin_id]
