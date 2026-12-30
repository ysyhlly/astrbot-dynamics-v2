"""Replay real SDK ingress/queue boundaries with controlled timers and no network."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, IdleTickEvent, TurnEvent
from chat_dynamics.services.budget import AgentBudgetScheduler
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.services import priority_extraction
from dynamics_memory.services.runtime_bg import schedule_extractions

ROOM = "qq:GroupMessage:111"
COLD = "qq:GroupMessage:222"
IMPORTANT = "请记住，我对花生过敏"


@pytest.fixture
def rt(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={
        "extraction_min_turns": 12, "extraction_batch_size": 14, "enable_vectors": False,
        "lean_extraction_groups": "111,222", "raw_memory_groups": "*", "feedback_learning_enabled": False,
    })
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


@pytest.fixture
def queue(rt, monkeypatch):
    jobs, prompts = [], []

    async def chat(prompt, **kwargs):
        prompts.append((kwargs["umo"], json.loads(prompt)["evidence"]))
        return '{"memories":[],"events":[],"culture":[],"traits":[]}'

    def enqueue(fn, **kw):
        jobs.append((fn, kw))
        return True

    rt.handle.hub.llm.bind_chat(chat)
    monkeypatch.setattr(rt.handle.hub.llm, "submit_background", enqueue)
    return SimpleNamespace(jobs=jobs, prompts=prompts)


def add(rt, text, *, room=ROOM, age=30, user="u1", persona="p"):
    return rt.store.add_evidence(EvidenceTurn(room, user, text, group_id=room.split(":")[-1],
                                             persona_id=persona, timestamp=time.time()-age))


async def send(rt, text, mid):
    event = TurnEvent(ROOM, "111", "u1", "橘子", text, persona_id="p", message_id=mid)
    assert not await rt.handle.bus.emit("on_turn_ingested", event)
    return rt.store.fetchone("SELECT id FROM evidence WHERE umo=? AND message_id=?", (ROOM, mid))["id"]


def fire(rt, room, mid):
    scheduler = rt.priority_extraction
    scheduler._timers[room].cancel()
    scheduler._fire(room, mid)


def test_urgent_hint_inside_large_backlog_merges_and_rechecks_anchor(rt, queue):
    async def run():
        for i in range(18):
            add(rt, f"今天在图书馆借书{i}", age=300)
        loop = asyncio.get_running_loop()
        first = await send(rt, IMPORTANT, "one")
        timer = rt.priority_extraction._timers[ROOM]
        assert 15 < timer.when()-loop.time() <= 30
        second = await send(rt, "图书馆的约定改到周六", "two")
        third = await send(rt, "请记住，我不吃芹菜", "three")
        assert rt.priority_extraction._timers[ROOM] is timer
        fire(rt, ROOM, first)
        assert len(queue.jobs) == 1 and ROOM in rt._inflight_extractions
        assert await schedule_extractions(rt, IdleTickEvent(umo=ROOM), time.time()) == 0
        rt.store.update_evidence(first, hidden=True)
        fn, options = queue.jobs.pop()
        assert options["name"] == "memory-extract:"+ROOM
        await fn()
        assert len(queue.prompts) == 1
        assert [r["id"] for r in queue.prompts[0][1]] == [second, third]
        assert len(rt.store.list_unextracted_evidence(ROOM)) == 18
        # The missed normal pass gets a new SDK admission and drains the oldest backlog.
        assert len(queue.jobs) == 1 and ROOM in rt._inflight_extractions
        await queue.jobs.pop()[0]()
        assert len(queue.prompts[1][1]) == 14
        assert len(rt.store.list_unextracted_evidence(ROOM)) == 4
        assert not rt._inflight_extractions
        await send(rt, IMPORTANT, "four")
        assert 25 < rt.priority_extraction._timers[ROOM].when() - loop.time() <= 30

    asyncio.run(run())


def test_timer_really_enqueues_without_heartbeat_and_unload_cancels(rt, queue, monkeypatch):
    async def run():
        monkeypatch.setattr(priority_extraction, "_MERGE_SECONDS", 0.0)
        await send(rt, IMPORTANT, "first")
        await asyncio.sleep(0.01)
        assert len(queue.jobs) == 1
        fn, kw = queue.jobs.pop()
        kw["on_drop"]()
        await fn()
        assert not rt._inflight_extractions and not queue.prompts
        await send(rt, "以后叫我小橘子", "second")
        timer = rt.priority_extraction._timers[ROOM]
        rt.dispose()
        assert timer.cancelled() and not rt.priority_extraction._timers

    asyncio.run(run())


@pytest.mark.parametrize("change", ["hide", "disable", "block", "already_extracted", "local", "circuit"])
def test_queued_fast_path_loses_authority(rt, queue, change):
    async def run():
        eid = await send(rt, IMPORTANT, "one")
        fire(rt, ROOM, eid)
        fn, _ = queue.jobs.pop()
        if change == "hide":
            rt.store.update_evidence(eid, hidden=True)
        elif change == "disable":
            rt.config["lean_extraction_groups"] = ""
        elif change == "block":
            rt.config["access_control_disabled_ids"] = "u1"
        elif change == "already_extracted":
            rt.store.mark_evidence_extracted([eid])
        elif change == "local":
            rt.config["provider_settings_background_llm_provider_id"] = "localhost/gemma-4-12b-it-qat"
        else:
            rt.handle.hub.llm.chat_retry_after = lambda pid: 30
        await fn()
        assert not queue.prompts and not rt._inflight_extractions

    asyncio.run(run())


def test_quiet_room_pages_past_disabled_and_forgotten_sources(rt, queue):
    rt.config["access_control_disabled_ids"] = "blocked"
    for i in range(130):
        add(rt, f"旧消息{i}", room=COLD, user="blocked", age=4200)
    forgotten = add(rt, "已遗忘的更正", room=COLD, age=3900)
    rt.store.execute("INSERT INTO raw_suppressed VALUES(?)", (forgotten.id,))
    eligible = add(rt, "今天搬进了新家", room=COLD, age=3600)

    async def run():
        assert await schedule_extractions(rt, IdleTickEvent(umo=ROOM), time.time()) == 1
        await queue.jobs.pop()[0]()

    asyncio.run(run())
    assert [e["id"] for e in queue.prompts[0][1]] == [eligible.id]
    assert rt.store.get_evidence(eligible.id).extracted
    assert not rt.store.get_evidence(forgotten.id).extracted


def test_threshold_normal_twelve_then_fourteen_and_quiet_tail(rt, queue):
    async def run():
        for i in range(11):
            await send(rt, f"今天在海边散步第{i}次", str(i))
        event = IdleTickEvent(umo=ROOM, persona_id="wrong")
        assert not await schedule_extractions(rt, event, time.time())
        assert not rt.priority_extraction._timers
        for i in range(11, 17):
            await send(rt, f"今天在海边散步第{i}次", str(i))
        assert await schedule_extractions(rt, event, time.time()) == 1
        await queue.jobs.pop()[0]()
        assert len(queue.prompts[0][1]) == 14
        assert not await schedule_extractions(rt, event, time.time())
        assert await schedule_extractions(rt, event, time.time()+1801) == 1
        await queue.jobs.pop()[0]()
        assert len(queue.prompts[1][1]) == 3

    asyncio.run(run())


def test_active_ticks_sweep_cold_rooms_fairly_after_restart(rt, queue):
    async def run():
        for i in range(34):
            add(rt, f"讨论工程进展{i}")
        old = add(rt, "在家烤了面包", room=COLD, age=1850, persona="cold")
        fresh = add(rt, "晚安", room=COLD, age=5, persona="cold")
        add(rt, "不同账号的旧原话", room="other:GroupMessage:222", age=2000)
        add(rt, "其他群的原话", room="qq:GroupMessage:333", age=2000)
        add(rt, "私聊的原话", room="qq:FriendMessage:222", age=2000)
        event = IdleTickEvent(umo=ROOM, persona_id="hot")
        now = time.time()
        for at in (now, now+60):
            assert await schedule_extractions(rt, event, at) == 1
            await queue.jobs.pop()[0]()
        assert {room for room, _ in queue.prompts} == {ROOM, COLD}
        assert [row["id"] for row in dict(queue.prompts)[COLD]] == [old.id]
        assert rt.store.list_unextracted_evidence(COLD) == [fresh]

    asyncio.run(run())


def test_startup_recovers_recent_hint_and_rechecks_tail_after_drop(rt, queue):
    async def run():
        old = add(rt, "普通话题", room=ROOM, age=2000)
        add(rt, "尚未达到时限", room=ROOM, age=15)
        hot = add(rt, IMPORTANT, room=COLD, age=30)
        assert await schedule_extractions(rt, IdleTickEvent(umo=ROOM), time.time()) == 1
        await asyncio.sleep(0.01)
        assert len(queue.jobs) == 2
        rt.store.update_evidence(old.id, hidden=True)
        for fn, _ in queue.jobs:
            await fn()
        assert [(u, [r["id"] for r in items]) for u, items in queue.prompts] == [(COLD, [hot.id])]
        assert not rt._inflight_extractions

    asyncio.run(run())


def test_no_fast_path_for_private_disabled_or_local(rt):
    async def run():
        for room in ("qq:FriendMessage:111", "qq:GroupMessage:333"):
            rt.priority_extraction.notify(add(rt, IMPORTANT, room=room))
        await send(rt, "你明天去见面吗？", "ask")
        rt.config["provider_settings_background_llm_provider_id"] = "localhost/gemma-4-12b-it-qat"
        await send(rt, IMPORTANT, "local")
        assert not rt.priority_extraction._timers

    asyncio.run(run())


def test_real_gateway_priority_preempted_without_duplicate(rt):
    async def run():
        llm = rt.handle.hub.llm
        budget = AgentBudgetScheduler(capacity=1, bg_idle_grace_seconds=.02)
        llm.bind_budget(budget)
        seen = []
        started = asyncio.Event()

        async def chat(prompt, **kw):
            seen.append(json.loads(prompt)["evidence"])
            if len(seen) == 1:
                started.set()
                await asyncio.Event().wait()
            return '{"memories":[]}'

        async def foreground():
            assert ROOM in rt._inflight_extractions
            assert not await schedule_extractions(rt, IdleTickEvent(umo=ROOM), time.time())
            return 1

        llm.bind_chat(chat)
        try:
            eid = await send(rt, IMPORTANT, "one")
            fire(rt, ROOM, eid)
            await asyncio.wait_for(started.wait(), 3)
            assert await budget.run("reply", foreground, provider_id="remote", acquire_timeout=1) == 1
            await asyncio.wait_for(llm._bg_q.join(), 4)
            assert len(seen) == 2 and seen[0] == seen[1]
            assert not rt._inflight_extractions and not rt.store.list_unextracted_evidence(ROOM)
        finally:
            await llm.shutdown()

    asyncio.run(run())
