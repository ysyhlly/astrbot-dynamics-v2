"""Tests for Dynamics World v2 Part 1 fixes: SDK submit_io decoupling, Base64 PNG bloat removal, and guardrails."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import register_extension, reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime


def test_weather_and_poi_refresh_use_sdk_submit_io_not_llm_queue(tmp_path: Path, monkeypatch: Any) -> None:
    """Weather & POI HTTP refreshes must route via handle.submit_io, never LLMGateway.submit_background."""

    async def _run() -> None:
        reset_hub()
        rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"weather_mode": "open_meteo"})
        try:
            llm_bg_calls: list[str] = []
            io_calls: list[str] = []
            wx_done = asyncio.Event()
            poi_done = asyncio.Event()

            orig_llm_bg = rt.handle.llm.submit_background
            orig_submit_io = rt.handle.submit_io

            def _spy_llm_bg(coro_factory: Any, **kw: Any) -> bool:
                llm_bg_calls.append(str(kw.get("name") or ""))
                return orig_llm_bg(coro_factory, **kw)

            def _spy_submit_io(coro_factory: Any, **kw: Any) -> bool:
                io_calls.append(str(kw.get("name") or ""))
                return orig_submit_io(coro_factory, **kw)

            async def _fake_get_weather(persona_id: str, **_kw: Any) -> dict[str, Any]:
                wx_done.set()
                return {"mode": "open_meteo", "current": {"label": "晴", "effect": "clear"}, "updated_at": 1_800_000_000.0}

            async def _fake_refresh_pois(persona_id: str, **_kw: Any) -> dict[str, Any]:
                poi_done.set()
                return rt.geo_weather.get_map(persona_id)

            monkeypatch.setattr(rt.handle.llm, "submit_background", _spy_llm_bg)
            monkeypatch.setattr(rt.handle, "submit_io", _spy_submit_io)
            monkeypatch.setattr(rt.geo_weather, "get_weather", _fake_get_weather)
            monkeypatch.setattr(rt.geo_weather, "refresh_nearby_pois", _fake_refresh_pois)

            assert rt._schedule_weather_refresh("anan", now=1_800_000_000.0) is True
            assert rt._schedule_poi_refresh("anan", include_traffic=False, now=1_800_000_000.0) is True

            await asyncio.wait_for(asyncio.gather(wx_done.wait(), poi_done.wait()), timeout=5.0)
            assert any(n.startswith("world_weather:") for n in io_calls)
            assert any(n.startswith("world_poi:") for n in io_calls)
            assert not any(n.startswith(("world_weather:", "world_poi:")) for n in llm_bg_calls)
        finally:
            rt.dispose()
            reset_hub()

    asyncio.run(_run())


def test_weather_refresh_fallback_to_local_bounded_asyncio_when_submit_io_missing(tmp_path: Path, monkeypatch: Any) -> None:
    """When running against an older SDK lacking handle.submit_io, weather refresh uses local bounded asyncio task."""

    async def _run() -> None:
        reset_hub()
        rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
        try:
            wx_done = asyncio.Event()
            llm_bg_calls: list[str] = []

            async def _fake_get_weather(persona_id: str, **_kw: Any) -> dict[str, Any]:
                wx_done.set()
                return {"mode": "simulated", "current": {"label": "晴", "effect": "clear"}, "updated_at": 1_800_000_000.0}

            monkeypatch.setattr(rt.handle, "submit_io", None)
            monkeypatch.setattr(rt.handle.llm, "submit_background", lambda *_a, **_kw: (llm_bg_calls.append("hit") or True))
            monkeypatch.setattr(rt.geo_weather, "get_weather", _fake_get_weather)

            assert rt._schedule_weather_refresh("anan", now=1_800_000_000.0) is True
            await asyncio.wait_for(wx_done.wait(), timeout=5.0)
            assert llm_bg_calls == []
        finally:
            rt.dispose()
            reset_hub()

    asyncio.run(_run())


def test_postcards_omit_base64_in_sqlite_and_lazy_hydrate_in_api(tmp_path: Path) -> None:
    """SQLite postcards rows must never persist Base64 PNG blobs when file_path exists, while API stays compatible."""
    hub = reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    img_file = tmp_path / "life_snap.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x11\x22\x33\x44" * 64
    img_file.write_bytes(png_bytes)

    vis = register_extension("mock_visual_b64", "1.0.0", title="Mock Visual")

    async def _mock_gen(**_kw: Any) -> dict[str, Any]:
        return {"status": "ok", "job": {"job_id": "job_snap_1", "status": "succeeded", "output_paths": [str(img_file)]}}

    vis.register_api("POST", "/api/dynamics/visual/generate", _mock_gen)

    try:
        # 1. Capture via REST API returns immediate data_url for UI compatibility, but SQLite omits Base64!
        resp = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/snapshot", body={"persona_id": "anan", "shot_hint": "书桌"})
        )
        assert resp["ok"] is True
        snap = resp["data"]
        assert snap["renderer"] == "visual_media"
        assert snap["file_path"] == str(img_file)
        assert snap["data_url"].startswith("data:image/png;base64,")

        # Raw SQLite row must have empty data_url and zero data_base64!
        raw_row = rt.store.fetchone("SELECT data_url, meta_json FROM postcards WHERE postcard_id = ?", (snap["postcard_id"],))
        assert raw_row is not None
        assert raw_row["data_url"] == ""
        assert "data_base64" not in raw_row["meta_json"]
        assert str(img_file.name) in raw_row["meta_json"]

        # 2. Proactive highlight share uses include_preview=False -> no base64 in returned snapshot or DB
        shared = asyncio.run(
            rt.snapshot.maybe_share_highlight(
                "anan",
                highlight_kind="new_poi",
                highlight_text="打卡新咖啡馆",
                target_umo="qq:GroupMessage:1",
                now=1_800_000_000.0,
            )
        )
        assert shared is not None
        assert shared["snapshot"].get("data_url", "") == ""
        assert "data_base64" not in shared["snapshot"]

        # 3. GET /api/dynamics/world/postcards lazy-reads from disk by default, and respects include_preview=false
        listed_full = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/postcards", query={"persona_id": "anan"}))
        assert listed_full["ok"] is True
        items_full = listed_full["data"]["items"]
        assert len(items_full) == 2
        expected_b64 = base64.b64encode(png_bytes).decode("ascii")
        assert all(it["data_url"] == f"data:image/png;base64,{expected_b64}" for it in items_full)

        listed_light = asyncio.run(
            hub.panel.dispatch("GET", "/api/dynamics/world/postcards", query={"persona_id": "anan", "include_preview": "false"})
        )
        assert all(it["data_url"] == "" for it in listed_light["data"]["items"])
    finally:
        vis.dispose()
        rt.dispose()
        reset_hub()
