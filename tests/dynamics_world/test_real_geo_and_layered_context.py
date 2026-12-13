"""Comprehensive tests for real-geo POI engine, unified location, layered context, decision middleware & snapshots."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import ReplyContext, get_hub, register_extension, reset_hub
from chat_dynamics.services.decider import build_decision_state
from dynamics_world.main import DynamicsWorldRuntime
from dynamics_world.services.geography_weather import gcj02_to_wgs84, wgs84_to_gcj02


@pytest.fixture
def runtime(tmp_path: Path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_geo_ctx.db", config={"enable_idle_reading": False})
    yield rt
    rt.dispose()
    reset_hub()


def _make_decision_input(persona_id: str, *, sender_name: str = "小明", text: str = "大家好") -> DecisionInput:
    return DecisionInput(
        umo="qq:GroupMessage:1001",
        group_id="1001",
        user_id="u1",
        sender_name=sender_name,
        text=text,
        msg_id="m1",
        persona_id=persona_id,
        vibe_mode=GroupChatMode.CHILL_FADE,
        telemetrics=RoomTelemetrics(),
        routing=RoutingResult(),
    )


def _shanghai_ts(hour: int, minute: int = 0) -> float:
    return datetime(2026, 6, 12, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class _FakeHttpResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self) -> _FakeHttpResponse:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    async def json(self, **_kw: Any) -> Any:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


class _FakeClientSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    async def __aenter__(self) -> _FakeClientSession:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, Any] | None = None,
        allow_redirects: bool = False,
        timeout: Any = None,
    ) -> _FakeHttpResponse:
        _ = (method, data, allow_redirects, timeout)
        return self._handler(url, params=params or {}, headers=headers or {})

    def get(self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, Any] | None = None, timeout: Any = None) -> _FakeHttpResponse:
        _ = timeout
        return self._handler(url, params=params or {}, headers=headers or {})


def test_wgs84_gcj02_roundtrip_and_amap_with_osm_fallback(
    runtime: DynamicsWorldRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import aiohttp

    pid = "anan"
    # 1. Coordinate conversion roundtrip accuracy (< ~1e-4 deg)
    orig_lon, orig_lat = 121.445, 31.223
    glon, glat = wgs84_to_gcj02(orig_lon, orig_lat)
    assert (glon, glat) != (orig_lon, orig_lat)
    rlon, rlat = gcj02_to_wgs84(glon, glat)
    assert abs(rlon - orig_lon) < 1e-4 and abs(rlat - orig_lat) < 1e-4

    # 2. Amap geocode + around POI + circle traffic success
    runtime.config_service.update({"geo_provider": "auto", "amap_api_key": "fake-amap-key-1234", "geo_traffic_enabled": True})
    cfg_payload = runtime.config_service.payload()
    assert cfg_payload["config"]["amap_api_key"] != "fake-amap-key-1234"
    assert cfg_payload["config"]["amap_api_key_set"] is True

    amap_calls: list[str] = []

    def _amap_handler(url: str, *, params: dict[str, Any], headers: dict[str, Any]) -> _FakeHttpResponse:
        amap_calls.append(url)
        if "/v3/geocode/geo" in url:
            return _FakeHttpResponse(200, {
                "status": "1",
                "geocodes": [{"location": "121.449,31.221", "city": "上海市", "district": "静安区"}],
            })
        if "/v3/place/around" in url:
            return _FakeHttpResponse(200, {
                "status": "1",
                "pois": [
                    {"id": "B001", "name": "愚园路独立咖啡馆", "address": "愚园路108号", "location": "121.448,31.220", "type": "餐饮服务;咖啡厅", "distance": "320"},
                    {"id": "B002", "name": "静安公园", "address": "南京西路1649号", "location": "121.451,31.223", "type": "风景名胜;公园广场", "distance": "450"},
                ],
            })
        if "/v3/traffic/status/circle" in url:
            return _FakeHttpResponse(200, {
                "status": "1",
                "trafficinfo": {"description": "静安寺周边主干道畅通"},
            })
        return _FakeHttpResponse(404, {})

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **kw: _FakeClientSession(_amap_handler))
    doc = asyncio.run(
        runtime.geo_weather.configure_real_location_async(
            pid, city="上海", district="静安区", name="静安寺住处", geocode=True, refresh_pois=True,
        )
    )
    assert doc["map_type"] == "real"
    assert "上海" in doc["city"]
    assert doc["poi_cache_meta"]["provider"] == "amap"
    pois = runtime.geo_weather.list_nearby_pois(pid)
    assert any("愚园路独立咖啡馆" in p["name"] for p in pois)

    # Refresh with include_traffic=True populates traffic_hint
    doc_tr = asyncio.run(runtime.geo_weather.refresh_nearby_pois(pid, force=True, include_traffic=True))
    assert "畅通" in str((doc_tr.get("traffic_hint") or {}).get("summary") or "")

    # 3. Amap failure automatically falls back to OSM Overpass without crashing
    def _amap_fail_osm_ok(url: str, *, params: dict[str, Any], headers: dict[str, Any]) -> _FakeHttpResponse:
        if "restapi.amap.com" in url:
            return _FakeHttpResponse(500, {"status": "0", "info": "DAILY_QUERY_OVER_LIMIT"})
        if "overpass" in url:
            return _FakeHttpResponse(200, {
                "elements": [
                    {"id": 9001, "lat": 31.222, "lon": 121.446, "tags": {"name": "街角独立书店", "shop": "books", "addr:street": "巨鹿路"}},
                ],
            })
        if "nominatim" in url:
            return _FakeHttpResponse(200, [{"lat": "31.223", "lon": "121.445", "address": {"city": "上海市", "suburb": "静安区"}}])
        return _FakeHttpResponse(200, {"elements": []})

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **kw: _FakeClientSession(_amap_fail_osm_ok))
    doc_fb = asyncio.run(runtime.geo_weather.refresh_nearby_pois(pid, force=True))
    assert doc_fb["poi_cache_meta"]["provider"] == "osm"
    assert any("街角独立书店" in p["name"] for p in runtime.geo_weather.list_nearby_pois(pid))

    # 4. Zero-I/O hot path: cached getters and context builders MUST NOT open ClientSession!
    def _forbid_http(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Hot path attempted forbidden network I/O!")

    monkeypatch.setattr(aiohttp, "ClientSession", _forbid_http)
    assert runtime.geo_weather.get_geo_cached(pid)["map_type"] == "real"
    dec_snap = runtime.context_builder.build_decision_snapshot(pid, sender_name="小明", text="附近有什么书店")
    assert dec_snap["city"] and any("书店" in h for h in dec_snap["topic_hooks"])
    blocks = runtime.context_builder.build_reply_context_blocks(pid, sender_name="小明", trigger_text="你好")
    assert blocks and blocks[0][0] == "world_now"


def test_unified_location_state_machine_and_layered_context_injection(runtime: DynamicsWorldRuntime) -> None:
    pid = "anan"
    ts = _shanghai_ts(14, 30)

    # Configure real city + POI
    runtime.geo_weather.configure_real_map(pid, city="上海", district="静安区", name="静安住处", latitude=31.223, longitude=121.445)
    runtime.geo_weather.upsert_place(pid, place_id="poi_cafe", name="愚园路咖啡馆", x=121.441, y=31.221, kind="cafe")

    # 1. Home mode synced from clock
    runtime.clock.transition(pid, state="awake", activity_code="writing", location="书房", outfit="居家针织衫", mood="专注", summary="整理读书笔记", now=ts)
    sc_home = runtime.scenes.sync_with_clock_slot(pid, location_label="书房", activity_code="writing", is_outing=False, now=ts)
    assert sc_home["location_mode"] == "home" and sc_home["current_room"] == "study"

    # 2. Outing mode synced from clock with carrying item
    runtime.scenes.perform_action(pid, kind="take", target="手账本", now=ts)
    sc_out = runtime.scenes.sync_with_clock_slot(pid, location_label="愚园路咖啡馆", activity_code="walking", place_id="poi_cafe", is_outing=True, now=ts)
    assert sc_out["location_mode"] == "outing" and sc_out["active_place_name"] == "愚园路咖啡馆"
    assert "手账本" in sc_out["carrying"]

    # Layer 1 (world_now) is always compact (<= 2 lines) and reflects outing POI + city + carrying
    blocks_out = runtime.context_builder.build_reply_context_blocks(pid, sender_name="路人", trigger_text="下午好", now=ts)
    assert blocks_out[0][0] == "world_now"
    assert len(blocks_out[0][1].splitlines()) <= 2
    assert "愚园路咖啡馆" in blocks_out[0][1] and "上海" in blocks_out[0][1] and "手账本" in blocks_out[0][1]
    assert "未问起勿提自己在干什么" in blocks_out[0][1]

    # 3. Layered Layer 2 (world_cues):
    # Place a keepsake and advance `now` beyond 48h so unrelated chat MUST NOT inject it
    runtime.subsystems.place_keepsake(pid, title="星月保温杯", summary="天冷多喝水", sender="小明", kind="gift")
    later_ts = ts + 72 * 3600.0
    blocks_unrelated = runtime.context_builder.build_reply_context_blocks(pid, sender_name="路人甲", trigger_text="晚上吃什么好", now=later_ts)
    tags_unrelated = [t for t, _ in blocks_unrelated]
    assert "world_now" in tags_unrelated and "world_cues" not in tags_unrelated

    # When gift sender ("小明") speaks -> world_cues triggers!
    blocks_sender = runtime.context_builder.build_reply_context_blocks(pid, sender_name="小明", trigger_text="最近怎么样", now=later_ts)
    cues_sender = dict(blocks_sender).get("world_cues", "")
    assert "星月保温杯" in cues_sender and "不要主动播报状态" in cues_sender

    # When unrelated speaker mentions the gift keyword ("保温杯") -> world_cues triggers!
    blocks_kw = runtime.context_builder.build_reply_context_blocks(pid, sender_name="小红", trigger_text="你那个星月保温杯好用吗", now=later_ts)
    assert "星月保温杯" in dict(blocks_kw).get("world_cues", "")

    # 4. Ecology disabled -> NEVER injects garden/hobby text; enabled -> injects recent highlight!
    assert runtime.subsystems.get_ecology(pid)["enabled"] is False
    runtime.subsystems.water_garden(pid, actor="安安")
    blocks_eco_off = runtime.context_builder.build_reply_context_blocks(pid, sender_name="路人", trigger_text="聊聊日常", now=later_ts)
    joined_off = "\n".join(c for _, c in blocks_eco_off)
    assert "花圃" not in joined_off and "菜畦" not in joined_off

    runtime.subsystems.set_ecology_enabled(pid, True)
    runtime.subsystems.cook_meal(pid, title="桂花乌龙茶", kind="tea")
    blocks_eco_on = runtime.context_builder.build_reply_context_blocks(pid, sender_name="路人", trigger_text="聊聊日常", now=time.time())
    assert "桂花乌龙茶" in dict(blocks_eco_on).get("world_cues", "")


def test_before_decision_context_middleware_and_decider_state(runtime: DynamicsWorldRuntime) -> None:
    hub = get_hub()
    pid = "anan"
    ts = _shanghai_ts(2, 0)

    # 1. Sleeping state sets busy_hint and injects compact persona_context into build_decision_state
    runtime.clock.transition(pid, state="sleep", activity_code="sleeping", location="卧室", mood="安稳", summary="深夜熟睡", now=ts)
    runtime.scenes.sync_with_clock_slot(pid, location_label="卧室", activity_code="sleeping", is_outing=False, now=ts)
    dec_in = _make_decision_input(pid, sender_name="路人", text="大家夜宵吃啥")
    dec_out = asyncio.run(hub.bus.run_middleware("before_decision_context", dec_in, timeout=0.5))
    ws = dec_out.context_blocks["world_state"]
    assert ws["state"] == "sleep" and "睡" in ws["busy_hint"]
    assert ws["topic_hooks"] == []

    state_payload = build_decision_state(dec_out)
    assert "persona_context" in state_payload
    assert len(json.dumps(state_payload["persona_context"], ensure_ascii=False)) <= 450

    # 2. Awake + matching weather / gift sender populates topic_hooks
    runtime.clock.transition(pid, state="awake", activity_code="reading", location="书房", mood="惬意", summary="看书喝茶", now=_shanghai_ts(15, 0))
    runtime.subsystems.place_keepsake(pid, title="手冲咖啡壶", sender="阿哲", kind="gift")
    dec_match = _make_decision_input(pid, sender_name="阿哲", text="外面今天天气怎么样，适合喝咖啡吗")
    dec_match_out = asyncio.run(hub.bus.run_middleware("before_decision_context", dec_match, timeout=0.5))
    hooks = dec_match_out.context_blocks["world_state"]["topic_hooks"]
    assert any("手冲咖啡壶" in h for h in hooks)
    assert len(hooks) >= 2  # weather + gift


def test_snapshot_service_visual_media_loose_coupling_fallback_and_proactive_highlight(
    runtime: DynamicsWorldRuntime,
    tmp_path: Path,
) -> None:
    hub = get_hub()
    pid = "anan"
    runtime.clock.transition(pid, state="awake", activity_code="reading", location="愚园路咖啡馆", outfit="米色风衣", mood="放松")
    runtime.geo_weather.configure_real_map(pid, city="上海", district="静安区", latitude=31.223, longitude=121.445)
    runtime.scenes.sync_with_clock_slot(pid, location_label="愚园路咖啡馆", activity_code="reading", place_id="poi_cafe", is_outing=True)

    # 1. Without visual_media registered -> graceful text_only fallback
    assert runtime.snapshot.is_visual_available() is False
    snap = asyncio.run(runtime.api.build_snapshot(pid))
    res_fallback = asyncio.run(runtime.snapshot.capture(snap, shot_hint="窗边拿铁"))
    assert res_fallback["renderer"] == "text_only" and res_fallback["file_path"] == ""
    assert "窗边拿铁" in res_fallback["caption"]

    # 2. Register mock visual_media + core outreach routes on PanelRouter (zero cross-package import!)
    img_file = tmp_path / "snap_out.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    img_file.write_bytes(png_bytes)

    vis_ext = register_extension("mock_visual_media", "1.0.0", title="Mock Visual")
    gen_calls: list[dict[str, Any]] = []
    outreach_calls: list[dict[str, Any]] = []

    async def _mock_chars(**_kw: Any) -> dict[str, Any]:
        return {"status": "ok", "items": [{"key": "anan_ref", "name": "anan"}]}

    async def _mock_generate(body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        gen_calls.append(dict(body or {}))
        return {"status": "ok", "job": {"job_id": "job_123", "status": "succeeded", "output_paths": [str(img_file)]}}

    async def _mock_preview(query: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        assert (query or {}).get("job_id") == "job_123"
        return {"status": "ok", "mime_type": "image/png", "data_base64": base64.b64encode(png_bytes).decode("ascii")}

    async def _mock_outreach(body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        outreach_calls.append(dict(body or {}))
        return {"sent": True, "reason": "ok"}

    vis_ext.register_api("GET", "/api/dynamics/visual/characters", _mock_chars)
    vis_ext.register_api("POST", "/api/dynamics/visual/generate", _mock_generate)
    vis_ext.register_api("GET", "/api/dynamics/visual/jobs/preview", _mock_preview)
    vis_ext.register_api("POST", "/api/dynamics/core/outreach/dispatch", _mock_outreach)

    try:
        assert runtime.snapshot.is_visual_available() is True
        res_img = asyncio.run(runtime.snapshot.capture(snap, shot_hint="窗外雨景", requester_scope="qq:GroupMessage:1"))
        assert res_img["renderer"] == "visual_media"
        assert res_img["file_path"] == str(img_file)
        assert res_img["data_url"].startswith("data:image/png;base64,")
        assert gen_calls and gen_calls[0]["character_key"] == "anan_ref"
        assert gen_calls[0]["background"] is False

        # 3. Proactive highlight sharing dispatches image attachment and enforces cooldown
        t0 = 1_800_000_000.0
        shared = asyncio.run(
            runtime.snapshot.maybe_share_highlight(
                pid,
                highlight_kind="new_poi",
                highlight_text="第一次打卡愚园路独立咖啡馆",
                target_umo="qq:GroupMessage:1",
                group_id="1",
                now=t0,
            )
        )
        assert shared is not None and shared["dispatched"] is True
        assert outreach_calls and outreach_calls[0]["attachments"] == [{"type": "image", "file_path": str(img_file)}]

        # Second call inside cooldown window (14400s) returns None
        blocked = asyncio.run(
            runtime.snapshot.maybe_share_highlight(
                pid,
                highlight_kind="weather_shift",
                highlight_text="突然下起暴雨",
                target_umo="qq:GroupMessage:1",
                group_id="1",
                now=t0 + 600.0,
            )
        )
        assert blocked is None

        # After cooldown elapses, sharing succeeds again
        shared2 = asyncio.run(
            runtime.snapshot.maybe_share_highlight(
                pid,
                highlight_kind="weather_shift",
                highlight_text="突然下起暴雨",
                target_umo="qq:GroupMessage:1",
                group_id="1",
                now=t0 + 15000.0,
            )
        )
        assert shared2 is not None and shared2["dispatched"] is True
    finally:
        vis_ext.dispose()

    # Verify before_reply_context injects world_now (not legacy world_clock / world_weather)
    ctx = asyncio.run(hub.bus.run_middleware("before_reply_context", ReplyContext(umo="g1", group_id="1", persona_id=pid, trigger_text="你好")))
    joined = "\n".join(ctx.system_blocks)
    assert "[world_now]" in joined
    assert "[world_clock]" not in joined
    assert "[world_weather]" not in joined
