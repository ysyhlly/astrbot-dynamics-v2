"""W04. The real background jobs run locally with fake weather, camera and Core dispatch."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import register_extension, reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services import bg_tasks

PID = "sample"
UMO = "demo:GroupMessage:101"
MIDNIGHT = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
HOUR = 3600
SHIFT = {"highlight_kind": "weather_shift", "highlight_text": "外面下雨了", "target_umo": UMO, "group_id": "101"}


@pytest.fixture
def scene(tmp_path, monkeypatch):
    hub = reset_hub()
    world = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"enable_idle_reading": False})
    world._last_active_session[PID] = (UMO, "101")
    world.clock.transition(PID, state="awake", timezone="UTC", quiet_hours="00:00-08:00")
    io, background, requests = [], [], []

    async def dispatch(body=None, **_kw):
        requests.append(body)
        return {"sent": True}

    fake = register_extension("outreach_test", "1.0.0")
    fake.register_api("POST", "/api/dynamics/core/outreach/dispatch", dispatch)
    monkeypatch.setattr(world.handle, "submit_io", lambda job, **kw: io.append((job, kw)) is None)
    monkeypatch.setattr(hub.llm, "submit_background", lambda job, **kw: background.append((job, kw)) is None)
    camera = AsyncMock(return_value={"caption": "窗外下雨", "renderer": "text_only", "file_path": ""})
    monkeypatch.setattr(world.snapshot, "capture", camera)
    monkeypatch.setattr(world.geo_weather, "get_weather_cached",
                        lambda *args, **kw: ({"current": {"effect": "sun", "label": "晴"}}, True))
    weather = AsyncMock(return_value={"current": {"effect": "rain", "label": "雨"}})
    monkeypatch.setattr(world.geo_weather, "get_weather", weather)
    try:
        yield SimpleNamespace(world=world, io=io, background=background, requests=requests,
                              camera=camera, weather=weather, fake=fake)
    finally:
        fake.dispose()
        world.dispose()
        reset_hub()


@pytest.mark.parametrize("state,hour", [("sleep", 2), ("awake", 2), ("sleep", 12), ("idle", 0)])
def test_sleep_allows_weather_refresh_without_a_queued_highlight(scene, state, hour):
    async def run():
        rt = scene.world
        rt.clock.transition(PID, state=state)
        at = MIDNIGHT + hour * HOUR
        assert rt._schedule_weather_refresh(PID, now=at)
        await scene.io.pop()[0]()
        scene.weather.assert_awaited_once_with(PID, force_refresh=True, now=at)
        assert not scene.background and not rt._queued_highlights and not rt._queued_weather
        assert await rt.snapshot.maybe_share_highlight(PID, now=at, **SHIFT) is None
        scene.camera.assert_not_awaited()
        assert not scene.requests and not rt.store.list_outreach(PID)

        rt.clock.transition(PID, state="awake")
        assert rt._schedule_weather_refresh(PID, now=MIDNIGHT + 8 * HOUR)
        await scene.io.pop()[0]()
        job, _ = scene.background.pop()
        await job()
        await job()
        assert len(scene.requests) == 1
        assert scene.requests[0]["reason"] == "world_highlight:weather_shift" and scene.requests[0]["umo"] == UMO
        scene.camera.assert_awaited_once()
        assert not rt._queued_highlights

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["queued", "capturing", "fallback", "direct", "disabled", "quiet_edit"])
def test_clock_changes_cancel_only_proactive_work_before_dispatch(scene, phase):
    async def run():
        rt = scene.world
        at = MIDNIGHT + 15 * HOUR

        async def camera(*args, **kwargs):
            if phase == "disabled":
                rt.snapshot.snapshot_proactive_enabled = False
            elif phase == "quiet_edit":
                rt.clock.transition(PID, quiet_hours="14:00-16:00")
            else:
                rt.clock.transition(PID, state="sleep")
            return {"caption": "下雨", "file_path": ""}

        scene.camera.side_effect = camera
        if phase == "fallback":
            scene.fake.dispose()
        if phase == "direct":
            assert await rt.snapshot.maybe_share_highlight(PID, now=at, **SHIFT) is None
        else:
            assert rt._schedule_highlight_share(PID, now=at, **SHIFT)
            if phase == "queued":
                rt.clock.transition(PID, state="sleep")
            await scene.background.pop()[0]()
        assert scene.camera.await_count == int(phase != "queued")
        assert not scene.requests and not rt.store.list_outreach(PID)
        assert PID not in rt.snapshot._proactive_last_shared and not rt._queued_highlights
        # The manual camera is not disabled by the proactive quiet-hours gate.
        result = await rt.snapshot.capture({"persona_id": PID}, now=at)
        assert result["caption"] == "下雨"

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["queue", "camera"])
def test_elapsed_time_crossing_quiet_boundary_without_a_clock_tick(scene, phase, monkeypatch):
    async def run():
        rt = scene.world
        start = MIDNIGHT + 24 * HOUR - 2
        wall = [start]
        monkeypatch.setattr(bg_tasks, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: wall[0]),
                            raising=False)

        async def camera(*args, **kwargs):
            wall[0] = start + 4
            return {"caption": "下雨", "file_path": ""}

        scene.camera.side_effect = camera
        assert rt._schedule_highlight_share(PID, now=start, **SHIFT)
        if phase == "queue":
            wall[0] = start + 4
        await scene.background.pop()[0]()
        assert not scene.requests and not rt.store.list_outreach(PID)
        assert scene.camera.await_count == int(phase == "camera")

    asyncio.run(run())
