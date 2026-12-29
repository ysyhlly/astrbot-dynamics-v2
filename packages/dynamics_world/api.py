"""JSON REST API registration for Dynamics World & Horizons v2."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .api_horizons import HorizonsAPIHandlers
from .api_spaces import WorldSpacesAPIHandlers, as_float, as_int, merge_inputs
from .api_subsystems import WorldSubsystemsAPIHandlers
from .autonomy_api import WorldAutonomyAPI
from .defaults import API_PREFIX, HORIZON_SLOT_ID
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
    WorldSubsystemsService,
)
from .services.event_helpers import collect_schedule_context, sync_scene_with_clock

_merge_inputs = merge_inputs
_as_int = as_int
_as_float = as_float


class WorldAPI:
    """Registers `/api/dynamics/world/*` JSON endpoints and the official `world` SPA tab."""

    def __init__(
        self,
        handle: ExtensionHandle,
        *,
        clock: PersonaClockService,
        worldbook: WorldBookService,
        geo_weather: GeographyWeatherService,
        scenes: SceneService,
        snapshot: SnapshotService | None = None,
        horizons: HorizonsService,
        config_service: WorldConfigService | None = None,
        subsystems: WorldSubsystemsService | None = None,
        works_schedule: WorksScheduleService | None = None,
        commands: WorldCommandService | None = None,
    ) -> None:
        self.handle = handle
        self.clock = clock
        self.worldbook = worldbook
        self.geo_weather = geo_weather
        self.scenes = scenes
        self.horizons = horizons
        self.config_service = config_service or WorldConfigService(clock.store)
        self.works_schedule = works_schedule or WorksScheduleService(clock.store, clock)
        self.subsystems = subsystems or WorldSubsystemsService(clock.store, scenes.bus)
        self.snapshot = snapshot or SnapshotService(
            handle,
            store=clock.store,
            clock=clock,
            geo_weather=geo_weather,
            scenes=scenes,
            subsystems=self.subsystems,
            worldbook=worldbook,
        )
        self.commands = commands or WorldCommandService(
            clock=clock,
            worldbook=worldbook,
            geo_weather=geo_weather,
            scenes=scenes,
            snapshot=self.snapshot,
            horizons=horizons,
            works_schedule=self.works_schedule,
            subsystems=self.subsystems,
            config_service=self.config_service,
        )
        self.horizons_api = HorizonsAPIHandlers(handle, horizons, resolve_persona_id=self._resolve_persona_id)
        self.subsystems_api = WorldSubsystemsAPIHandlers(
            handle, self.subsystems, self.commands, resolve_persona_id=self._resolve_persona_id,
        )
        self.spaces_api = WorldSpacesAPIHandlers(
            handle,
            clock=clock,
            worldbook=worldbook,
            geo_weather=geo_weather,
            scenes=scenes,
            snapshot=self.snapshot,
            config_service=self.config_service,
            subsystems=self.subsystems,
            resolve_persona_id=self._resolve_persona_id,
            build_snapshot=self.build_snapshot,
        )
        self.autonomy_api = WorldAutonomyAPI(handle, clock, horizons, subsystems=self.subsystems,
                                            config_service=self.config_service)
        self.static_mounts: dict[str, str] = {}

    def register(self) -> dict[str, str]:
        self.static_mounts = {}
        self.handle.register_official_tab(
            "world", "群间世界", icon="globe", order=30, api_prefix=API_PREFIX, static_mounts={},
        )
        routes = [
            ("GET", f"{API_PREFIX}/overview", self.overview, "群间世界与见闻总览"),
            ("GET", f"{API_PREFIX}/clock", self.get_clock, "获取角色时钟状态、生活事件与外联意图"),
            ("POST", f"{API_PREFIX}/clock", self.update_clock, "更新角色时钟状态或触发时钟步进"),
            ("GET", f"{API_PREFIX}/events", self.list_events, "分页与筛选生活事件及日记"),
            ("POST", f"{API_PREFIX}/events", self.mutate_event, "记录或删除因果生活事件"),
            ("GET", f"{API_PREFIX}/outreach", self.list_outreach, "获取外联意图队列"),
            ("POST", f"{API_PREFIX}/outreach", self.mutate_outreach, "创建、审批、发送、取消或删除外联意图"),
            ("GET", f"{API_PREFIX}/projects", self.list_projects, "获取创作项目列表"),
            ("GET", f"{API_PREFIX}/projects/detail", self.get_project_detail, "获取创作项目完整章节详情"),
            ("POST", f"{API_PREFIX}/projects", self.mutate_project, "新建、续写、修订、暂停、定稿或删除创作项目"),
            ("GET", f"{API_PREFIX}/works", self.get_works, "获取生活写作作品、手稿与聊天约定"),
            ("GET", f"{API_PREFIX}/schedule", self.get_schedule, "获取今日日程、历史作息、生理状态与关键帧"),
            ("POST", f"{API_PREFIX}/schedule", self.mutate_schedule, "新增、编辑、重生成或删除角色日程项"),
        ]
        for method, path, fn, summary in routes:
            self.handle.register_api(method, path, fn, summary=summary)
        self.spaces_api.register()
        self.horizons_api.register()
        self.subsystems_api.register()
        self.autonomy_api.register()
        return self.static_mounts

    async def build_snapshot(self, persona_id: str) -> dict[str, Any]:
        personas = self.clock.store.list_personas()
        effective_pid = persona_id
        if effective_pid == "default" and personas and "default" not in personas:
            effective_pid = personas[0]
        clock_state = self.clock.get_state(effective_pid).to_dict()
        scene_state = self.scenes.get_scene(effective_pid)
        map_state = self.geo_weather.get_map(effective_pid)
        weather_state = await self.geo_weather.get_weather(effective_pid)
        card = self.worldbook.store.get_card_by_persona(effective_pid)
        works_info = self.works_schedule.get_works(effective_pid)
        sched_info = self.works_schedule.get_schedule(effective_pid)
        res_info = self.subsystems.get_residents_bundle(effective_pid)
        eco_info = self.subsystems.get_ecology(effective_pid)
        eco_enabled = bool(eco_info.get("enabled", False))
        ks_info = self.subsystems.get_keepsakes(effective_pid)
        _, _, act_counts = self.subsystems.repo.list_activity(effective_pid, limit=1, offset=0)
        cmd_info = self.commands.catalog()
        return {
            "persona_id": effective_pid,
            "personas": personas or [effective_pid],
            "character": card.to_dict() if card else {"name": effective_pid},
            "clock": clock_state,
            "subjective_state": sched_info["subjective_state"],
            "body": sched_info["body"],
            "growth": sched_info["growth"],
            "plan_date": sched_info["plan_date"],
            "works_count": works_info["works_count"],
            "schedule_count": sched_info["schedule_count"],
            "residents_count": res_info["stats"]["total"],
            "enabled_residents_count": res_info["stats"]["enabled"],
            "invitations_count": res_info["stats"]["invitations_total"],
            "visitor_policy": res_info["visitor_policy"]["mode"],
            "ecology_enabled": eco_enabled,
            "ecology_summary": {
                "enabled": eco_enabled,
                "flowerbed_stage": eco_info["flowerbed"].get("stage", "growing"),
                "veg_stage": eco_info["veg_patch"].get("stage", "seedling"),
                "bloom_count": eco_info["flowerbed"].get("bloom_count", 0),
                "harvest_count": eco_info["veg_patch"].get("harvest_count", 0),
                "pantry_items": sum(int(v or 0) for v in (eco_info.get("pantry") or {}).values()),
            },
            "keepsakes_count": ks_info["total_count"],
            "activity_count": act_counts.get("all", 0),
            "commands_count": cmd_info["commands_count"],
            "tools_count": cmd_info["tools_count"],
            "snapshot_available": self.snapshot.is_visual_available(),
            "scene": scene_state,
            "map": map_state,
            "weather": weather_state,
            "environment": weather_state,
            "projects": self.clock.store.list_projects(effective_pid),
            "events": self.clock.list_events(effective_pid, limit=15),
            "outreach": self.clock.store.list_outreach(effective_pid),
            "static_mounts": {},
            "horizons": {
                "sources_count": len(self.horizons.store.list_horizon_sources(effective_pid)),
                "books_count": len(self.horizons.store.list_books(effective_pid)),
                "notes_count": len(self.horizons.store.list_notes(effective_pid, limit=200)),
                "active_providers": self.handle.slots.get_active(HORIZON_SLOT_ID),
            },
        }

    def _resolve_persona_id(self, q: dict[str, Any], b: dict[str, Any]) -> str:
        raw_pid = str(b.get("persona_id") or q.get("persona_id") or "").strip()
        personas = self.clock.store.list_personas()
        if not raw_pid or (raw_pid == "default" and personas and "default" not in personas):
            return personas[0] if personas else "default"
        return raw_pid

    def _schedule_context(self, pid: str) -> dict[str, Any]:
        return collect_schedule_context(self.geo_weather, self.subsystems, pid)

    async def overview(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": await self.build_snapshot(self._resolve_persona_id(q, b))}

    async def get_clock(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        return {
            "ok": True,
            "data": {
                "clock": self.clock.get_state(pid).to_dict(),
                "events": self.clock.list_events(pid, limit=25),
                "outreach": self.clock.store.list_outreach(pid),
            },
        }

    def _sync_scene_with_clock(self, pid: str, clock_state: Any, *, now: float) -> None:
        sync_scene_with_clock(self.scenes, self.geo_weather, pid, clock_state, now=now)

    async def update_clock(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        if b.get("action") == "tick":
            ts = time.time()
            weather, _ = self.geo_weather.get_weather_cached(pid, now=ts)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            sctx = self._schedule_context(pid)
            state, is_idle = self.clock.advance_tick(
                pid,
                now=ts,
                idle_seconds=_as_float(b.get("idle_seconds"), 0.0),
                weather_label=w_lbl,
                nearby_pois=sctx["nearby_pois"],
                city_name=sctx["city_name"],
                ecology_enabled=sctx["ecology_enabled"],
                active_residents=sctx["active_residents"],
            )
            self._sync_scene_with_clock(pid, state, now=ts)
            self.scenes.bus.publish(pid, "clock.tick", state.to_dict())
            return {"ok": True, "data": {"clock": state.to_dict(), "is_idle": is_idle}}
        state = self.clock.transition(
            pid,
            state=b.get("state"),
            activity_code=b.get("activity_code"),
            mood=b.get("mood"),
            location=b.get("location"),
            outfit=b.get("outfit"),
            summary=b.get("summary"),
            quiet_hours=b.get("quiet_hours"),
            timezone=b.get("timezone"),
            busy_seconds=b.get("busy_seconds"),
        )
        self.scenes.bus.publish(pid, "clock.updated", state.to_dict())
        return {"ok": True, "data": {"clock": state.to_dict()}}

    async def list_events(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        kind = str(q.get("kind") or "").strip()
        query_text = str(q.get("q") or "").strip()
        limit = _as_int(q.get("limit"), 40)
        offset = _as_int(q.get("offset"), 0)
        items = self.clock.store.list_life_events(pid, kind=kind, query=query_text, limit=limit, offset=offset)
        total = self.clock.store.count_life_events(pid, kind=kind, query=query_text)
        return {"ok": True, "data": {"items": items, "total": total, "limit": limit, "offset": offset}}

    async def mutate_event(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        if b.get("action") == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_life_event(str(b.get("event_id") or ""))}}
        ev = self.clock.record_event(
            pid,
            kind=str(b.get("kind") or "observation"),
            title=str(b.get("title") or "生活事件"),
            detail=str(b.get("detail") or ""),
            cause_event_id=str(b.get("cause_event_id") or ""),
        )
        self.scenes.bus.publish(pid, "life.event", ev.to_dict())
        return {"ok": True, "data": ev.to_dict()}

    async def list_outreach(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": {"items": self.clock.store.list_outreach(self._resolve_persona_id(q, b), status=str(q.get("status") or ""))}}

    async def mutate_outreach(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        action = str(b.get("action") or "create")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_outreach(str(b.get("intent_id") or ""))}}
        if action in {"approve", "claim", "send", "cancel", "expire"}:
            status_map = {"approve": "claimed", "claim": "claimed", "send": "sent", "cancel": "cancelled", "expire": "expired"}
            updated = self.clock.update_outreach_status(pid, str(b.get("intent_id") or ""), status_map[action])
            if updated is None:
                raise KeyError("Outreach intent not found")
            return {"ok": True, "data": updated}
        intent = self.clock.propose_outreach(
            pid,
            target_umo=str(b.get("target_umo") or ""),
            topic=str(b.get("topic") or "主动联络"),
            draft_text=str(b.get("draft_text") or ""),
            source_event_id=str(b.get("source_event_id") or ""),
        )
        return {"ok": True, "data": intent.to_dict()}

    async def list_projects(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": {"items": self.clock.store.list_projects(self._resolve_persona_id(q, b))}}

    async def get_project_detail(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        proj = self.clock.store.get_project(str(q.get("project_id") or b.get("project_id") or ""))
        if proj is None:
            raise KeyError("Project not found")
        return {"ok": True, "data": proj.to_dict()}

    async def mutate_project(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        action = str(b.get("action") or "start")
        if action != "start":
            current = self.clock.store.get_project(str(b.get("project_id") or ""))
            if current is None or current.persona_id != pid:
                raise ValueError("Unknown project for persona")
            if b.get("expected_revision") is not None and current.revision != b["expected_revision"]:
                raise ValueError("Project has changed")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_project(str(b.get("project_id") or ""))}}
        if action == "start":
            proj = self.clock.start_project(
                pid,
                title=str(b.get("title") or ""),
                outline=str(b.get("outline") or ""),
                target_parts=_as_int(b.get("target_parts"), 3),
            )
        else:
            proj = self.clock.advance_project(
                str(b.get("project_id") or ""),
                action=action,
                title=str(b.get("title") or ""),
                text=str(b.get("text") or ""),
                section=_as_int(b.get("section"), 1),
            )
        return {"ok": True, "data": proj.to_dict()}

    async def get_works(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.works_schedule.get_works(self._resolve_persona_id(q, b))}

    async def get_schedule(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.works_schedule.get_schedule(self._resolve_persona_id(q, b), date=str(q.get("date") or b.get("date") or ""))}

    async def mutate_schedule(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        action = str(b.get("action") or "upsert")
        if action == "regenerate":
            ts = time.time()
            weather, _ = self.geo_weather.get_weather_cached(pid, now=ts)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            sctx = self._schedule_context(pid)
            st = self.clock.regenerate_today_plan(
                pid,
                now=ts,
                weather_label=w_lbl,
                nearby_pois=sctx["nearby_pois"],
                city_name=sctx["city_name"],
                ecology_enabled=sctx["ecology_enabled"],
                active_residents=sctx["active_residents"],
            )
            llm_enriched = False
            if bool(b.get("use_llm", True)):
                from .services.schedule_rollover import enrich_daily_plan_with_llm

                card = self.worldbook.store.get_card_by_persona(pid)
                recent = [e["title"] for e in self.clock.list_events(pid, limit=30) if e["kind"] != "horizons.read"][:5]
                llm_enriched = await enrich_daily_plan_with_llm(
                    self.handle,
                    self.clock,
                    pid,
                    now=ts,
                    card_name=card.name if card else pid,
                    card_desc=card.description if card else "",
                    active_projects=self.clock._active_project_titles(pid),
                    weather_label=w_lbl,
                    recent_titles=recent,
                    provider_id=self.clock.narrative_provider_id,
                    nearby_pois=sctx["nearby_pois"],
                    city_name=sctx["city_name"],
                    ecology_enabled=sctx["ecology_enabled"],
                    active_residents=sctx["active_residents"],
                )
                if llm_enriched:
                    st, _ = self.clock.advance_tick(
                        pid,
                        now=ts,
                        weather_label=w_lbl,
                        nearby_pois=sctx["nearby_pois"],
                        city_name=sctx["city_name"],
                        ecology_enabled=sctx["ecology_enabled"],
                        active_residents=sctx["active_residents"],
                    )
            self._sync_scene_with_clock(pid, st, now=ts)
            data = self.works_schedule.get_schedule(pid)
            data["llm_enriched"] = llm_enriched
            self.scenes.bus.publish(pid, "schedule.updated", {"plan_date": data["plan_date"], "count": data["schedule_count"]})
            return {"ok": True, "data": data}
        item = b.get("item") if isinstance(b.get("item"), dict) else b
        sctx = self._schedule_context(pid)
        data = self.works_schedule.mutate_schedule(
            pid,
            action=action,
            item=item,
            nearby_pois=sctx["nearby_pois"],
            city_name=sctx["city_name"],
            ecology_enabled=sctx["ecology_enabled"],
            active_residents=sctx["active_residents"],
        )
        self.scenes.bus.publish(pid, "schedule.updated", {"plan_date": data["plan_date"], "count": data["schedule_count"]})
        return {"ok": True, "data": data}
