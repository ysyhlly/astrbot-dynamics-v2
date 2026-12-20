"""Self-contained Dynamics World & Horizons v2 runtime wired strictly into `chat_dynamics.sdk`."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import replace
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
from chat_dynamics.sdk.growth import related

from .api import WorldAPI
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
    SceneService,
    SnapshotService,
    WorksScheduleService,
    WorldBookService,
    WorldCommandService,
    WorldConfigService,
    WorldContextBuilder,
    WorldEventBus,
    WorldSubsystemsService,
)
from .services.bg_tasks import WorldBackgroundTasks
from .services.event_helpers import PersonaHeartbeats, collect_schedule_context, sync_scene_with_clock
from .services.project_progress import finalize_progress
from .services.reading_context import eligible as reading_eligible
from .services.reading_context import reading_cue
from .store import WorldSQLiteStore

logger = logging.getLogger("dynamics_world.runtime")

_SCENE = re.compile(r"场景|世界观|身世|背景设定|角色设定|你是谁|你.{0,6}(?:住哪|住在哪|在哪|的家|小屋|房间|在做什么|在干嘛|在忙什么|的日程|的故事)")
_MEDIA = re.compile(r"视频|纪录片|见闻|看书|读书|书单|小说|漫画|动画|最近.{0,5}(?:读|看|刷)|刷到|安利|推荐看|[bB]站")


def derive_group_id(umo: str, metadata: dict[str, Any] | None = None) -> str:
    if isinstance(metadata, dict) and str(metadata.get("group_id") or "").strip():
        return str(metadata["group_id"]).strip()
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) == 3 and parts[1].lower() in {"groupmessage", "group_message", "guildmessage"}:
        return parts[2].strip()
    return ""


class DynamicsWorldRuntime:
    """Unified v2 runtime wiring PersonaClock, WorldBook, Real Geo/Weather, Scenes, Subsystems, Snapshots, Horizons, and Commands."""

    def __init__(self, *, db_path: str | Path, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.store = WorldSQLiteStore(db_path)
        self.handle: ExtensionHandle = register_extension(
            PLUGIN_ID,
            PLUGIN_VERSION,
            title="群间世界",
            official=True,
            api_prefix=API_PREFIX,
            description="统一角色时钟与叙事、角色卡与世界书、现实地理与天气、居家/外出状态、亲友礼物、随手拍及多源见闻自主精读",
        )
        self.bus = WorldEventBus()
        self.config_service = WorldConfigService(self.store, initial_config=self.config, on_apply=self._apply_live_config)
        self.config = self.config_service.effective()
        tz = str(self.config.get("timezone") or DEFAULT_TIMEZONE)
        self.clock = PersonaClockService(
            self.store,
            default_tz=tz,
            default_quiet_hours=str(self.config.get("quiet_hours") or DEFAULT_QUIET_HOURS),
        )
        self.worldbook = WorldBookService(
            self.store,
            max_entries=int(self.config.get("worldbook_max_entries") or DEFAULT_MAX_ENTRIES),
            max_chars=int(self.config.get("worldbook_max_chars") or DEFAULT_MAX_INJECT_CHARS),
        )
        self.geo_weather = GeographyWeatherService(self.store, default_tz=tz)
        self.scenes = SceneService(self.store, self.bus)
        self.horizons = HorizonsService(
            self.store,
            self.clock,
            self.handle,
            daily_read_limit=int(self.config.get("horizons_daily_read_limit") or 4),
            review_mode=str(self.config.get("horizons_review_mode") or "llm"),
            interest_half_life_days=float(self.config.get("interest_half_life_days") or 6.0),
        )
        self.works_schedule = WorksScheduleService(self.store, self.clock)
        self.subsystems = WorldSubsystemsService(self.store, self.bus)
        self.snapshot = SnapshotService(
            self.handle,
            store=self.store,
            clock=self.clock,
            geo_weather=self.geo_weather,
            scenes=self.scenes,
            subsystems=self.subsystems,
            worldbook=self.worldbook,
        )
        self.context_builder = WorldContextBuilder(
            clock=self.clock,
            geo_weather=self.geo_weather,
            scenes=self.scenes,
            subsystems=self.subsystems,
        )
        self.commands = WorldCommandService(
            clock=self.clock,
            worldbook=self.worldbook,
            geo_weather=self.geo_weather,
            scenes=self.scenes,
            snapshot=self.snapshot,
            horizons=self.horizons,
            works_schedule=self.works_schedule,
            subsystems=self.subsystems,
            config_service=self.config_service,
        )
        self._apply_live_config(self.config)
        routes = getattr(self.handle.hub, "model_routes", None)
        if routes is not None:
            self.config_service.models = routes.bind(self.handle, lambda: self.config, self._activate_models)
        self.api = WorldAPI(
            self.handle,
            clock=self.clock,
            worldbook=self.worldbook,
            geo_weather=self.geo_weather,
            scenes=self.scenes,
            snapshot=self.snapshot,
            horizons=self.horizons,
            config_service=self.config_service,
            subsystems=self.subsystems,
            works_schedule=self.works_schedule,
            commands=self.commands,
        )
        self.static_mounts = self.api.register()
        self._queued_reads: set[str] = set()
        self._queued_weather: set[str] = set()
        self._queued_pois: set[str] = set()
        self._queued_schedule_llm: set[str] = set()
        self._queued_highlights: set[str] = set()
        self._pending_schedule_llm: dict[str, tuple[float, str]] = {}
        self._last_active_session: dict[str, tuple[str, str]] = {}
        self._last_prune: dict[str, float] = {}
        self._last_idle_tick_at: float = 0.0
        self._clock_ticks = PersonaHeartbeats()
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._bg = WorldBackgroundTasks(self)
        self._bind_hooks()

    def _activate_models(self, patch):
        self.config.update(patch)
        self.clock.narrative_provider_id = self.config.get("narrative_provider_id") or ""
        self.horizons.analysis_provider = self.config.get("analysis_provider") or ""
        self.horizons.review_provider = self.config.get("review_provider") or ""

    def _apply_live_config(self, cfg: dict[str, Any]) -> None:
        self.config = dict(cfg)
        self.clock.apply_config(cfg)
        self.worldbook.apply_config(cfg)
        self.geo_weather.apply_config(cfg)
        self.horizons.apply_config(cfg)
        self.snapshot.apply_config(cfg)
        if "ecology_enabled_default" in cfg:
            self.subsystems.default_ecology_enabled = bool(cfg.get("ecology_enabled_default", False))
        sub_apply = getattr(self.subsystems, "apply_config", None)
        if callable(sub_apply):
            sub_apply(cfg)

    def _bind_hooks(self) -> None:
        self.handle.on("on_turn_ingested", self.on_turn_ingested, priority=40)
        self.handle.on("on_idle_tick", self.on_idle_tick, priority=30)
        self.handle.on("on_persona_changed", self.on_persona_changed, priority=30)
        self.handle.use("before_decision_context", self.before_decision_context, priority=30)
        self.handle.use("before_reply_context", self.before_reply_context, priority=30)
        self.handle.use("finalize_reply_context", self._finalize_progress, priority=30)

    async def _finalize_progress(self, ctx: ReplyContext) -> ReplyContext:
        return await finalize_progress(self, ctx)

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

    def _collect_schedule_context(self, persona_id: str) -> dict[str, Any]:
        return collect_schedule_context(self.geo_weather, self.subsystems, persona_id)

    def _sync_scene_with_clock(self, persona_id: str, clock_state: Any, *, now: float) -> None:
        sync_scene_with_clock(self.scenes, self.geo_weather, persona_id, clock_state, now=now)

    def _schedule_highlight_share(
        self,
        persona_id: str,
        *,
        highlight_kind: str,
        highlight_text: str,
        target_umo: str = "",
        group_id: str = "",
        now: float | None = None,
    ) -> bool:
        return self._bg.schedule_highlight_share(
            persona_id,
            highlight_kind=highlight_kind,
            highlight_text=highlight_text,
            target_umo=target_umo,
            group_id=group_id,
            now=now,
        )

    def _schedule_weather_refresh(self, persona_id: str, now: float | None = None) -> bool:
        return self._bg.schedule_weather_refresh(persona_id, now=now)

    def _schedule_poi_refresh(
        self,
        persona_id: str,
        *,
        include_traffic: bool = False,
        now: float | None = None,
    ) -> bool:
        return self._bg.schedule_poi_refresh(persona_id, include_traffic=include_traffic, now=now)

    def _schedule_idle_read(self, persona_id: str, group_id: str, umo: str, now: float) -> bool:
        return self._bg.schedule_idle_read(persona_id, group_id, umo, now)

    def _schedule_llm_schedule_enrich(self, persona_id: str, now: float, weather_label: str) -> bool:
        return self._bg.schedule_llm_schedule_enrich(persona_id, now, weather_label)

    def _target_personas(self, event_persona_id: str = "") -> list[str]:
        known = [p for p in self.store.list_personas() if p]
        ev_pid = self._resolve_event_persona(event_persona_id) if event_persona_id else ""
        if known:
            if ev_pid and ev_pid != "default" and ev_pid not in known:
                known.append(ev_pid)
            non_default = [p for p in known if p != "default"]
            return non_default or known
        return [ev_pid or "default"]

    def _should_background_refresh_pois(self, persona_id: str, now: float) -> bool:
        needs_poi_fn = getattr(self.geo_weather, "needs_poi_refresh", None)
        if not callable(needs_poi_fn) or not needs_poi_fn(persona_id, now=now):
            return False
        geo_getter = getattr(self.geo_weather, "get_geo_cached", None)
        geo = geo_getter(persona_id) if callable(geo_getter) else self.geo_weather.get_map(persona_id)
        meta = geo.get("poi_cache_meta") if isinstance(geo.get("poi_cache_meta"), dict) else {}
        if str(meta.get("status") or "") == "uninitialized":
            has_amap = bool(str(self.config.get("amap_api_key") or "").strip())
            explicit_prov = str(self.config.get("geo_provider") or "auto").strip().lower() in {"amap", "osm"}
            if not (has_amap or explicit_prov):
                return False
        return True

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
            sched_ctx = self._collect_schedule_context(pid)
            clock_state, _, rolled_over = self.clock.advance_tick_detailed(
                pid,
                now=ts,
                weather_label=w_lbl,
                nearby_pois=sched_ctx["nearby_pois"],
                city_name=sched_ctx["city_name"],
                ecology_enabled=sched_ctx["ecology_enabled"],
                active_residents=sched_ctx["active_residents"],
            )
            self._sync_scene_with_clock(pid, clock_state, now=ts)
            self.bus.publish(pid, "clock.tick", clock_state.to_dict())
            if rolled_over:
                self._schedule_llm_schedule_enrich(pid, ts, w_lbl)
            if wx_stale:
                self._schedule_weather_refresh(pid, now=ts)
            if self._should_background_refresh_pois(pid, ts):
                scene_now = self.scenes.get_scene(pid)
                self._schedule_poi_refresh(
                    pid,
                    include_traffic=(str(scene_now.get("location_mode") or "") == "outing"),
                    now=ts,
                )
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
                if self.handle.disposed:
                    break
                if not self._is_enabled():
                    continue
                if (time.time() - self._last_idle_tick_at) >= max(4.0, float(interval_seconds) - 5.0):
                    try:
                        self.catch_up_all_personas()
                    except Exception as exc:
                        logger.warning("World heartbeat catch_up_all_personas failed: %s", exc)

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
        pid = self._resolve_event_persona(event.persona_id)
        if event.umo:
            self._last_active_session[pid] = (event.umo, derive_group_id(event.umo, event.metadata))
        if not event.is_bot:
            self.clock.note_interaction(pid, now=event.timestamp)

    async def on_idle_tick(self, event: IdleTickEvent) -> None:
        """Fast clock tick (<10ms); advances all known personas & schedules background reading/weather/POI/schedule."""
        if not self._is_enabled():
            return
        self._last_idle_tick_at = time.time()
        self.start_heartbeat()
        for persona_id, tick in self._clock_ticks.collect(self, event).items():
            event = tick
            ev_gid = derive_group_id(event.umo, event.metadata)
            if event.umo:
                self._last_active_session[persona_id] = (event.umo, ev_gid)
            weather, wx_stale = self.geo_weather.get_weather_cached(persona_id, now=event.now)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            sched_ctx = self._collect_schedule_context(persona_id)
            clock_state, is_idle, rolled_over = self.clock.advance_tick_detailed(
                persona_id,
                now=event.now,
                idle_seconds=event.idle_seconds if event.umo or event.idle_seconds else None,
                weather_label=w_lbl,
                nearby_pois=sched_ctx["nearby_pois"],
                city_name=sched_ctx["city_name"],
                ecology_enabled=sched_ctx["ecology_enabled"],
                active_residents=sched_ctx["active_residents"],
            )
            self._sync_scene_with_clock(persona_id, clock_state, now=event.now)
            self.bus.publish(persona_id, "clock.tick", clock_state.to_dict())
            if rolled_over:
                self._schedule_llm_schedule_enrich(persona_id, event.now, w_lbl)
            if (event.now - self._last_prune.get(persona_id, 0.0)) >= 3600.0:
                self._last_prune[persona_id] = event.now
                self.store.prune_old_records(persona_id, max_candidates=self.horizons.active_candidate_limit)
                self.subsystems.repo.prune_activity(persona_id)
            if wx_stale:
                self._schedule_weather_refresh(persona_id, now=event.now)
            if self._should_background_refresh_pois(persona_id, event.now):
                scene_now = self.scenes.get_scene(persona_id)
                self._schedule_poi_refresh(
                    persona_id,
                    include_traffic=(str(scene_now.get("location_mode") or "") == "outing"),
                    now=event.now,
                )
            if is_idle and self.config.get("enable_idle_reading", True):
                self._schedule_idle_read(persona_id, ev_gid, event.umo, event.now)
            if float(event.now or 0.0) - getattr(self, "_last_thread_decay", 0.0) >= 3600.0:
                self._last_thread_decay = float(event.now or 0.0)
                try:
                    from .services.life_threads import LifeThreadService
                    LifeThreadService(self.store).decay(now=event.now)
                except Exception:
                    pass

    async def on_persona_changed(self, event: PersonaChangedEvent) -> None:
        if not self._is_enabled():
            return
        persona_id = self._resolve_event_persona(event.new_persona_id)
        self.clock.record_event(
            persona_id,
            kind="persona.changed",
            title=f"切换角色：{event.old_persona_id or '无'} -> {persona_id}",
            now=event.timestamp,
        )

    async def before_decision_context(self, dec_input: Any) -> Any:
        """Pure-local zero-I/O world state injection for `chat_dynamics` decider (<=500ms budget)."""
        if not self._is_enabled() or not bool(self.config.get("decision_context_enabled", True)):
            return dec_input
        context_blocks = getattr(dec_input, "context_blocks", None)
        if not isinstance(context_blocks, dict):
            return dec_input
        persona_id = self._resolve_event_persona(str(getattr(dec_input, "persona_id", "") or ""))
        context_blocks["world_state"] = self.context_builder.build_decision_snapshot(
            persona_id,
            sender_name=str(getattr(dec_input, "sender_name", "") or ""),
            text=str(getattr(dec_input, "text", "") or ""),
        )
        return dec_input

    def _build_compact_world_now(self, persona_id: str) -> tuple[str, bool]:
        """Build a <=120-char `world_now` summary for minimal context tier without cues/worldbook/horizons."""
        clk = self.clock.get_state(persona_id)
        scene = self.scenes.get_scene(persona_id)
        weather, wx_stale = self.geo_weather.get_weather_cached(persona_id)
        state_cn = {"awake": "清醒", "busy": "忙碌", "idle": "空闲", "sleep": "熟睡中"}.get(clk.state, clk.state or "清醒")
        loc_mode = str(scene.get("location_mode") or "home").strip().lower()
        if loc_mode == "outing":
            loc = str(scene.get("active_place_name") or clk.location or "外出中").strip()
            parts = [f"现在状态：{state_cn}（外出·{loc[:18]}）"]
        else:
            cur_room = str(scene.get("current_room") or "").strip()
            rooms = scene.get("rooms") if isinstance(scene.get("rooms"), dict) else {}
            room_name = str(rooms.get(cur_room, {}).get("name") or "").strip() if cur_room and isinstance(rooms.get(cur_room), dict) else ""
            loc = room_name or (clk.location if clk.location and clk.location not in {"小屋", "home"} else "家里")
            parts = [f"现在状态：{state_cn}（居家·{loc[:18]}）"]
        if act := str(clk.summary or clk.activity_label or "").strip()[:32]:
            parts.append(f"正在：{act}")
        if w_lbl := str((weather.get("current") or {}).get("label") or "").strip()[:16]:
            parts.append(f"天气：{w_lbl}")
        suffix = "｜未问起勿提自己在干什么"
        body = "｜".join(parts)
        if len(body) + len(suffix) > 120:
            body = body[: 120 - len(suffix)]
        return body + suffix, wx_stale

    @staticmethod
    def _matching_scene(scene: str, query: str) -> str:
        # Pick complete sentences, never a truncated fragment of a scene or its instructions.
        selected = []
        remaining = 480
        for sentence in re.split(r"(?<=[。！？])|\n", scene):
            if sentence and len(sentence) <= remaining and related(query, sentence):
                selected.append(sentence)
                remaining -= len(sentence) + 1
        return "\n".join(selected)

    def _build_reply_context_sync(
        self,
        *,
        persona_id: str,
        group_id: str,
        umo: str,
        sender_name: str,
        trigger_text: str,
        history: list[dict[str, Any]],
        scenario: str,
        tier: str,
        wb_mode: str,
        recent_reading: bool = False,
    ) -> tuple[list[tuple[str, str]], bool]:
        blocks: list[tuple[str, str]] = []
        light = tier == "standard" and bool(group_id)
        scene_request = bool(scenario or _SCENE.search(trigger_text))
        if card := self.worldbook.get_card_by_persona(persona_id):
            if tier == "minimal" and wb_mode == "extra":
                # The host already supplies the role on this path. A missing group
                # addendum costs zero characters, a configured one is indivisible.
                if group_id and card.group_addendum.strip():
                    blocks.append(("world_card", card.group_addendum.strip()))
            else:
                # Never mutate the cached card or put a selected scene in the fixed prefix.
                core = replace(card, scenario="") if card.scenario else card
                blocks.append(("world_card", self.worldbook.build_card_prompt(core, is_group=bool(group_id))))
                if card.scenario and tier != "minimal":
                    scene = card.scenario
                    if light and not scene_request:
                        scene = self._matching_scene(scene, trigger_text)
                    if scene:
                        blocks.append(("world_scene", f"【场景】\n{scene}"))

        if tier == "minimal" or (light and not scene_request):
            now_text, wx_stale = self._build_compact_world_now(persona_id)
            blocks.append(("world_now", now_text))
        else:
            blocks.extend(self.context_builder.build_reply_context_blocks(
                persona_id, sender_name=sender_name, trigger_text=trigger_text, history=history,
            ))
            _, wx_stale = self.geo_weather.get_weather_cached(persona_id)

        if tier != "minimal" and self.worldbook.enabled:
            # A casual exchange must not activate lore via unrelated old messages.
            scan_text = self.worldbook.build_scan_text(trigger_text, [] if light else history)
            wb_match = self.worldbook.match(
                scan_text, active_scenario=scenario, book_ids=self.worldbook.resolve_persona_book_ids(persona_id),
            )
            if light and not scene_request:
                # Keep whole entries (including behavior and injection guards).
                selected = []
                for match in wb_match.matched:
                    entry = match.entry
                    if entry.constant and not related(scan_text, " ".join([entry.name, *entry.keys, entry.content])):
                        continue
                    candidate = replace(wb_match, matched=[*selected, match])
                    if len(self.worldbook.format_injection(candidate)) <= min(640, self.worldbook.max_chars):
                        selected.append(match)
                        if len(selected) == 2:
                            break
                wb_match = replace(wb_match, matched=selected)
            if wb_text := self.worldbook.format_injection(wb_match):
                blocks.append(("worldbook", wb_text))

        if recent_reading:
            if cue := reading_cue(self, persona_id, umo, group_id, trigger_text):
                blocks.append(("world_horizons", cue))
        elif tier == "minimal" or (light and not _MEDIA.search(trigger_text)):
            return blocks, wx_stale
        elif self.horizons.is_session_allowed(umo) and not self.commands.is_opted_out(umo or group_id):
            muted = self.commands.muted_topics(umo or group_id)
            if horizons_text := self.horizons.build_context_block(
                persona_id, group_id=group_id, muted_topics=muted, query=trigger_text, history=[] if light else history
            ):
                blocks.append(("world_horizons", horizons_text))
        return blocks, wx_stale

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        """Strictly local/non-blocking layered context injection (offloaded via `store.arun`)."""
        if not self._is_enabled():
            return ctx
        tier = str(ctx.extra.get("context_tier") or "full").strip().lower()
        persona_id = self._resolve_event_persona(ctx.persona_id)
        wb_mode = self.worldbook.inject_mode
        ctx.extra["worldbook_inject_mode"] = wb_mode
        ctx.extra["world_card_placement"] = "system" if wb_mode in {"both", "system"} else "extra"
        ctx.extra["worldbook_placement"] = "system" if wb_mode == "system" else "extra"
        scenario = str(ctx.extra.get("scenario") or "")
        if tier == "standard" and (scenario or _SCENE.search(ctx.trigger_text)):
            ctx.extra["world_scene_requested"] = True
        history_copy = list(ctx.history) if ctx.history and tier != "minimal" else []
        blocks, wx_stale = await self.store.arun(
            lambda: self._build_reply_context_sync(
                persona_id=persona_id,
                group_id="" if ctx.extra.get("is_private") else ctx.group_id,
                umo=ctx.umo,
                sender_name=ctx.sender_name,
                trigger_text=ctx.trigger_text,
                history=history_copy,
                scenario=scenario,
                tier=tier,
                wb_mode=wb_mode,
                recent_reading=reading_eligible(ctx, persona_id),
            )
        )
        for tag, content in blocks:
            ctx.add_block(tag, content)
        if wx_stale:
            self._schedule_weather_refresh(persona_id)
        return ctx

    def dispose(self) -> None:
        self.stop_heartbeat()
        self._bg.cancel_local_tasks()
        self.handle.dispose()
        self.store.close()
