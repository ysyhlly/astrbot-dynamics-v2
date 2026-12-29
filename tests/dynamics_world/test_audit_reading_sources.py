"""W15: poll results must still belong to the active source when they commit."""

from __future__ import annotations

import asyncio

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.store import WorldSQLiteStore

PID = "reader"


@pytest.fixture
def world(tmp_path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    try:
        yield rt
    finally:
        rt.dispose()
        reset_hub()


@pytest.mark.parametrize("change", ["disable", "delete", "edit", "reenable", "unchanged"])
@pytest.mark.parametrize("failure", [False, True])
def test_w15_poll_races_administration(world, monkeypatch, change, failure):
    api = world.api.horizons_api
    sid = world.horizons.add_source(PID, source_kind="clippings", name="初版")["source_id"]
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow_poll(source, cursor):
        started.set()
        await resume.wait()
        if failure:
            raise RuntimeError("poll failed")
        return {
            "next_cursor": {"page": 9}, "cooldown_until": 9876,
            "items": [{"external_id": "old", "title": "旧版本的结果"}],
        }

    monkeypatch.setattr(world.horizons._adapter_for("builtin:clippings"), "poll", slow_poll)

    async def run():
        async def request(action, **kw):
            res = await api.mutate_source(body={"action": action, "source_id": sid, "persona_id": PID, **kw})
            return res["data"]

        polling = asyncio.create_task(request("poll"))
        await asyncio.wait_for(started.wait(), timeout=2)
        if change in {"disable", "reenable"}:
            assert (await request("toggle", enabled=False))["enabled"] is False
            if change == "reenable":
                assert (await request("toggle", enabled=True))["enabled"] is True
        elif change == "delete":
            assert (await request("delete"))["deleted"]
        elif change == "edit":
            assert (await request("update", name="新版", config={"notes": "更新"}))["name"] == "新版"
        resume.set()
        return await asyncio.wait_for(polling, timeout=2)

    result = asyncio.run(run())
    accepted = change == "unchanged"
    reopened = WorldSQLiteStore(world.store.db_path)
    try:
        src = reopened.get_horizon_source(sid)
        if change == "delete":
            assert src is None
        else:
            assert src.enabled == (change != "disable")
            assert src.name == ("新版" if change == "edit" else "初版")
            assert src.config["notes"] == ("更新" if change == "edit" else "")
            assert src.cursor == ({"page": 9} if accepted and not failure else {})
            assert src.cooldown_until == (9876 if accepted and not failure else 0)
            assert (src.last_polled_at > 0) == accepted
            assert src.last_error == ("poll failed" if accepted and failure else "")
        assert result["polled"] == 1
        assert bool(result["errors"]) == (accepted and failure)
        assert result["ingested"] == reopened.count_candidates(PID, status="all") == int(accepted and not failure)
    finally:
        reopened.close()


def test_w15_concurrent_success_cannot_overwrite_newer_cursor_or_import_partial_items(world, monkeypatch):
    sid = world.horizons.add_source(PID, source_kind="clippings", name="汇总")["source_id"]
    started, resume = asyncio.Event(), asyncio.Event()

    async def poll(source, cursor):
        if not started.is_set():
            started.set()
            await resume.wait()
            key = "first"
        else:
            key = "second"
        return {"next_cursor": {"key": key}, "items": [{"external_id": key, "title": key}]}

    monkeypatch.setattr(world.horizons._adapter_for("builtin:clippings"), "poll", poll)

    async def run():
        old = asyncio.create_task(world.horizons.poll_persona_sources(PID, force=True, now=100))
        await asyncio.wait_for(started.wait(), timeout=2)
        new = await world.horizons.poll_persona_sources(PID, force=True, now=101)
        assert new["ingested"] == 1
        resume.set()
        assert (await old)["ingested"] == 0

    asyncio.run(run())
    assert world.store.get_horizon_source(sid).cursor == {"key": "second"}
    assert [c.external_id for c in world.store.list_candidates(PID)] == ["second"]


def test_w15_rollback_partial_batch_and_retry_without_losing_cursor(world, monkeypatch):
    sid = world.horizons.add_source(PID, source_kind="clippings", name="合订本")["source_id"]

    async def poll(source, cursor):
        assert cursor == {}
        return {"next_cursor": {"seen": 2}, "items": [{"external_id": k, "title": k} for k in ("a", "b")]}

    monkeypatch.setattr(world.horizons._adapter_for("builtin:clippings"), "poll", poll)
    store = world.store
    store.execute(
        """CREATE TEMP TRIGGER fail_second BEFORE INSERT ON horizon_candidates WHEN NEW.external_id='b'
           BEGIN SELECT RAISE(ABORT,'test: storage failed'); END"""
    )
    result = asyncio.run(world.horizons.poll_persona_sources(PID, force=True))
    assert result["ingested"] == 0 and result["errors"]
    assert not store.count_candidates(PID)
    assert store.get_horizon_source(sid).cursor == {}
    store.execute("DROP TRIGGER fail_second")
    assert asyncio.run(world.horizons.poll_persona_sources(PID, force=True))["ingested"] == 2
    assert store.get_horizon_source(sid).cursor == {"seen": 2}
    assert store.count_candidates(PID) == 2


@pytest.mark.parametrize("failure", [False, True])
def test_w15_s13_source_provider_replaced_during_poll(world, failure):
    """Configuration can stay unchanged when the source adapter itself reloads."""
    slots = world.handle.slots
    name = "world.horizon_source"

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()

        async def first(**kwargs):
            started.set()
            await resume.wait()
            if failure:
                raise RuntimeError("late failure")
            return {"next_cursor": {"stale": 1}, "items": [{"external_id": "old", "title": "旧结果"}]}

        async def second(**kwargs):
            return {"next_cursor": {"new": 1}, "items": [{"external_id": "new", "title": "新结果"}]}

        slots.register(name, "ext:feed", "feed", first)
        slots.set_active(name, ["ext:feed"])
        sid = world.horizons.add_source(PID, provider_id="ext:feed", source_kind="feed", name="示例")["source_id"]
        task = asyncio.create_task(world.horizons.poll_persona_sources(PID, force=True))
        await asyncio.wait_for(started.wait(), 2)
        slots.remove_plugin("feed")
        slots.register(name, "ext:feed", "feed", second)
        baseline = slots.slot_snapshot(name)
        resume.set()
        result = await task
        assert result["polled"] == 1 and result["ingested"] == 0 and result["errors"] == []
        assert result["sources"][0]["status"] == "superseded"
        assert not any(result[k] for k in ("inserted", "updated", "duplicate", "failed", "backoff"))
        assert slots.slot_snapshot(name) == baseline
        assert world.store.get_horizon_source(sid).cursor == {}
        assert not world.store.count_candidates(PID)
        assert (await world.horizons.poll_persona_sources(PID, force=True))["ingested"] == 1
        assert world.store.get_horizon_source(sid).cursor == {"new": 1}

    asyncio.run(run())
