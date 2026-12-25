"""REST API sub-handlers for World Cards, WorldBooks, Config, Geography/Weather, Scenes, and Snapshots."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import API_PREFIX
from .models import new_uid
from .services.snapshot_service import strip_inline_media


def merge_inputs(
    params: dict[str, Any] | None, body: dict[str, Any] | None, kwargs: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    q = dict(params or kwargs.get("query") or {})
    b = dict(body or {})
    for k, v in kwargs.items():
        if k not in {"query", "request"} and k not in q:
            q[k] = v
    return q, b


def as_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def as_float(val: Any, default: float) -> float:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def as_optional_float(val: Any, field_name: str) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 必须为有效数字")
    try:
        return float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为有效数字") from exc


class WorldSpacesAPIHandlers:
    """Registers cards, worldbooks, config, map, weather, scene, snapshot, and stream endpoints."""

    def __init__(
        self,
        handle: ExtensionHandle,
        *,
        clock: Any,
        worldbook: Any,
        geo_weather: Any,
        scenes: Any,
        snapshot: Any,
        config_service: Any,
        subsystems: Any,
        resolve_persona_id: Callable[[dict[str, Any], dict[str, Any]], str],
        build_snapshot: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> None:
        self.handle = handle
        self.clock = clock
        self.worldbook = worldbook
        self.geo_weather = geo_weather
        self.scenes = scenes
        self.snapshot = snapshot
        self.config_service = config_service
        self.subsystems = subsystems
        self._resolve_persona_id = resolve_persona_id
        self._build_snapshot = build_snapshot

    def register(self) -> None:
        routes = [
            ("GET", f"{API_PREFIX}/cards", self.list_cards, "获取角色卡列表"),
            ("GET", f"{API_PREFIX}/cards/export", self.export_card, "导出角色卡为 SillyTavern V2 JSON"),
            ("POST", f"{API_PREFIX}/cards", self.mutate_card, "创建、导入（SillyTavern V1/V2）或删除角色卡"),
            ("GET", f"{API_PREFIX}/worldbooks", self.list_worldbooks, "获取世界书列表"),
            ("POST", f"{API_PREFIX}/worldbooks", self.mutate_worldbook, "保存、删除世界书或预览条目匹配"),
            ("POST", f"{API_PREFIX}/worldbooks/entry", self.mutate_worldbook_entry, "增删改或启停世界书条目"),
            ("POST", f"{API_PREFIX}/worldbooks/batch_toggle", self.batch_toggle_worldbook, "批量启用或停用世界书条目"),
            ("GET", f"{API_PREFIX}/config", self.get_config, "获取群间世界与见闻配置及结构"),
            ("POST", f"{API_PREFIX}/config", self.update_config, "更新或重置群间世界与见闻配置"),
            ("GET", f"{API_PREFIX}/map", self.get_map, "获取现实地理锚点、周边地点池与路况"),
            ("POST", f"{API_PREFIX}/map", self.mutate_map, "配置现实定位、刷新周边 POI、增删常去地点与路线规划"),
            ("GET", f"{API_PREFIX}/weather", self.get_weather, "获取缓存或实时天气快照"),
            ("POST", f"{API_PREFIX}/weather", self.update_weather, "配置天气来源与气候参数"),
            ("GET", f"{API_PREFIX}/scene", self.get_scene, "获取统一居家/外出空间与随身物品状态"),
            ("POST", f"{API_PREFIX}/scene", self.mutate_scene, "执行居家/外出空间动作与随身物品操作"),
            ("POST", f"{API_PREFIX}/postcard", self.capture_snapshot, "生成并保存生活随手拍（兼容旧路径）"),
            ("POST", f"{API_PREFIX}/snapshot", self.capture_snapshot, "生成并保存生活随手拍"),
            ("GET", f"{API_PREFIX}/postcards", self.list_postcards, "获取历史随手拍画廊（兼容旧路径）"),
            ("GET", f"{API_PREFIX}/snapshots", self.list_postcards, "获取历史随手拍画廊"),
            ("POST", f"{API_PREFIX}/postcards", self.mutate_postcards, "删除历史随手拍（兼容旧路径）"),
            ("POST", f"{API_PREFIX}/snapshots", self.mutate_postcards, "删除历史随手拍"),
            ("GET", f"{API_PREFIX}/stream", self.stream_snapshot, "获取世界状态增量事件流与快照"),
        ]
        for method, path, fn, summary in routes:
            self.handle.register_api(method, path, fn, summary=summary)

    async def list_cards(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": {"items": [c.to_dict() for c in self.worldbook.store.list_cards()]}}

    async def export_card(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.worldbook.export_card_tavern_v2(str(q.get("card_id") or b.get("card_id") or ""))}

    async def mutate_card(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = merge_inputs(params, body, kwargs)
        if b.get("action") == "delete":
            return {"ok": True, "data": {"deleted": self.worldbook.store.delete_card(str(b.get("card_id") or ""))}}
        payload = b.get("card") if isinstance(b.get("card"), dict) else b
        return {"ok": True, "data": self.worldbook.save_card(payload)}

    async def list_worldbooks(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": {"items": [wb.to_dict() for wb in self.worldbook.store.list_worldbooks()]}}

    async def mutate_worldbook(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = merge_inputs(params, body, kwargs)
        action = str(b.get("action") or "save")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.worldbook.store.delete_worldbook(str(b.get("book_id") or ""))}}
        if action == "preview":
            draft = b.get("draft_config") if isinstance(b.get("draft_config"), dict) else {}
            eff_cfg = self.config_service.effective()
            lim_entries = as_int(draft.get("worldbook_max_entries"), as_int(eff_cfg.get("worldbook_max_entries"), self.worldbook.max_entries))
            lim_const = as_int(draft.get("max_constant_entries"), as_int(eff_cfg.get("max_constant_entries"), self.worldbook.max_constant_entries))
            lim_chars = max(200, as_int(draft.get("worldbook_max_chars"), as_int(eff_cfg.get("worldbook_max_chars"), self.worldbook.max_chars)))
            inject_mode = str(draft.get("inject_mode", eff_cfg.get("inject_mode", "extra")))
            res = self.worldbook.match(
                str(b.get("text") or ""),
                active_scenario=str(b.get("scenario") or ""),
                max_entries=lim_entries,
                max_constant_entries=lim_const,
                max_chars=lim_chars,
                template_overrides=draft,
            )
            preview = self.worldbook.format_injection(res, include_tag=True)
            used_chars = len(preview)
            const_count = sum(1 for m in res.matched if m.entry.constant)
            kw_count = len(res.matched) - const_count
            return {
                "ok": True,
                "data": {
                    "auto_scenario": res.auto_scenario,
                    "matched_uids": [m.entry.uid for m in res.matched],
                    "skipped_for_budget": res.skipped_for_budget,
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
        _, b = merge_inputs(params, body, kwargs)
        book_id = str(b.get("book_id") or "").strip()
        action = str(b.get("action") or "upsert")
        entry_data = b.get("entry") if isinstance(b.get("entry"), dict) else b
        return {"ok": True, "data": self.worldbook.mutate_worldbook_entry(book_id, action=action, entry_data=entry_data)}

    async def batch_toggle_worldbook(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = merge_inputs(params, body, kwargs)
        book_id = str(b.get("book_id") or "").strip()
        uids = [str(u) for u in (b.get("uids") or []) if str(u or "").strip()]
        enabled = bool(b.get("enabled", True))
        return {"ok": True, "data": self.worldbook.batch_toggle_entries(book_id, uids=uids, enabled=enabled)}

    async def get_config(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": self.config_service.payload()}

    async def update_config(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = merge_inputs(params, body, kwargs)
        if b.get("reset") is True or b.get("action") == "reset":
            gid = str(b.get("group_id") or "").strip() or None
            return {"ok": True, "data": self.config_service.reset(group_id=gid)}
        incoming = b.get("config") if isinstance(b.get("config"), dict) else b
        return {"ok": True, "data": self.config_service.update(incoming)}

    async def get_map(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.geo_weather.get_map(self._resolve_persona_id(q, b))}

    async def mutate_map(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        action = str(b.get("action") or "").strip().lower()
        if action == "route":
            route = self.geo_weather.plan_route(pid, destination_id=str(b.get("destination_id") or ""))
            self.scenes.bus.publish(pid, "map.route", route)
            return {"ok": True, "data": route}
        if action == "reset":
            doc = self.geo_weather.reset_map(pid)
            self.scenes.bus.publish(pid, "map.updated", doc)
            return {"ok": True, "data": doc}
        if action == "refresh_pois":
            doc = await self.geo_weather.refresh_nearby_pois(
                pid, force=bool(b.get("force", True)), include_traffic=bool(b.get("include_traffic", True)),
            )
            self.scenes.bus.publish(pid, "map.pois_refreshed", doc)
            return {"ok": True, "data": doc}
        if action == "upsert_place":
            px = as_optional_float(b.get("x"), "x")
            py = as_optional_float(b.get("y"), "y")
            if px is None or py is None:
                raise ValueError("添加地点需要提供有效的经度 x 与纬度 y")
            doc = self.geo_weather.upsert_place(
                pid, place_id=str(b.get("place_id") or ""), name=str(b.get("name") or ""),
                x=px, y=py, kind=str(b.get("kind") or "landmark"), address=str(b.get("address") or ""),
            )
            self.scenes.bus.publish(pid, "map.updated", doc)
            return {"ok": True, "data": doc}
        if action == "delete_place":
            doc = self.geo_weather.delete_place(pid, place_id=str(b.get("place_id") or ""))
            self.scenes.bus.publish(pid, "map.updated", doc)
            return {"ok": True, "data": doc}
        if action in {"configure_real", ""} or b.get("mode") == "real":
            lat = as_optional_float(b.get("latitude"), "latitude")
            lon = as_optional_float(b.get("longitude"), "longitude")
            city = str(b.get("city") or "").strip()
            district = str(b.get("district") or "").strip()
            name = str(b.get("name") or "").strip()
            home_label = str(b.get("home_label") or "").strip()
            geocode = bool(b.get("geocode", True))
            refresh_pois = bool(b.get("refresh_pois", True))
            if (lat is None) != (lon is None):
                raise ValueError("latitude 与 longitude 必须同时提供")
            if lat is None and lon is None and not (geocode and (city or district or name)):
                raise ValueError("配置现实地理锚点需要提供城市/街区名或有效的 latitude 与 longitude")
            doc = await self.geo_weather.configure_real_location_async(
                pid, name=name, city=city, district=district, home_label=home_label,
                latitude=lat, longitude=lon, tz_name=str(b.get("timezone") or ""),
                walking_kmh=as_float(b.get("walking_kmh"), 4.5), geocode=geocode, refresh_pois=refresh_pois,
            )
            self.scenes.bus.publish(pid, "map.updated", doc)
            return {"ok": True, "data": doc}
        raise ValueError(f"Unsupported map action: {action}")

    async def get_weather(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        force = str(q.get("refresh") or "").lower() in {"1", "true", "yes"}
        return {"ok": True, "data": await self.geo_weather.get_weather(self._resolve_persona_id(q, b), force_refresh=force)}

    async def update_weather(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        lat = as_optional_float(b.get("latitude"), "latitude")
        lon = as_optional_float(b.get("longitude"), "longitude")
        if (lat is None) != (lon is None):
            raise ValueError("latitude 与 longitude 必须同时提供")
        return {
            "ok": True,
            "data": self.geo_weather.configure_weather(
                self._resolve_persona_id(q, b),
                mode=str(b.get("mode") or "simulated"),
                climate=str(b.get("climate") or "temperate"),
                tz_name=str(b.get("timezone") or ""),
                latitude=lat,
                longitude=lon,
            ),
        }

    async def get_scene(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        return {"ok": True, "data": self.scenes.get_scene(self._resolve_persona_id(q, b))}

    async def mutate_scene(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        if b.get("keepsake_action") == "delete":
            del_fn = getattr(self.scenes, "delete_keepsake", None)
            if callable(del_fn):
                return {"ok": True, "data": del_fn(pid, title=str(b.get("title") or ""), index=b.get("index"))}
            return {"ok": True, "data": self.subsystems.delete_keepsake(pid, item_id=str(b.get("item_id") or ""))}
        if isinstance(b.get("keepsake"), dict):
            ks = b["keepsake"]
            add_fn = getattr(self.scenes, "add_keepsake", None)
            if callable(add_fn):
                return {"ok": True, "data": add_fn(pid, title=str(ks.get("title") or ""), note=str(ks.get("note") or ""))}
            return {"ok": True, "data": self.subsystems.place_keepsake(pid, title=str(ks.get("title") or ""), summary=str(ks.get("note") or ""))}
        kind = str(b.get("kind") or b.get("action") or "rest").strip()
        return {
            "ok": True,
            "data": self.scenes.perform_action(
                pid, kind=kind, target=str(b.get("target") or ""), place_id=str(b.get("place_id") or ""),
            ),
        }

    async def capture_snapshot(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
        snap = await self._build_snapshot(pid)
        card = await self.snapshot.capture(
            snap,
            shot_hint=str(b.get("shot_hint") or ""),
            requester_scope=str(b.get("requester_scope") or ""),
            requester_user=str(b.get("requester_user") or ""),
            character_key=str(b.get("character_key") or ""),
        )
        saved = {
            "postcard_id": new_uid("snap_"),
            "persona_id": snap["persona_id"],
            "created_at": time.time(),
            **card,
        }
        if b.get("save", True):
            self.clock.store.save_postcard(strip_inline_media(saved))
        return {"ok": True, "data": saved}

    async def list_postcards(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        items = self.clock.store.list_postcards(self._resolve_persona_id(q, b), limit=as_int(q.get("limit"), 20))
        include_preview = str(q.get("include_preview", "true")).strip().lower() not in {"0", "false", "no"}
        if include_preview:
            hydrated: list[dict[str, Any]] = []
            for item in items:
                hydrated.append(await self.snapshot.hydrate_preview(item))
            items = hydrated
        return {"ok": True, "data": {"items": items}}

    async def mutate_postcards(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _, b = merge_inputs(params, body, kwargs)
        if b.get("action") == "delete":
            return {"ok": True, "data": {"deleted": self.clock.store.delete_postcard(str(b.get("postcard_id") or b.get("snapshot_id") or ""))}}
        raise ValueError("Unsupported snapshots action")

    async def stream_snapshot(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = merge_inputs(params, body, kwargs)
        pid = self._resolve_persona_id(q, b)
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
                "seq": seq,
                "reset": was_reset,
                "events": events,
                "snapshot": await self._build_snapshot(pid) if (since_seq <= 0 or was_reset or events) else None,
                "stream_supported": True,
            },
        }
