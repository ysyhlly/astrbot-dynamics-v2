"""JSON REST API & static asset mount registration for Dynamics World & Horizons v2."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .api_horizons import HorizonsAPIHandlers
from .api_subsystems import WorldSubsystemsAPIHandlers
from .defaults import API_PREFIX, HORIZON_SLOT_ID
from .models import new_uid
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
    WorldSubsystemsService,
)


def resolve_static_assets_dir(pkg_dir: Path | None = None) -> Path:
    """Resolve isolated world assets: monorepo `static_assets/` or release-zip `pages/` fallback."""
    root = Path(pkg_dir) if pkg_dir is not None else Path(__file__).resolve().parent
    primary = root / "static_assets"
    return primary if primary.is_dir() else (root / "pages")


STATIC_ASSETS_DIR = resolve_static_assets_dir()


def _merge_inputs(params: dict[str, Any] | None, body: dict[str, Any] | None, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    q = dict(params or kwargs.get("query") or {})
    b = dict(body or {})
    for k, v in kwargs.items():
        if k not in {"query", "request"} and k not in q:
            q[k] = v
    return q, b


def _pid(params: dict[str, Any], body: dict[str, Any]) -> str:
    return str(body.get("persona_id") or params.get("persona_id") or "default").strip() or "default"


class WorldAPI:
    """Registers `/api/dynamics/world/*` JSON endpoints, static mounts, and the official `world` SPA tab."""

    def __init__(
        self,
        handle: ExtensionHandle,
        *,
        clock: PersonaClockService,
        worldbook: WorldBookService,
        geo_weather: GeographyWeatherService,
        scenes: SceneService,
        postcard: PostcardRenderer,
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
        self.postcard = postcard
        self.horizons = horizons
        self.config_service = config_service or WorldConfigService(clock.store)
        self.works_schedule = works_schedule or WorksScheduleService(clock.store, clock)
        self.subsystems = subsystems or WorldSubsystemsService(clock.store, scenes.bus)
        self.commands = commands or WorldCommandService(
            clock=clock, worldbook=worldbook, geo_weather=geo_weather, scenes=scenes,
            postcard=postcard, horizons=horizons, works_schedule=self.works_schedule,
            subsystems=self.subsystems, config_service=self.config_service,
        )
        self.horizons_api = HorizonsAPIHandlers(handle, horizons)
        self.subsystems_api = WorldSubsystemsAPIHandlers(
            handle, self.subsystems, self.commands, resolve_persona_id=self._resolve_persona_id,
        )
        self.static_mounts: dict[str, str] = {}

    def register(self) -> dict[str, str]:
        azgaar_url = self.handle.register_static_mount("azgaar", STATIC_ASSETS_DIR / "azgaar")
        cabin3d_url = self.handle.register_static_mount("cabin3d", STATIC_ASSETS_DIR / "cabin3d")
        self.static_mounts = {"azgaar": azgaar_url, "cabin3d": cabin3d_url}

        self.handle.register_official_tab(
            "world", "群间世界", icon="globe", order=30, api_prefix=API_PREFIX, static_mounts=self.static_mounts,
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
            ("POST", f"{API_PREFIX}/schedule", self.mutate_schedule, "新增、编辑或删除角色日程项"),
            ("GET", f"{API_PREFIX}/cards", self.list_cards, "获取角色卡列表"),
            ("GET", f"{API_PREFIX}/cards/export", self.export_card, "导出角色卡为 SillyTavern V2 JSON"),
            ("POST", f"{API_PREFIX}/cards", self.mutate_card, "创建、导入（SillyTavern V1/V2）或删除角色卡"),
            ("GET", f"{API_PREFIX}/worldbooks", self.list_worldbooks, "获取世界书列表"),
            ("POST", f"{API_PREFIX}/worldbooks", self.mutate_worldbook, "保存、删除世界书或预览条目匹配"),
            ("POST", f"{API_PREFIX}/worldbooks/entry", self.mutate_worldbook_entry, "增删改或启停世界书条目"),
            ("POST", f"{API_PREFIX}/worldbooks/batch_toggle", self.batch_toggle_worldbook, "批量启用或停用世界书条目"),
            ("GET", f"{API_PREFIX}/config", self.get_config, "获取群间世界与见闻配置及结构"),
            ("POST", f"{API_PREFIX}/config", self.update_config, "更新或重置群间世界与见闻配置"),
            ("GET", f"{API_PREFIX}/map", self.get_map, "获取虚拟/现实双地图状态"),
            ("POST", f"{API_PREFIX}/map", self.mutate_map, "配置虚拟/现实地图、Azgaar 上传/导出、地标与路线规划"),
            ("GET", f"{API_PREFIX}/weather", self.get_weather, "获取缓存或实时天气快照"),
            ("POST", f"{API_PREFIX}/weather", self.update_weather, "配置天气来源与气候参数"),
            ("GET", f"{API_PREFIX}/scene", self.get_scene, "获取房间场景、随身物品与小屋风格"),
            ("POST", f"{API_PREFIX}/scene", self.mutate_scene, "执行场景动作、切换小屋风格或增删纪念品"),
            ("POST", f"{API_PREFIX}/postcard", self.render_postcard, "渲染并保存 3D/2D/SVG 拍立得明信片"),
            ("GET", f"{API_PREFIX}/postcards", self.list_postcards, "获取历史明信片画廊"),
            ("POST", f"{API_PREFIX}/postcards", self.mutate_postcards, "删除历史明信片"),
            ("GET", f"{API_PREFIX}/stream", self.stream_snapshot, "获取世界状态增量事件流与快照"),
        ]
        for method, path, fn, summary in routes:
            self.handle.register_api(method, path, fn, summary=summary)
        self.horizons_api.register()
        self.subsystems_api.register()
        return self.static_mounts

    def _live_static_mounts(self) -> dict[str, str]:
        caps = self.handle.hub.get_capabilities_payload()
        for tab in caps.get("tabs") or []:
            if tab.get("tab_id") == "world" and isinstance(tab.get("static_mounts"), dict):
                return dict(tab["static_mounts"])
        return dict(self.static_mounts)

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
        mounts = self._live_static_mounts()
        works_info = self.works_schedule.get_works(effective_pid)
        sched_info = self.works_schedule.get_schedule(effective_pid)
        res_info = self.subsystems.get_residents_bundle(effective_pid)
        eco_info = self.subsystems.get_ecology(effective_pid)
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
            "ecology_summary": {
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
            "scene": scene_state,
            "cabin_style": scene_state.get("cabin_style", "cottage"),
            "map": map_state,
            "weather": weather_state,
            "environment": weather_state,
            "projects": self.clock.store.list_projects(effective_pid),
            "events": self.clock.list_events(effective_pid, limit=15),
            "outreach": self.clock.store.list_outreach(effective_pid),
            "static_mounts": {
                **mounts,
                "azgaar_index": f"{mounts.get('azgaar', '').rstrip('/')}/index.html" if mounts.get("azgaar") else "",
                "cabin3d_index": f"{mounts.get('cabin3d', '').rstrip('/')}/index.html" if mounts.get("cabin3d") else "",
            },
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

    async def overview(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": await self.build_snapshot(self._resolve_persona_id(q, b))}

    async def get_clock(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        return {
            "ok": True,
            "data": {
                "clock": self.clock.get_state(pid).to_dict(),
                "events": self.clock.list_events(pid, limit=25),
                "outreach": self.clock.store.list_outreach(pid),
            },
        }

    async def update_clock(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        if b.get("action") == "tick":
            state, is_idle = self.clock.advance_tick(pid, idle_seconds=float(b.get("idle_seconds") or 0.0))
            self.scenes.bus.publish(pid, "clock.tick", state.to_dict())
            return {"ok": True, "data": {"clock": state.to_dict(), "is_idle": is_idle}}
        state = self.clock.transition(
            pid, state=b.get("state"), activity_code=b.get("activity_code"), mood=b.get("mood"),
            location=b.get("location"), outfit=b.get("outfit"), summary=b.get("summary"),
            quiet_hours=b.get("quiet_hours"), timezone=b.get("timezone"), busy_seconds=b.get("busy_seconds"),
        )
        self.scenes.bus.publish(pid, "clock.updated", state.to_dict())
        return {"ok": True, "data": {"clock": state.to_dict()}}

    async def list_events(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        kind = str(q.get("kind") or "").strip()
        query_text = str(q.get("q") or "").strip()
        limit = int(q.get("limit") or 40)
        offset = int(q.get("offset") or 0)
        items = self.clock.store.list_life_events(pid, kind=kind, query=query_text, limit=limit, offset=offset)
        total = self.clock.store.count_life_events(pid, kind=kind, query=query_text)
        return {"ok": True, "data": {"items": items, "total": total, "limit": limit, "offset": offset}}

    async def mutate_event(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        if b.get("action") == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_life_event(str(b.get("event_id") or ""))}}
        ev = self.clock.record_event(
            pid, kind=str(b.get("kind") or "observation"), title=str(b.get("title") or "生活事件"),
            detail=str(b.get("detail") or ""), cause_event_id=str(b.get("cause_event_id") or ""),
        )
        self.scenes.bus.publish(pid, "life.event", ev.to_dict())
        return {"ok": True, "data": ev.to_dict()}

    async def list_outreach(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": {"items": self.clock.store.list_outreach(_pid(q, b), status=str(q.get("status") or ""))}}

    async def mutate_outreach(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "create")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_outreach(str(b.get("intent_id") or ""))}}
        if action in {"approve", "claim", "send", "cancel", "expire"}:
            status_map = {"approve": "claimed", "claim": "claimed", "send": "sent", "cancel": "cancelled", "expire": "expired"}
            updated = self.clock.update_outreach_status(pid, str(b.get("intent_id") or ""), status_map[action])
            return {"ok": updated is not None, "data": updated}
        intent = self.clock.propose_outreach(
            pid, target_umo=str(b.get("target_umo") or ""), topic=str(b.get("topic") or "主动联络"),
            draft_text=str(b.get("draft_text") or ""), source_event_id=str(b.get("source_event_id") or ""),
        )
        return {"ok": True, "data": intent.to_dict()}

    async def list_projects(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": {"items": self.clock.store.list_projects(_pid(q, b))}}

    async def get_project_detail(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        proj = self.clock.store.get_project(str(q.get("project_id") or b.get("project_id") or ""))
        if proj is None:
            raise KeyError("Project not found")
        return {"ok": True, "data": proj.to_dict()}

    async def mutate_project(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "start")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_project(str(b.get("project_id") or ""))}}
        if action == "start":
            proj = self.clock.start_project(pid, title=str(b.get("title") or ""), outline=str(b.get("outline") or ""), target_parts=int(b.get("target_parts") or 3))
        else:
            proj = self.clock.advance_project(
                str(b.get("project_id") or ""), action=action, title=str(b.get("title") or ""),
                text=str(b.get("text") or ""), section=int(b.get("section") or 1),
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
            weather, _ = self.geo_weather.get_weather_cached(pid)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            self.clock.regenerate_today_plan(pid, weather_label=w_lbl)
            llm_enriched = False
            if bool(b.get("use_llm", True)):
                from .services.schedule_rollover import enrich_daily_plan_with_llm

                card = self.worldbook.store.get_card_by_persona(pid)
                recent = [e["title"] for e in self.clock.list_events(pid, limit=5)]
                llm_enriched = await enrich_daily_plan_with_llm(
                    self.handle,
                    self.clock,
                    pid,
                    now=time.time(),
                    card_name=card.name if card else pid,
                    card_desc=card.description if card else "",
                    active_projects=self.clock._active_project_titles(pid),
                    weather_label=w_lbl,
                    recent_titles=recent,
                )
                if llm_enriched:
                    self.clock.advance_tick(pid, weather_label=w_lbl)
            data = self.works_schedule.get_schedule(pid)
            data["llm_enriched"] = llm_enriched
            self.scenes.bus.publish(pid, "schedule.updated", {"plan_date": data["plan_date"], "count": data["schedule_count"]})
            return {"ok": True, "data": data}
        item = b.get("item") if isinstance(b.get("item"), dict) else b
        data = self.works_schedule.mutate_schedule(pid, action=action, item=item)
        self.scenes.bus.publish(pid, "schedule.updated", {"plan_date": data["plan_date"], "count": data["schedule_count"]})
        return {"ok": True, "data": data}

    async def list_cards(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": {"items": [c.to_dict() for c in self.worldbook.store.list_cards()]}}

    async def export_card(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.worldbook.export_card_tavern_v2(str(q.get("card_id") or b.get("card_id") or ""))}

    async def mutate_card(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = _merge_inputs(params, body, kwargs)
        if b.get("action") == "delete":
            return {"ok": True, "data": {"deleted": self.worldbook.store.delete_card(str(b.get("card_id") or ""))}}
        payload = b.get("card") if isinstance(b.get("card"), dict) else b
        return {"ok": True, "data": self.worldbook.save_card(payload)}

    async def list_worldbooks(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": {"items": [wb.to_dict() for wb in self.worldbook.store.list_worldbooks()]}}

    async def mutate_worldbook(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = _merge_inputs(params, body, kwargs)
        action = str(b.get("action") or "save")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.worldbook.store.delete_worldbook(str(b.get("book_id") or ""))}}
        if action == "preview":
            draft = b.get("draft_config") if isinstance(b.get("draft_config"), dict) else {}
            eff_cfg = self.config_service.effective()
            lim_entries = int(draft.get("worldbook_max_entries", eff_cfg.get("worldbook_max_entries", self.worldbook.max_entries)))
            lim_const = int(draft.get("max_constant_entries", eff_cfg.get("max_constant_entries", self.worldbook.max_constant_entries)))
            lim_chars = max(200, int(draft.get("worldbook_max_chars", eff_cfg.get("worldbook_max_chars", self.worldbook.max_chars))))
            inject_mode = str(draft.get("inject_mode", eff_cfg.get("inject_mode", "extra")))
            res = self.worldbook.match(
                str(b.get("text") or ""),
                active_scenario=str(b.get("scenario") or ""),
                max_entries=lim_entries,
                max_constant_entries=lim_const,
                max_chars=lim_chars,
            )
            preview = self.worldbook.format_injection(res)
            used_chars = len(preview)
            const_count = sum(1 for m in res.matched if m.entry.constant)
            kw_count = len(res.matched) - const_count
            return {
                "ok": True,
                "data": {
                    "auto_scenario": res.auto_scenario,
                    "matched_uids": [m.entry.uid for m in res.matched],
                    "preview": preview,
                    "used_chars": used_chars,
                    "max_chars": lim_chars,
                    "budget_pct": round(min(100.0, (used_chars / lim_chars) * 100.0), 1) if lim_chars > 0 else 0.0,
                    "inject_mode": inject_mode,
                    "constant_count": const_count,
                    "keyword_count": kw_count,
                },
            }
        payload = b.get("book") if isinstance(b.get("book"), dict) else b
        return {"ok": True, "data": self.worldbook.save_worldbook(payload)}

    async def mutate_worldbook_entry(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = _merge_inputs(params, body, kwargs)
        book_id = str(b.get("book_id") or "").strip()
        action = str(b.get("action") or "upsert")
        entry_data = b.get("entry") if isinstance(b.get("entry"), dict) else b
        return {"ok": True, "data": self.worldbook.mutate_worldbook_entry(book_id, action=action, entry_data=entry_data)}

    async def batch_toggle_worldbook(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = _merge_inputs(params, body, kwargs)
        book_id = str(b.get("book_id") or "").strip()
        uids = [str(u) for u in (b.get("uids") or []) if str(u or "").strip()]
        enabled = bool(b.get("enabled", True))
        return {"ok": True, "data": self.worldbook.batch_toggle_entries(book_id, uids=uids, enabled=enabled)}

    async def get_config(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": self.config_service.payload()}

    async def update_config(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = _merge_inputs(params, body, kwargs)
        if b.get("reset") is True or b.get("action") == "reset":
            gid = str(b.get("group_id") or "").strip() or None
            return {"ok": True, "data": self.config_service.reset(group_id=gid)}
        incoming = b.get("config") if isinstance(b.get("config"), dict) else b
        return {"ok": True, "data": self.config_service.update(incoming)}

    async def get_map(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.geo_weather.get_map(_pid(q, b))}

    async def mutate_map(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "")
        if action == "route":
            route = self.geo_weather.plan_route(pid, destination_id=str(b.get("destination_id") or ""))
            self.scenes.bus.publish(pid, "map.route", route)
            return {"ok": True, "data": route}
        if action == "upload_azgaar":
            return {"ok": True, "data": self.geo_weather.upload_azgaar_map(pid, raw_map=str(b.get("map_data") or ""), seed=str(b.get("seed") or ""), name=str(b.get("name") or ""))}
        if action == "export_azgaar":
            doc = self.geo_weather.get_map(pid)
            return {"ok": True, "data": {"map": doc, "map_data": doc.get("azgaar_map_data", "")}}
        if action == "reset":
            return {"ok": True, "data": self.geo_weather.reset_map(pid)}
        if action == "upsert_place":
            return {"ok": True, "data": self.geo_weather.upsert_place(pid, place_id=str(b.get("place_id") or ""), name=str(b.get("name") or ""), x=float(b.get("x") or 0), y=float(b.get("y") or 0), kind=str(b.get("kind") or "landmark"))}
        if action == "delete_place":
            return {"ok": True, "data": self.geo_weather.delete_place(pid, place_id=str(b.get("place_id") or ""))}
        if b.get("mode") == "real":
            if "latitude" not in b or "longitude" not in b or b["latitude"] is None or b["longitude"] is None:
                raise ValueError("配置现实地图需要提供 latitude 与 longitude")
            try:
                lat, lon = float(b["latitude"]), float(b["longitude"])
            except (TypeError, ValueError) as exc:
                raise ValueError("latitude 与 longitude 必须为有效数字") from exc
            return {"ok": True, "data": self.geo_weather.configure_real_map(pid, name=str(b.get("name") or ""), latitude=lat, longitude=lon, tz_name=str(b.get("timezone") or ""), walking_kmh=float(b.get("walking_kmh") or 4.5))}
        return {"ok": True, "data": self.geo_weather.configure_virtual_map(pid, seed=str(b.get("seed") or ""), places=b.get("places"))}

    async def get_weather(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        force = str(q.get("refresh") or "").lower() in {"1", "true", "yes"}
        return {"ok": True, "data": await self.geo_weather.get_weather(_pid(q, b), force_refresh=force)}

    async def update_weather(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.geo_weather.configure_weather(_pid(q, b), mode=str(b.get("mode") or "simulated"), climate=str(b.get("climate") or "temperate"), tz_name=str(b.get("timezone") or ""), latitude=b.get("latitude"), longitude=b.get("longitude"))}

    async def get_scene(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.scenes.get_scene(_pid(q, b))}

    async def mutate_scene(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        if b.get("cabin_style"):
            return {"ok": True, "data": self.scenes.set_cabin_style(pid, str(b["cabin_style"]))}
        if b.get("keepsake_action") == "delete":
            return {"ok": True, "data": self.scenes.delete_keepsake(pid, title=str(b.get("title") or ""), index=b.get("index"))}
        if b.get("keepsake"):
            ks = b["keepsake"]
            return {"ok": True, "data": self.scenes.add_keepsake(pid, title=str(ks.get("title") or ""), note=str(ks.get("note") or ""))}
        return {"ok": True, "data": self.scenes.perform_action(pid, kind=str(b.get("kind") or "rest"), target=str(b.get("target") or ""))}

    async def render_postcard(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        snap = await self.build_snapshot(pid)
        card = await self.postcard.render(snap, shot_hint=str(b.get("shot_hint") or ""), prefer_3d=bool(b.get("prefer_3d", True)))
        saved = {
            "postcard_id": new_uid("pc_"),
            "persona_id": snap["persona_id"],
            "created_at": time.time(),
            **card,
            "data_base64": card["data_url"].split(",", 1)[1] if "," in str(card.get("data_url", "")) else "",
        }
        if b.get("save", True):
            self.clock.store.save_postcard(saved)
        return {"ok": True, "data": saved}

    async def list_postcards(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        items = self.clock.store.list_postcards(_pid(q, b), limit=int(q.get("limit") or 20))
        return {"ok": True, "data": {"items": items}}

    async def mutate_postcards(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = _merge_inputs(params, body, kwargs)
        if b.get("action") == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_postcard(str(b.get("postcard_id") or ""))}}
        raise ValueError("Unsupported postcards action")

    async def stream_snapshot(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge_inputs(params, body, kwargs)
        pid = _pid(q, b)
        try:
            since_seq = int(q.get("since_seq") or 0)
        except (TypeError, ValueError):
            since_seq = 0
        seq, events = self.scenes.bus.poll_events(pid, since_seq=since_seq)
        was_reset = since_seq > seq
        if was_reset:
            events = []
        return {
            "ok": True,
            "data": {
                "seq": seq, "reset": was_reset, "events": events,
                "snapshot": await self.build_snapshot(pid) if (since_seq <= 0 or was_reset or events) else None,
                "stream_supported": True,
            },
        }
