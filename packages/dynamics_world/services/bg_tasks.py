"""Background task scheduling for Dynamics World (SDK non-LLM I/O runner + LLM background queue)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from copy import copy
from typing import Any

from ..defaults import PLUGIN_ID
from .persona_clock import is_in_quiet_hours
from .snapshot_service import SnapshotService

logger = logging.getLogger("dynamics_world.bg_tasks")

# A single render plus its character check routinely outlasts a 30-second text job.
# Bound the wait independently of unrelated weather and conversation tasks.
_HIGHLIGHT_TIMEOUT = 390.0


def _current_time(now: float | None, started: float) -> float:
    """An injected heartbeat timestamp must still advance while an async job waits."""
    return time.time() if now is None else float(now) + max(0.0, time.monotonic() - started)


def _can_share(clock: Any, pid: str, ts: float) -> bool:
    state = clock.get_state(pid)
    return state.state in {"awake", "idle"} and not is_in_quiet_hours(ts, state.quiet_hours, state.timezone)


class _HighlightCancelled(Exception):
    """The clock or sharing permission changed during rendering."""


class ClockedSnapshotService(SnapshotService):
    """Apply the World clock only to spontaneous sharing, including text-only fallbacks."""

    def __init__(self, *args: Any, enabled: Callable[[], bool], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._enabled = enabled

    async def maybe_share_highlight(
        self, persona_id: str, *, highlight_kind: str, highlight_text: str, target_umo: str = "",
        group_id: str = "", now: float | None = None,
    ) -> dict[str, Any] | None:
        started = time.monotonic()

        def allowed() -> bool:
            return (not self.handle.disposed and self._enabled() and self.snapshot_proactive_enabled
                    and _can_share(self.clock, persona_id, _current_time(now, started)))

        if not allowed():
            return None

        async def capture(*args: Any, **options: Any) -> dict[str, Any]:
            result = await self.capture(*args, **options)
            # The next operation is synchronous postcard storage followed by
            # dispatch or a fallback intent. Don't start either after bedtime.
            if not allowed():
                raise _HighlightCancelled
            return result

        # Each call wraps its own capture only. Concurrent manual snapshots and
        # other personas keep the original camera and share the same cooldown map.
        attempt = copy(self)
        attempt.capture = capture

        async def permitted() -> bool:
            return allowed()

        attempt.before_highlight = permitted
        try:
            return await SnapshotService.maybe_share_highlight(
                attempt, persona_id, highlight_kind=highlight_kind, highlight_text=highlight_text,
                target_umo=target_umo, group_id=group_id, now=now,
            )
        except _HighlightCancelled:
            return None


class WorldBackgroundTasks:
    """Routes pure HTTP refreshes onto SDK `submit_io` (with bounded asyncio fallback) and LLM jobs onto `LLMGateway`."""

    def __init__(self, runtime: Any, *, max_local_io: int = 4) -> None:
        self.rt = runtime
        self._local_io_sem = asyncio.Semaphore(max(1, int(max_local_io)))
        self._local_io_tasks: set[asyncio.Task[Any]] = set()

    def _has_running_loop(self) -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def _submit_io(
        self,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
        *,
        name: str,
        timeout: float,
        on_drop: Callable[[], None],
    ) -> bool:
        """Prefer SDK `handle.submit_io(...)`, falling back cleanly to a local bounded asyncio task."""
        submit_fn = getattr(self.rt.handle, "submit_io", None)
        if callable(submit_fn):
            try:
                return bool(submit_fn(coro_factory, name=name, timeout=timeout, on_drop=on_drop))
            except TypeError:
                return bool(submit_fn(coro_factory, name=name))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            on_drop()
            return False
        if len(self._local_io_tasks) >= 16:
            on_drop()
            return False

        async def _bounded() -> None:
            try:
                async with self._local_io_sem:
                    await asyncio.wait_for(coro_factory(), timeout=timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Local fallback I/O task %s failed: %s", name, exc)
            finally:
                on_drop()

        task = loop.create_task(_bounded(), name=name)
        self._local_io_tasks.add(task)
        task.add_done_callback(self._local_io_tasks.discard)
        return True

    def cancel_local_tasks(self) -> None:
        for task in list(self._local_io_tasks):
            if not task.done():
                task.cancel()
        self._local_io_tasks.clear()

    def schedule_highlight_share(
        self,
        persona_id: str,
        *,
        highlight_kind: str,
        highlight_text: str,
        target_umo: str = "",
        group_id: str = "",
        now: float | None = None,
    ) -> bool:
        rt = self.rt
        started_at = time.monotonic()
        clock = getattr(rt, "clock", None)
        if (
            rt.handle.disposed
            or not rt._is_enabled()
            or not rt.snapshot.snapshot_proactive_enabled
            or persona_id in rt._queued_highlights
            or not self._has_running_loop()
            or (clock is not None and not _can_share(clock, persona_id, _current_time(now, started_at)))
        ):
            return False
        umo, gid = target_umo, group_id
        if not umo and persona_id in rt._last_active_session:
            umo, gid = rt._last_active_session[persona_id]
        if not umo:
            return False
        rt._queued_highlights.add(persona_id)
        started = False

        async def _job() -> None:
            nonlocal started
            # The shared gateway can re-queue preempted work. Never repeat a paid request.
            if started:
                return
            started = True
            try:
                current = _current_time(now, started_at)
                if (rt.handle.disposed or not rt._is_enabled() or not rt.snapshot.snapshot_proactive_enabled
                        or (clock is not None and not _can_share(clock, persona_id, current))):
                    return
                await rt.snapshot.maybe_share_highlight(
                    persona_id,
                    highlight_kind=highlight_kind,
                    highlight_text=highlight_text,
                    target_umo=umo,
                    group_id=gid,
                    now=current,
                )
            finally:
                rt._queued_highlights.discard(persona_id)

        if not rt.handle.llm.submit_background(
            _job,
            name=f"world_highlight:{persona_id}",
            timeout=_HIGHLIGHT_TIMEOUT,
            plugin_id=PLUGIN_ID,
            on_drop=lambda _p=persona_id: rt._queued_highlights.discard(_p),
        ):
            rt._queued_highlights.discard(persona_id)
            return False
        return True

    def schedule_weather_refresh(self, persona_id: str, now: float | None = None) -> bool:
        rt = self.rt
        started_at = time.monotonic()
        if rt.handle.disposed or persona_id in rt._queued_weather or not self._has_running_loop():
            return False
        rt._queued_weather.add(persona_id)

        async def _job() -> None:
            try:
                if rt.handle.disposed:
                    return
                prev_wx, stale = rt.geo_weather.get_weather_cached(persona_id, now=now)
                if not rt._is_enabled() or (not stale and prev_wx.get("fallback_reason")):
                    return
                prev_eff = str((prev_wx.get("current") or {}).get("effect") or "")
                new_wx = await rt.geo_weather.get_weather(persona_id, force_refresh=True, now=now)
                if rt.handle.disposed or not rt._is_enabled() or new_wx.get("fallback_reason"):
                    return
                cur = new_wx.get("current") if isinstance(new_wx, dict) else {}
                new_eff = str((cur or {}).get("effect") or "")
                new_lbl = str((cur or {}).get("label") or "")
                if prev_eff and new_eff and prev_eff != new_eff and new_eff in {"rain", "snow"} and new_lbl:
                    self.schedule_highlight_share(
                        persona_id,
                        highlight_kind="weather_shift",
                        highlight_text=f"外面天气转成{new_lbl}了",
                        now=_current_time(now, started_at),
                    )
            finally:
                rt._queued_weather.discard(persona_id)

        if not self._submit_io(
            _job,
            name=f"world_weather:{persona_id}",
            timeout=15.0,
            on_drop=lambda _p=persona_id: rt._queued_weather.discard(_p),
        ):
            rt._queued_weather.discard(persona_id)
            return False
        return True

    def schedule_poi_refresh(
        self, persona_id: str, *, include_traffic: bool = False, now: float | None = None
    ) -> bool:
        rt = self.rt
        started_at = time.monotonic()
        if rt.handle.disposed or persona_id in rt._queued_pois or not self._has_running_loop():
            return False
        refresh_fn = getattr(rt.geo_weather, "refresh_nearby_pois", None)
        if not callable(refresh_fn):
            return False
        rt._queued_pois.add(persona_id)

        async def _job() -> None:
            try:
                if rt.handle.disposed:
                    return
                prev_pois = {str(p.get("name") or "") for p in rt.geo_weather.list_nearby_pois(persona_id, limit=20)}
                await refresh_fn(persona_id, force=False, include_traffic=include_traffic, now=now)
                if rt.handle.disposed:
                    return
                if not prev_pois:
                    fresh_pois = rt.geo_weather.list_nearby_pois(persona_id, limit=3)
                    if fresh_pois and fresh_pois[0].get("name"):
                        self.schedule_highlight_share(
                            persona_id,
                            highlight_kind="new_poi",
                            highlight_text=f"发现附近有家「{fresh_pois[0]['name']}」",
                            now=_current_time(now, started_at),
                        )
            finally:
                rt._queued_pois.discard(persona_id)

        if not self._submit_io(
            _job,
            name=f"world_poi:{persona_id}",
            timeout=20.0,
            on_drop=lambda _p=persona_id: rt._queued_pois.discard(_p),
        ):
            rt._queued_pois.discard(persona_id)
            return False
        return True

    def schedule_idle_read(self, persona_id: str, group_id: str, umo: str, now: float) -> bool:
        rt = self.rt
        if (
            rt.handle.disposed
            or not rt.horizons.autonomous_reading_enabled
            or persona_id in rt._queued_reads
            or persona_id in rt.horizons._inflight
            or not self._has_running_loop()
        ):
            return False
        if not rt.horizons.is_session_allowed(umo) or rt.commands.is_opted_out(umo or group_id):
            return False
        if not umo and rt.commands._opt_outs:
            eff_umo = rt._last_active_session.get(persona_id, ("", ""))[0]
            if eff_umo and (not rt.horizons.is_session_allowed(eff_umo) or rt.commands.is_opted_out(eff_umo)):
                return False
        rt._queued_reads.add(persona_id)
        bg_timeout = max(30.0, min(180.0, float(rt.config.get("narrative_timeout_seconds") or 90) + 30.0))

        async def _job() -> None:
            try:
                if rt.handle.disposed or not rt.horizons.autonomous_reading_enabled:
                    return
                await rt.horizons.run_idle_reading_cycle(persona_id, group_id=group_id, target_umo=umo, now=now)
            finally:
                rt._queued_reads.discard(persona_id)

        if not rt.handle.llm.submit_background(
            _job,
            name=f"world_idle_read:{persona_id}", deferrable_umo=umo,
            timeout=bg_timeout,
            plugin_id=PLUGIN_ID,
            on_drop=lambda _p=persona_id: rt._queued_reads.discard(_p),
        ):
            rt._queued_reads.discard(persona_id)
            return False
        return True

    def schedule_llm_schedule_enrich(self, persona_id: str, now: float, weather_label: str) -> bool:
        rt = self.rt
        if rt.handle.disposed or persona_id in rt._queued_schedule_llm:
            return False
        if not self._has_running_loop():
            rt._pending_schedule_llm[persona_id] = (now, weather_label)
            return False
        if not rt._has_chat_llm():
            return False
        rt._pending_schedule_llm.pop(persona_id, None)
        rt._queued_schedule_llm.add(persona_id)

        async def _job() -> None:
            try:
                if rt.handle.disposed:
                    return
                from .schedule_rollover import enrich_daily_plan_with_llm

                card = rt.worldbook.store.get_card_by_persona(persona_id)
                recent = [e["title"] for e in rt.clock.list_events(persona_id, limit=60)
                          if e["kind"] not in {"clock.transition", "schedule.rollover", "horizons.read"}][:5]
                sched_ctx = rt._collect_schedule_context(persona_id)
                ok = await enrich_daily_plan_with_llm(
                    rt.handle,
                    rt.clock,
                    persona_id,
                    now=now,
                    card_name=card.name if card else persona_id,
                    card_desc=card.description if card else "",
                    active_projects=rt.clock._active_project_titles(persona_id),
                    weather_label=weather_label,
                    recent_titles=recent,
                    provider_id=rt.clock.narrative_provider_id,
                    nearby_pois=sched_ctx["nearby_pois"],
                    city_name=sched_ctx["city_name"],
                    ecology_enabled=sched_ctx["ecology_enabled"],
                    active_residents=sched_ctx["active_residents"],
                )
                if ok and not rt.handle.disposed:
                    st, _ = rt.clock.advance_tick(
                        persona_id,
                        now=now,
                        weather_label=weather_label,
                        nearby_pois=sched_ctx["nearby_pois"],
                        city_name=sched_ctx["city_name"],
                        ecology_enabled=sched_ctx["ecology_enabled"],
                        active_residents=sched_ctx["active_residents"],
                    )
                    rt._sync_scene_with_clock(persona_id, st, now=now)
                    rt.bus.publish(persona_id, "schedule.updated", {"plan_date": st.plan_date, "count": len(st.daily_plan)})
            finally:
                rt._queued_schedule_llm.discard(persona_id)

        if not rt.handle.llm.submit_background(
            _job,
            name=f"world_schedule:{persona_id}",
            timeout=30.0,
            plugin_id=PLUGIN_ID,
            on_drop=lambda _p=persona_id: rt._queued_schedule_llm.discard(_p),
        ):
            rt._queued_schedule_llm.discard(persona_id)
            return False
        return True
