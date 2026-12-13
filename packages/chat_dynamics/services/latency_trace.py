"""Lightweight in-memory end-to-end latency tracing for Chat Dynamics v2 (zero DB writes)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any

from ..sdk import ReplyContext

logger = logging.getLogger("chat_dynamics.latency")

DEFAULT_TRACE_WINDOW = 200
_SUMMARY_STAGES = (
    "ingest_ms", "debounce_wait_ms", "routing_ms", "decision_ctx_ms", "decision_ms",
    "reply_ctx_ms", "budget_wait_ms", "llm_gen_ms", "after_draft_ms",
    "opening_sleep_ms", "first_send_ms", "ttfr_from_flush_ms", "ttfr_from_last_msg_ms",
)


@dataclass(slots=True)
class TurnLatencyTrace:
    """Per-turn monotonic latency breakdown (milliseconds, no chat text)."""

    umo: str = ""
    ingest_ms: float = 0.0
    debounce_wait_ms: float = 0.0
    routing_ms: float = 0.0
    decision_ctx_ms: float = 0.0
    decision_ms: float = 0.0
    prefetch_hit: bool = False
    reply_ctx_ms: float = 0.0
    reply_ctx_plugins: dict[str, float] = field(default_factory=dict)
    reply_ctx_timeouts: list[str] = field(default_factory=list)
    budget_wait_ms: float = 0.0
    llm_gen_ms: float = 0.0
    tool_profile: str = ""
    tool_count: int = 0
    context_tier: str = ""
    prompt_chars: int = 0
    after_draft_ms: float = 0.0
    opening_sleep_ms: float = 0.0
    first_send_ms: float = 0.0
    ttfr_from_flush_ms: float = 0.0
    ttfr_from_last_msg_ms: float = 0.0
    flush_mono: float = field(default_factory=time.monotonic)
    last_msg_mono: float = 0.0
    recorded_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "umo": self.umo,
            **{k: round(float(getattr(self, k)), 1) for k in _SUMMARY_STAGES},
            "prefetch_hit": bool(self.prefetch_hit),
            "reply_ctx_plugins": {k: round(float(v), 1) for k, v in self.reply_ctx_plugins.items()},
            "reply_ctx_timeouts": list(self.reply_ctx_timeouts),
            "tool_profile": self.tool_profile,
            "tool_count": int(self.tool_count),
            "context_tier": self.context_tier,
            "prompt_chars": int(self.prompt_chars),
            "recorded_at": self.recorded_at,
        }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 1)
    rank = max(0.0, min(len(sorted_vals) - 1.0, (pct / 100.0) * (len(sorted_vals) - 1)))
    lo, hi = int(math.floor(rank)), int(math.ceil(rank))
    if lo == hi:
        return round(sorted_vals[lo], 1)
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (rank - lo), 1)


def init_turn_trace(
    umo: str, *, ingest_ms: float = 0.0, turn_metadata: dict[str, Any] | None = None, items: list[Any] | None = None
) -> TurnLatencyTrace:
    """Create a `TurnLatencyTrace` anchored to the flush monotonic clock."""
    flush_mono = time.monotonic()
    meta = turn_metadata if isinstance(turn_metadata, dict) else {}
    end_t = float(meta.get("end_time") or 0.0)
    last_item_t = float(getattr(items[-1], "timestamp", 0.0)) if items else 0.0
    if end_t > 0.0 and last_item_t > 0.0 and end_t >= last_item_t:
        debounce_wait_ms = max(0.0, (end_t - last_item_t) * 1000.0)
    else:
        debounce_wait_ms = max(0.0, float(meta.get("duration") or 0.0) * 1000.0)
    return TurnLatencyTrace(
        umo=umo, ingest_ms=max(0.0, float(ingest_ms)), debounce_wait_ms=debounce_wait_ms,
        flush_mono=flush_mono, last_msg_mono=max(0.0, flush_mono - (debounce_wait_ms / 1000.0)),
    )


def finalize_trace_delivery(trace: TurnLatencyTrace, *, first_send_mono: float, ctx_extra: dict[str, Any] | None = None) -> None:
    """Populate TTFR and reply profile metrics on a delivered turn trace."""
    extra = ctx_extra if isinstance(ctx_extra, dict) else {}
    if not trace.tool_profile:
        trace.tool_profile = str(extra.get("_tool_profile") or extra.get("tool_profile") or "")
    if not trace.tool_count and extra.get("_tool_count") is not None:
        trace.tool_count = int(extra.get("_tool_count") or 0)
    if not trace.context_tier:
        trace.context_tier = str(extra.get("context_tier") or "")
    if not trace.prompt_chars and extra.get("_prompt_chars") is not None:
        trace.prompt_chars = int(extra.get("_prompt_chars") or 0)
    if first_send_mono > 0.0:
        trace.ttfr_from_flush_ms = max(0.0, (first_send_mono - trace.flush_mono) * 1000.0)
        trace.ttfr_from_last_msg_ms = max(0.0, (first_send_mono - trace.last_msg_mono) * 1000.0)


class LatencyTracker:
    """In-memory ring buffer tracking the last N delivered turns with P50/P95/avg aggregation."""

    def __init__(self, *, maxlen: int = DEFAULT_TRACE_WINDOW) -> None:
        self._maxlen = max(1, int(maxlen))
        self._traces: deque[TurnLatencyTrace] = deque(maxlen=self._maxlen)
        self._total_recorded = 0

    def record(self, trace: TurnLatencyTrace, *, emit_log: bool = True) -> None:
        trace.recorded_at = time.time()
        self._traces.append(trace)
        self._total_recorded += 1
        if emit_log:
            to_str = ",".join(trace.reply_ctx_timeouts) if trace.reply_ctx_timeouts else "-"
            logger.info(
                "turn_latency umo=%s profile=%s tier=%s tools=%d prefetch=%d "
                "ttfr_flush=%.0fms ttfr_msg=%.0fms ingest=%.0f debounce=%.0f route=%.0f "
                "dec_ctx=%.0f dec=%.0f reply_ctx=%.0f wait=%.0f gen=%.0f draft=%.0f open=%.0f send=%.0f to=%s",
                trace.umo, trace.tool_profile or "-", trace.context_tier or "-", trace.tool_count,
                int(trace.prefetch_hit), trace.ttfr_from_flush_ms, trace.ttfr_from_last_msg_ms,
                trace.ingest_ms, trace.debounce_wait_ms, trace.routing_ms, trace.decision_ctx_ms,
                trace.decision_ms, trace.reply_ctx_ms, trace.budget_wait_ms, trace.llm_gen_ms,
                trace.after_draft_ms, trace.opening_sleep_ms, trace.first_send_ms, to_str,
            )

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return [t.to_dict() for t in list(self._traces)[-max(1, int(limit)) :]]

    def summary(self) -> dict[str, Any]:
        items = list(self._traces)
        count = len(items)
        stages = {
            name: {
                "p50": _percentile(vals := sorted(float(getattr(t, name, 0.0)) for t in items), 50.0),
                "p95": _percentile(vals, 95.0),
                "avg": round(sum(vals) / count, 1) if count else 0.0,
            }
            for name in _SUMMARY_STAGES
        }
        hits = sum(1 for t in items if t.prefetch_hit)
        return {
            "count": count,
            "total_recorded": self._total_recorded,
            "window": self._maxlen,
            "prefetch_hit_rate": round(hits / count, 3) if count else 0.0,
            "tool_profiles": dict(Counter(t.tool_profile for t in items if t.tool_profile)),
            "context_tiers": dict(Counter(t.context_tier for t in items if t.context_tier)),
            "timeout_plugins": dict(Counter(pid for t in items for pid in t.reply_ctx_timeouts)),
            "stages": stages,
            "last": items[-1].to_dict() if items else None,
        }


async def run_reply_context_middleware(
    bus: Any,
    ctx: ReplyContext,
    *,
    timeout: float,
    concurrent: bool = True,
    hook_timings: dict[str, float] | None = None,
    timed_out_plugins: list[str] | None = None,
) -> ReplyContext:
    """Invoke `bus.run_middleware('before_reply_context', ...)` defensively across SDK versions."""
    fn = bus.run_middleware
    params = inspect.signature(fn).parameters
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if has_varkw or "timeout" in params:
        kwargs["timeout"] = max(0.2, float(timeout))
    if has_varkw or "concurrent" in params:
        kwargs["concurrent"] = bool(concurrent)
    if hook_timings is not None and (has_varkw or "hook_timings" in params):
        kwargs["hook_timings"] = hook_timings
    if timed_out_plugins is not None and (has_varkw or "timed_out_plugins" in params):
        kwargs["timed_out_plugins"] = timed_out_plugins
    return await fn("before_reply_context", ctx, **kwargs)


async def drain_background_tasks(tasks: set[asyncio.Task[Any]], *, timeout: float = 1.0) -> None:
    """Gracefully wait up to `timeout` seconds for tracked background tasks, cancelling stragglers."""
    current = asyncio.current_task()
    bg = [t for t in list(tasks) if t is not current and not t.done()]
    if bg:
        _, still = await asyncio.wait(bg, timeout=max(0.05, float(timeout)))
        for t in still:
            t.cancel()
        if still:
            await asyncio.gather(*still, return_exceptions=True)
    tasks.clear()
