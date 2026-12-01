"""Self-contained Dynamics World & Horizons v2 runtime wired strictly into `chat_dynamics.sdk`."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import (
    ExtensionHandle,
    IdleTickEvent,
    PersonaChangedEvent,
    ReplyContext,
    TurnEvent,
    register_extension,
)

from .api import STATIC_ASSETS_DIR, WorldAPI
from .defaults import (
    API_PREFIX,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_MAX_INJECT_CHARS,
    DEFAULT_QUIET_HOURS,
    DEFAULT_TIMEZONE,
    PLUGIN_ID,
    PLUGIN_VERSION,
)
from .services import (
    GeographyWeatherService,
    HorizonsService,
    PersonaClockService,
    PostcardRenderer,
    SceneService,
    WorksScheduleService,
    WorldBookService,
    WorldCommandService,
    WorldConfigService,
    WorldEventBus,
    WorldSubsystemsService,
)
from .services.subsystems import VISITOR_POLICY_MODES
from .store import WorldSQLiteStore


def derive_group_id(umo: str, metadata: dict[str, Any] | None = None) -> str:
    if isinstance(metadata, dict) and str(metadata.get("group_id") or "").strip():
        return str(metadata["group_id"]).strip()
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) == 3 and parts[1].lower() in {"groupmessage", "group_message", "guildmessage"}:
        return parts[2].strip()
    return ""


class DynamicsWorldRuntime:
    """Unified v2 runtime wiring PersonaClock, WorldBook, Geo/Weather, Scenes, Subsystems, Horizons, and Commands."""

    def __init__(self, *, db_path: str | Path, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.store = WorldSQLiteStore(db_path)
        self.handle: ExtensionHandle = register_extension(
            PLUGIN_ID, PLUGIN_VERSION, title="群间世界", official=True, api_prefix=API_PREFIX,
            description="统一角色时钟与叙事、角色卡与世界书、虚拟/现实双地图与天气、3D 小屋、居民花园、明信片及多源见闻自主精读",
        )
        self.bus = WorldEventBus()
        self.config_service = WorldConfigService(self.store, initial_config=self.config, on_apply=self._apply_live_config)
        self.config = self.config_service.effective()
        tz = str(self.config.get("timezone") or DEFAULT_TIMEZONE)
        self.clock = PersonaClockService(
            self.store, default_tz=tz, default_quiet_hours=str(self.config.get("quiet_hours") or DEFAULT_QUIET_HOURS),
        )
        self.worldbook = WorldBookService(
            self.store,
            max_entries=int(self.config.get("worldbook_max_entries") or DEFAULT_MAX_ENTRIES),
            max_chars=int(self.config.get("worldbook_max_chars") or DEFAULT_MAX_INJECT_CHARS),
        )
        self.geo_weather = GeographyWeatherService(self.store, azgaar_dir=STATIC_ASSETS_DIR / "azgaar", default_tz=tz)
        self.scenes = SceneService(self.store, self.bus, default_cabin_style=str(self.config.get("default_cabin_style") or "cottage"))
        self.postcard = PostcardRenderer(cabin3d_dir=STATIC_ASSETS_DIR / "cabin3d")
        self.horizons = HorizonsService(
            self.store, self.clock, self.handle,
            daily_read_limit=int(self.config.get("horizons_daily_read_limit") or 4),
            review_mode=str(self.config.get("horizons_review_mode") or "llm"),
            interest_half_life_days=float(self.config.get("interest_half_life_days") or 6.0),
        )
        self.works_schedule = WorksScheduleService(self.store, self.clock)
        self.subsystems = WorldSubsystemsService(
            self.store, self.bus, default_visitor_policy=str(self.config.get("default_visitor_policy") or "auto"),
        )
        self.commands = WorldCommandService(
            clock=self.clock, worldbook=self.worldbook, geo_weather=self.geo_weather, scenes=self.scenes,
            postcard=self.postcard, horizons=self.horizons, works_schedule=self.works_schedule,
            subsystems=self.subsystems, config_service=self.config_service,
        )
        self._apply_live_config(self.config)
        self.api = WorldAPI(
            self.handle, clock=self.clock, worldbook=self.worldbook, geo_weather=self.geo_weather,
            scenes=self.scenes, postcard=self.postcard, horizons=self.horizons, config_service=self.config_service,
            subsystems=self.subsystems, works_schedule=self.works_schedule, commands=self.commands,
        )
        self.static_mounts = self.api.register()
        self._queued_reads: set[str] = set()
        self._queued_weather: set[str] = set()
        self._queued_schedule_llm: set[str] = set()
        self._pending_schedule_llm: dict[str, tuple[float, str]] = {}
        self._last_prune: dict[str, float] = {}
        self._last_idle_tick_at: float = 0.0
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._bind_hooks()

    def _apply_live_config(self, cfg: dict[str, Any]) -> None:
        self.config = dict(cfg)
        self.clock.apply_config(cfg)
        self.worldbook.apply_config(cfg)
        self.geo_weather.apply_config(cfg)
        self.horizons.apply_config(cfg)
        style = str(cfg.get("default_cabin_style") or "cottage").strip()
        if style:
            self.scenes.default_cabin_style = style
        vp = str(cfg.get("default_visitor_policy") or "auto").strip()
        if vp in VISITOR_POLICY_MODES:
            self.subsystems.default_visitor_policy = vp

    def _bind_hooks(self) -> None:
        self.handle.on("on_turn_ingested", self.on_turn_ingested, priority=40)
        self.handle.on("on_idle_tick", self.on_idle_tick, priority=30)
        self.handle.on("on_persona_changed", self.on_persona_changed, priority=30)
        self.handle.use("before_reply_context", self.before_reply_context, priority=30)

    def _is_enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    def _resolve_event_persona(self, raw_persona_id: str) -> str:
        raw = str(raw_persona_id or "").strip()
        if raw and raw != "default":
            return raw
        cfg_pid = str(self.config.get("persona_id") or "").strip()
        return cfg_pid or raw or "default"

    def _has_running_loop(self) -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def _has_chat_llm(self) -> bool:
        gw = getattr(self.handle.llm, "_gw", self.handle.llm)
        backends = getattr(gw, "_backends", None)
        return bool(isinstance(backends, dict) and backends.get("chat"))

    def _schedule_weather_refresh(self, persona_id: str, now: float | None = None) -> bool:
        if persona_id in self._queued_weather or not self._has_running_loop():
            return False
        self._queued_weather.add(persona_id)

        async def _job() -> None:
            try:
                await self.geo_weather.get_weather(persona_id, force_refresh=True, now=now)
            finally:
                self._queued_weather.discard(persona_id)

        if not self.handle.llm.submit_background(_job, name=f"world_weather:{persona_id}", timeout=15.0, plugin_id=PLUGIN_ID):
            self._queued_weather.discard(persona_id)
            return False
        return True

    def _schedule_idle_read(self, persona_id: str, group_id: str, umo: str, now: float) -> bool:
        if persona_id in self._queued_reads or persona_id in self.horizons._inflight or not self._has_running_loop():
            return False
        if not self.horizons.is_session_allowed(umo):
            return False
        self._queued_reads.add(persona_id)
        bg_timeout = max(30.0, min(180.0, float(self.config.get("narrative_timeout_seconds") or 90) + 30.0))

        async def _job() -> None:
            try:
                await self.horizons.run_idle_reading_cycle(persona_id, group_id=group_id, target_umo=umo, now=now)
            finally:
                self._queued_reads.discard(persona_id)

        if not self.handle.llm.submit_background(_job, name=f"world_idle_read:{persona_id}", timeout=bg_timeout, plugin_id=PLUGIN_ID):
            self._queued_reads.discard(persona_id)
            return False
        return True

    def _schedule_llm_schedule_enrich(self, persona_id: str, now: float, weather_label: str) -> bool:
        if persona_id in self._queued_schedule_llm:
            return False
        if not self._has_running_loop():
            self._pending_schedule_llm[persona_id] = (now, weather_label)
            return False
        if not self._has_chat_llm():
            return False
        self._pending_schedule_llm.pop(persona_id, None)
        self._queued_schedule_llm.add(persona_id)

        async def _job() -> None:
            try:
                from .services.schedule_rollover import enrich_daily_plan_with_llm

                card = self.worldbook.store.get_card_by_persona(persona_id)
                recent = [e["title"] for e in self.clock.list_events(persona_id, limit=5)]
                ok = await enrich_daily_plan_with_llm(
                    self.handle,
                    self.clock,
                    persona_id,
                    now=now,
                    card_name=card.name if card else persona_id,
                    card_desc=card.description if card else "",
                    active_projects=self.clock._active_project_titles(persona_id),
                    weather_label=weather_label,
                    recent_titles=recent,
                )
                if ok:
                    st, _ = self.clock.advance_tick(persona_id, now=now, weather_label=weather_label)
                    self.bus.publish(persona_id, "schedule.updated", {"plan_date": st.plan_date, "count": len(st.daily_plan)})
            finally:
                self._queued_schedule_llm.discard(persona_id)

        if not self.handle.llm.submit_background(_job, name=f"world_schedule:{persona_id}", timeout=30.0, plugin_id=PLUGIN_ID):
            self._queued_schedule_llm.discard(persona_id)
            return False
        return True

    def _target_personas(self, event_persona_id: str = "") -> list[str]:
        known = [p for p in self.store.list_personas() if p]
        ev_pid = self._resolve_event_persona(event_persona_id) if event_persona_id else ""
        if known:
            if ev_pid and ev_pid != "default" and ev_pid not in known:
                known.append(ev_pid)
            non_default = [p for p in known if p != "default"]
            return non_default or known
        return [ev_pid or "default"]

    def catch_up_all_personas(self, *, now: float | None = None) -> list[str]:
        """Advance all known personas immediately (startup catch-up / fallback heartbeat)."""
        if not self._is_enabled():
            return []
        ts = time.time() if now is None else float(now)
        targets = [p for p in self.store.list_personas() if p]
        if not targets:
            return []
        non_default = [p for p in targets if p != "default"]
        active_targets = non_default or targets
        updated: list[str] = []
        for pid in active_targets:
            weather, wx_stale = self.geo_weather.get_weather_cached(pid, now=ts)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            clock_state, _, rolled_over = self.clock.advance_tick_detailed(pid, now=ts, weather_label=w_lbl)
            self.bus.publish(pid, "clock.tick", clock_state.to_dict())
            if rolled_over:
                self._schedule_llm_schedule_enrich(pid, ts, w_lbl)
            if wx_stale:
                self._schedule_weather_refresh(pid, now=ts)
            updated.append(pid)
        return updated

    def start_heartbeat(self, interval_seconds: float = 60.0) -> bool:
        """Start lightweight fallback heartbeat loop if an event loop is running."""
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        for pid, (ts_p, w_p) in list(self._pending_schedule_llm.items()):
            self._schedule_llm_schedule_enrich(pid, ts_p, w_p)

        async def _loop() -> None:
            while True:
                await asyncio.sleep(max(5.0, float(interval_seconds)))
                if not self._is_enabled():
                    continue
                if (time.time() - self._last_idle_tick_at) >= max(4.0, float(interval_seconds) - 5.0):
                    self.catch_up_all_personas()

        self._heartbeat_task = loop.create_task(_loop(), name="dynamics_world_clock_heartbeat")
        return True

    def stop_heartbeat(self) -> None:
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is not None and not task.done():
            task.cancel()

    async def on_turn_ingested(self, event: TurnEvent) -> None:
        if not self._is_enabled():
            return
        if not event.is_bot:
            self.clock.note_interaction(self._resolve_event_persona(event.persona_id), now=event.timestamp)

    async def on_idle_tick(self, event: IdleTickEvent) -> None:
        """Fast clock tick (<10ms); advances all known personas & schedules background reading/weather/schedule."""
        if not self._is_enabled():
            return
        self._last_idle_tick_at = time.time()
        self.start_heartbeat()
        targets = self._target_personas(event.persona_id)
        for persona_id in targets:
            weather, wx_stale = self.geo_weather.get_weather_cached(persona_id, now=event.now)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            clock_state, is_idle, rolled_over = self.clock.advance_tick_detailed(
                persona_id, now=event.now, idle_seconds=event.idle_seconds, weather_label=w_lbl,
            )
            self.bus.publish(persona_id, "clock.tick", clock_state.to_dict())
            if rolled_over:
                self._schedule_llm_schedule_enrich(persona_id, event.now, w_lbl)
            if (event.now - self._last_prune.get(persona_id, 0.0)) >= 3600.0:
                self._last_prune[persona_id] = event.now
                self.store.prune_old_records(persona_id, max_candidates=self.horizons.active_candidate_limit)
                self.subsystems.repo.prune_activity(persona_id)
            if wx_stale:
                self._schedule_weather_refresh(persona_id, now=event.now)
            if is_idle and self.config.get("enable_idle_reading", True):
                self._schedule_idle_read(persona_id, derive_group_id(event.umo, event.metadata), event.umo, event.now)

    async def on_persona_changed(self, event: PersonaChangedEvent) -> None:
        if not self._is_enabled():
            return
        persona_id = self._resolve_event_persona(event.new_persona_id)
        self.clock.record_event(
            persona_id, kind="persona.changed",
            title=f"切换角色：{event.old_persona_id or '无'} -> {persona_id}", now=event.timestamp,
        )

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        """Strictly local/non-blocking context injection (safe inside 5s EventBus middleware budget)."""
        if not self._is_enabled():
            return ctx
        persona_id = self._resolve_event_persona(ctx.persona_id)
        if card := self.worldbook.store.get_card_by_persona(persona_id):
            ctx.add_block("world_card", self.worldbook.build_card_prompt(card, is_group=bool(ctx.group_id)))
        ctx.add_block("world_clock", self.clock.build_context_block(persona_id))
        if self.worldbook.enabled:
            scan_text = self.worldbook.build_scan_text(ctx.trigger_text, ctx.history)
            wb_match = self.worldbook.match(
                scan_text,
                active_scenario=str(ctx.extra.get("scenario") or ""),
                book_ids=self.worldbook.resolve_persona_book_ids(persona_id),
            )
            if wb_text := self.worldbook.format_injection(wb_match):
                ctx.add_block("worldbook", wb_text)
        weather, wx_stale = self.geo_weather.get_weather_cached(persona_id)
        if wx_stale:
            self._schedule_weather_refresh(persona_id)
        cur = weather.get("current") or {}
        if cur.get("label"):
            ctx.add_block("world_weather", f"当前天气：{cur['label']} {cur.get('temperature', '--')}°C")
        if self.horizons.is_session_allowed(ctx.umo) and not self.commands.is_opted_out(ctx.umo or ctx.group_id):
            if horizons_text := self.horizons.build_context_block(persona_id, group_id=ctx.group_id):
                ctx.add_block("world_horizons", horizons_text)
        return ctx

    def dispose(self) -> None:
        self.stop_heartbeat()
        self.handle.dispose()
        self.store.close()
