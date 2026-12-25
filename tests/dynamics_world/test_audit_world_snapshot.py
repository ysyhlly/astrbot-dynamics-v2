"""Exercise the shared command/tool cooldown using only local in-memory doubles."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services import commands_tools

ROOM = "chat:GroupMessage:1"
PHOTO = {"renderer": "visual_media", "shot": "auto", "caption": "窗边", "job_id": "sample"}


@pytest.fixture
def rt(monkeypatch):
    reset_hub()
    runtime = DynamicsWorldRuntime(db_path=":memory:", config={"snapshot_cooldown_seconds": 180})
    monkeypatch.setattr(runtime.geo_weather, "get_weather", AsyncMock(return_value={}))
    monkeypatch.setattr(runtime.snapshot, "capture", AsyncMock(return_value=PHOTO))
    try:
        yield runtime
    finally:
        runtime.dispose()
        reset_hub()


def test_w17_concurrent_single_winner_and_cooldown_begins_when_saved(rt, monkeypatch):
    current = 10_000.0
    monkeypatch.setattr(commands_tools, "time", SimpleNamespace(time=lambda: current))

    async def delayed(*args, **kwargs):
        nonlocal current
        await asyncio.sleep(0)
        current += 200.0
        return PHOTO

    rt.snapshot.capture.side_effect = delayed

    async def run():
        nonlocal current
        command = rt.commands.cmd_life_snapshot
        results = await asyncio.gather(*(
            command(umo=ROOM, sender_id=str(i), is_group=True, persona_id="p") for i in range(3)
        ))
        assert sum(r["ok"] for r in results) == 1
        rt.geo_weather.get_weather.assert_awaited_once()
        rt.snapshot.capture.assert_awaited_once()
        assert len(rt.store.list_postcards("p")) == 1
        current += 179
        assert "冷却中" in await rt.commands.tool_take_life_snapshot(umo=ROOM, sender_id="another", persona_id="p")
        current += 1
        assert (await command(umo=ROOM, persona_id="p"))["ok"]
        assert len(rt.store.list_postcards("p")) == 2
        assert rt.snapshot.capture.await_count == 2

    asyncio.run(run())


def test_w17_reserves_before_weather_and_does_not_serialize_different_sessions(rt):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def held_weather(pid):
            if not started.is_set():
                started.set()
                await release.wait()
            return {}

        rt.geo_weather.get_weather.side_effect = held_weather
        capture = rt.commands.cmd_life_snapshot
        pending = asyncio.create_task(capture(umo=ROOM, persona_id="p", now=800))
        await started.wait()
        try:
            assert "画廊" not in await rt.commands.tool_take_life_snapshot(umo=ROOM, persona_id="p", now=800)
            assert not (await capture(umo=ROOM, persona_id="another", now=800))["ok"]
            assert (await capture(umo=ROOM + "2", persona_id="p", now=800))["ok"]
        finally:
            release.set()
            await pending
        assert rt.snapshot.capture.await_count == rt.geo_weather.get_weather.await_count == 2
        assert len(rt.store.list_postcards("p")) == 2

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["cancelled", "weather", "render", "save"])
def test_w17_cancellation_or_failure_releases_slot_without_cooldown(rt, failure, monkeypatch):
    async def run():
        def request():
            return rt.commands.cmd_life_snapshot(umo=ROOM, persona_id="p", now=1000)

        with monkeypatch.context() as patch:
            if failure == "cancelled":
                started = asyncio.Event()

                async def blocked(*args, **kwargs):
                    started.set()
                    await asyncio.Event().wait()

                patch.setattr(rt.snapshot, "capture", blocked)
                pending = asyncio.create_task(request())
                await started.wait()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                def fail(*args, **kwargs):
                    raise RuntimeError("local failure")

                if failure == "weather":
                    patch.setattr(rt.geo_weather, "get_weather", AsyncMock(side_effect=fail))
                elif failure == "render":
                    patch.setattr(rt.snapshot, "capture", AsyncMock(side_effect=fail))
                else:
                    patch.setattr(rt.store, "save_postcard", fail)
                with pytest.raises(RuntimeError, match="local failure"):
                    await request()
        assert not rt.store.list_postcards("p")
        assert (await request())["ok"]
        assert not (await request())["ok"]
        assert len(rt.store.list_postcards("p")) == 1

    asyncio.run(run())


def test_w17_explicit_bypass_does_not_reset_the_normal_window(rt):
    async def run():
        command = rt.commands.cmd_life_snapshot
        assert (await command(umo=ROOM, persona_id="p", now=0))["ok"]
        assert (await command(umo=ROOM, persona_id="p", now=150, bypass_cooldown=True))["ok"]
        assert not (await command(umo=ROOM, persona_id="p", now=179))["ok"]
        assert (await command(umo=ROOM, persona_id="p", now=180))["ok"]

    asyncio.run(run())


def test_w17_explicit_render_failure_can_retry_and_text_fallback_still_counts(rt):
    async def run():
        rt.snapshot.capture.side_effect = [{"ok": False}, {"renderer": "text_only", "caption": "雨天"}]
        command = rt.commands.cmd_life_snapshot
        assert not (await command(persona_id="p", umo=ROOM, now=900))["ok"]
        result = await command(persona_id="p", umo=ROOM, now=900)
        assert result["ok"] and "纯文字实况" in result["text"]
        assert len(rt.store.list_postcards("p")) == 1
        assert not (await command(persona_id="p", umo=ROOM, now=901))["ok"]

    asyncio.run(run())
