"""W11/W12: the queued job, autonomous action and idle loop share the same limits."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.models import HorizonCandidate
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.autonomy_reading import reading_block
from dynamics_world.services.horizons_helpers import day_start_ts
from dynamics_world.store import WorldSQLiteStore

PID = "reader"
ROOM = "demo:GroupMessage:17"
NOW = datetime(2026, 12, 1, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


@pytest.fixture
def world(tmp_path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"horizons_daily_read_limit": 1})
    try:
        rt.clock.transition(PID, state="idle", now=NOW)
        yield rt
    finally:
        rt.dispose()
        reset_hub()


@pytest.mark.parametrize("switch", ["enabled", "enable_idle_reading"])
def test_w11_queued_job_rechecks_switch_and_releases_slot(world, monkeypatch, switch):
    jobs = []
    chat = AsyncMock(return_value='{"digest":"光谱"}')
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    monkeypatch.setattr(world.handle.hub.llm, "submit_background", lambda job, **kw: jobs.append(job) or True)
    world.config_service.update({"horizons_review_mode": "human"})
    candidate = world.horizons.add_clipping(PID, title="星光", text="来自星星的光谱。")

    async def run():
        assert world._schedule_idle_read(PID, "17", ROOM, NOW)
        assert PID in world._queued_reads
        world.config_service.update({switch: False})
        await jobs.pop()()
        assert PID not in world._queued_reads
        chat.assert_not_awaited()
        assert not world.store.list_notes(PID)
        assert not world._schedule_idle_read(PID, "17", ROOM, NOW)
        assert reading_block(world.horizons, PID, now=NOW) == "reading_disabled"
        for kwargs in ({}, {"force": True, "autonomous": True}):
            result = await world.horizons.run_idle_reading_cycle(PID, now=NOW, **kwargs)
            assert result == {"status": "skipped", "reason": "reading_disabled"}
        api = world.api.horizons_api
        action = await api.mutate_notes(body={"persona_id": PID, "autonomous": True, "force": True})
        assert action["data"]["reason"] == "reading_disabled"
        for handler, name in ((api.mutate_candidate, "read_now"), (api.mutate_bookshelf, "read_next")):
            blocked = await handler(body={
                "action": name, "persona_id": PID, "autonomous": True, "candidate_id": candidate["candidate_id"],
            })
            assert blocked["data"]["reason"] == "reading_disabled"
        chat.assert_not_awaited()
        assert world.store.get_candidate(candidate["candidate_id"]).status == "new"
        manual = await api.mutate_candidate(body={
            "persona_id": PID, "candidate_id": candidate["candidate_id"], "action": "read_now",
        })
        assert manual["data"]["note"]["review_state"] == "pending_review"
        chat.assert_awaited_once()
        world.config_service.update({switch: True})
        assert world._schedule_idle_read(PID, "17", ROOM, NOW)
        await jobs.pop()()
        assert not world._queued_reads

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["fetch", "read", "review"])
def test_w11_disabled_during_await_stops_before_next_stage(world, monkeypatch, stage):
    candidate = world.store.upsert_candidate(HorizonCandidate(persona_id=PID, title="雨夜"))
    calls = []

    async def fetch(_):
        if stage == "fetch":
            world.config_service.update({"enabled": False})
        return "星星被云挡住了。", "full_text"

    async def chat(*args, **kwargs):
        step = "review" if calls else "read"
        calls.append(step)
        if stage == step:
            world.config_service.update({"enable_idle_reading": False})
        return '{"digest":"云层"}' if step == "read" else '{"verdict":"approve"}'

    monkeypatch.setattr(world.horizons, "_load_candidate_text", fetch)
    world.horizons.analysis_provider, world.horizons.review_provider = "read", "review"
    world.handle.hub.llm.bind_chat(chat)
    result = asyncio.run(world.horizons.run_idle_reading_cycle(PID, now=NOW, candidate_id=candidate.candidate_id))
    assert calls == {"fetch": [], "read": ["read"], "review": ["read", "review"]}[stage]
    assert result["reason"] == "reading_disabled"
    assert not world.store.list_notes(PID)
    assert not world.horizons._inflight
    assert world.store.get_candidate(candidate.candidate_id).status == "new"


@pytest.mark.parametrize("kind", ["ebook", "clipping"])
def test_w12_no_note_still_spends_one_read_and_interval_across_restart(world, monkeypatch, kind):
    chat = AsyncMock(return_value='{"worth_recording":false}')
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    store = world.store
    if kind == "ebook":
        store.save_book(PID, {
            "book_id": "book", "title": "四季", "total_chapters": 4,
            "chapters": [{"label": s, "text": s + "天"} for s in "春夏秋冬"],
        })
    else:
        for label in "春夏秋冬":
            world.horizons.add_clipping(PID, title=label, text=label + "天来了。")

    def read(now, **kwargs):
        return asyncio.run(world.horizons.run_idle_reading_cycle(PID, now=now, **kwargs))

    assert read(NOW)["reason"] == "not_worth_recording"
    assert world.clock.get_state(PID).last_idle_read_at == NOW
    for delta in (60, 120):
        assert read(NOW + delta)["reason"] == "min_read_interval"
        assert reading_block(world.horizons, PID, now=NOW + delta) == "min_read_interval"
    assert read(NOW + 1800, autonomous=True, force=True)["reason"] == "daily_limit_reached"
    assert reading_block(world.horizons, PID, now=NOW + 1800) == "daily_limit_reached"
    assert not store.list_notes(PID)
    assert not store.list_interests(PID)
    if kind == "ebook":
        assert store.list_books(PID)[0]["chapter_index"] == 1
    else:
        assert store.count_candidates(PID, status="skipped") == 1
        assert store.count_candidates(PID) == 3
    chat.assert_awaited_once()
    reopened = WorldSQLiteStore(store.db_path)
    try:
        assert reopened.count_reads_since(PID, day_start_ts(NOW)) == 1
        assert reopened.count_reads_since("other", day_start_ts(NOW)) == 0
    finally:
        reopened.close()
    assert read(NOW + 86400)["reason"] == "not_worth_recording"
    assert chat.await_count == 2
    assert store.count_reads_since(PID, day_start_ts(NOW + 86400)) == 1


def test_w12_receipt_survives_review_edit_and_delete_without_charging_twice(world, monkeypatch):
    monkeypatch.setattr(world.handle.hub.llm, "chat", AsyncMock(return_value=json.dumps({"digest": "海鸥"})))
    world.horizons.review_mode = "human"
    world.horizons.add_clipping(PID, title="海岸", text="海风和海鸥。")
    result = asyncio.run(world.horizons.run_idle_reading_cycle(PID, now=NOW))
    note_id = result["note"]["note_id"]
    world.horizons.edit_note(PID, note_id, title="海边")
    world.horizons.review_note(PID, note_id, state="approved")
    assert world.store.count_reads_since(PID, day_start_ts(NOW)) == 1
    assert world.store.delete_note(note_id)
    assert world.store.count_notes_since(PID, day_start_ts(NOW)) == 0
    assert reading_block(world.horizons, PID, now=NOW + 1800) == "daily_limit_reached"


def test_w12_local_midnight_resets_quota_but_not_interval_and_retry_is_not_a_read(world, monkeypatch):
    world.store.save_book(PID, {
        "book_id": "midnight", "title": "星空", "total_chapters": 2,
        "chapters": [{"label": s, "text": s} for s in ("月出", "日出")],
    })
    chat = AsyncMock(side_effect=[RuntimeError("offline"), '{"worth_recording":false}', '{"worth_recording":false}'])
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    midnight = day_start_ts(NOW) + 86400

    def read(at):
        return asyncio.run(world.horizons.run_idle_reading_cycle(PID, now=at))

    assert read(midnight - 3600)["reason"] == "llm_unavailable"
    assert not world.store.count_reads_since(PID, day_start_ts(NOW))
    assert read(midnight - 60)["reason"] == "not_worth_recording"
    assert read(midnight + 10)["reason"] == "min_read_interval"
    assert read(midnight + 1800)["reason"] == "not_worth_recording"
    assert world.store.count_reads_since(PID, midnight) == 1
    assert world.store.list_books(PID)[0]["status"] == "finished"
