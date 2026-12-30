"""Exercise opt-in indexing, retries, revocation and short replies through normal host hooks."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import DynamicsHub, IdleTickEvent, ReplyContext, ReplySentEvent, TurnEvent
from chat_dynamics.sdk.embedding import EmbeddingRoute
from chat_dynamics.services import embedding_route, prefetch
from chat_dynamics.services.local_facts import source_lines
from chat_dynamics.services.tool_profiles import select_context_tier
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services import raw_indexer
from dynamics_memory.services.memory_mode import lean_enabled, raw_enabled
from dynamics_memory.services.text_utils import index_text
from dynamics_memory.store import raw_index

ROOM = "qq:GroupMessage:12345"
PERSONA = "p"
MEMBER = "699"


@pytest.fixture
def app(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={
        "learning_enabled": False, "feedback_learning_enabled": False, "impression_enabled": False,
        "enable_rerank": False, "raw_memory_groups": "12345",
    })
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


async def ingest(rt, text, mid, *, sender=MEMBER, room=ROOM):
    event = TurnEvent(room, room.split(":")[-1], sender, "小茸", text, timestamp=time.time()-5*86400,
                      message_id=mid, persona_id=PERSONA)
    await rt.handle.bus.emit("on_turn_ingested", event)
    row = rt.store.fetchone("SELECT id FROM evidence WHERE umo=? AND message_id=?", (room, mid))
    return row["id"]


def test_group_settings_and_heartbeat_are_reversible(app, monkeypatch):
    async def run():
        hub = app.handle.hub
        uri = "/api/dynamics/memory/"
        calls = []

        async def embed(texts, **kwargs):
            calls.append(texts)
            return [[1.0, 0.0] for _ in texts]

        hub.llm.bind_embed(embed)
        await ingest(app, "又到下雪的季节了", "1")
        await ingest(app, "又到下雪的季节了", "2", sender="700")
        await ingest(app, "不在试用群", "3", room="qq:GroupMessage:6789")
        assert not lean_enabled(app.config, ROOM)
        await hub.panel.dispatch("POST", uri+"config", body={"lean_extraction_groups": "*"})
        assert lean_enabled(app.config, ROOM)
        assert not lean_enabled(app.config, "qq:GroupMessage:6789")
        assert not raw_enabled({"raw_memory_groups": "*"}, "qq:FriendMessage:12345")
        jobs = []

        def enqueue(fn, **kw):
            jobs.append((fn, kw))
            return True

        monkeypatch.setattr(hub.llm, "submit_background", enqueue)
        await app.raw_index.schedule(IdleTickEvent(metadata={"idle_batch_end": False}))
        assert not jobs
        await app._on_idle_tick(IdleTickEvent())
        fn, kw = next(j for j in jobs if j[1]["name"].startswith("memory-index:"))
        assert kw["deferrable_umo"] == ROOM
        kw["on_drop"]()
        assert not app.raw_index._scheduled
        app.raw_index._next_run = 0
        await app.raw_index.schedule(IdleTickEvent())
        await jobs[-1][0]()
        assert calls == [["又到下雪的季节了"]]
        assert not await app.raw_index.run_once(ROOM)
        assert len(calls) == 1
        assert len(app.store.list_unextracted_evidence(ROOM)) == 2
        status = await hub.panel.dispatch("GET", uri+"stats", params={"umo": ROOM, "include_raw_index": True})
        assert status["raw_index"]["total"] == status["raw_index"]["indexed"] == 2
        assert "raw_index" not in await hub.panel.dispatch("GET", uri+"stats", params={"umo": ROOM})
        await hub.panel.dispatch("POST", uri+"config", body={"raw_memory_groups": ""})
        assert not lean_enabled(app.config, ROOM)
        await ingest(app, "春天了", "4")
        assert not await app.raw_index.run_once(ROOM)
        assert len(calls) == 1

    asyncio.run(run())


def test_recheck_before_embed_and_after_model_or_permission_change(app, monkeypatch):
    async def run():
        hub = app.handle.hub
        eid = await ingest(app, "下周去看樱花", "1")
        original = raw_index.pending

        def withdraw(*args, **kw):
            selected = original(*args, **kw)
            app.store.update_evidence(eid, hidden=True)
            return selected

        fn = AsyncMock(return_value=[[1.0, 0.0]])
        hub.llm.bind_embed(fn)
        monkeypatch.setattr(raw_index, "pending", withdraw)
        assert not await app.raw_index.run_once(ROOM)
        fn.assert_not_awaited()
        monkeypatch.setattr(raw_index, "pending", original)
        await ingest(app, "我今天去散步", "2")

        async def change(texts, **kw):
            app.config["access_control_disabled_ids"] = MEMBER
            return [[0.0, 1.0]]

        hub.llm.bind_embed(change)
        assert not await app.raw_index.run_once(ROOM)
        assert not app.store.fetchone("SELECT 1 FROM raw_inputs")
        app.config["access_control_disabled_ids"] = ""
        hub.llm.bind_embed(fn)
        assert await app.raw_index.run_once(ROOM) == 1
        app.config["embedding_provider_id"] = "other"
        assert (await app.raw_index.status(ROOM))["pending"] == 1

    asyncio.run(run())


def test_first_failure_unknown_dimensions_then_restart(app, monkeypatch):
    async def run():
        hub = app.handle.hub
        await ingest(app, "周五吃拉面", "1")
        fn = AsyncMock(side_effect=[TimeoutError(), [[0.2, 0.8]], [[1.0, 0.0]]])
        route = EmbeddingRoute("embed", "example", "revA", 0, fn)
        hub.llm.bind_embed(fn, resolve_route=lambda pid: route)
        assert not await app.raw_index.run_once(ROOM)
        await ingest(app, "家里新养了小猫", "2")
        assert await app.raw_index.run_once(ROOM) == 1
        status = await app.raw_index.status(ROOM)
        assert (status["indexed"], status["pending"], status["failed"]) == (1, 0, 1)
        app.store.close()
        app.store.init()
        monkeypatch.setattr(raw_index, "time", SimpleNamespace(time=lambda: time.time()+90))
        assert await app.raw_index.run_once(ROOM) == 1
        assert (await app.raw_index.status(ROOM))["indexed"] == 2
        assert not app.store.fetchone("SELECT 1 FROM raw_inputs WHERE retry_at>0")
        route = EmbeddingRoute("embed", "example", "revB", 0, fn)
        assert (await app.raw_index.status(ROOM))["pending"] == 2

    asyncio.run(run())


def test_short_reply_guard_and_local_fact_attribution(app):
    async def run():
        hub = app.handle.hub
        text = "周六也得去公司赶进度"
        eid = await ingest(app, text, "work")
        hub.llm.bind_embed(AsyncMock(return_value=[[1.0, 0.0]]))
        assert await app.raw_index.run_once(ROOM) == 1
        query = "又要周末加班了"
        tier = select_context_tier(action="reply", state="casual", length="normal", is_private=False, trigger_text=query)
        assert tier == "minimal"
        ctx = ReplyContext(ROOM, "12345", PERSONA, query, MEMBER, extra={"context_tier": tier})
        await hub.bus.run_middleware("before_reply_context", ctx, concurrent=True)
        assert ctx.extra["memory_injected_ids"] == []
        assert ctx.extra["memory_injected_evidence_ids"] == [eid]
        assert list(source_lines(ctx, ctx.extra["memory_hits"])) == [text]
        assert await prefetch.validate_memory(ctx)
        app.config["access_control_disabled_ids"] = MEMBER
        assert not await prefetch.validate_memory(ctx)
        assert "memory_injected_evidence_ids" not in ctx.extra and text not in str(ctx.system_blocks)

    asyncio.run(run())


def test_astrbot_embedding_identity(monkeypatch):
    provider = SimpleNamespace(id="default", provider_config={"embedding_model": "model-a",
                               "embedding_dimensions": 1024, "embedding_dimensions_mode": "always"}, embed=AsyncMock())
    monkeypatch.setattr(embedding_route.hp, "resolve_embedding_provider", lambda *args: provider)
    first = embedding_route.resolve(None, "")
    assert first.model == "model-a" and first.dimensions == 1024
    provider.provider_config["embedding_model"] = "model-b"
    assert embedding_route.resolve(None, "").signature != first.signature


@pytest.mark.parametrize("prefix,route", [("@安安(12345678) ", "explicit_mention"), ("安安，", "vocative_mention")])
def test_addressed_question_and_structured_mention_body(app, prefix, route):
    record = app.store.add_evidence(EvidenceTurn(
        ROOM, MEMBER, "@安安(12345678) 我买了蓝色外套", persona_id=PERSONA, group_id="12345",
        timestamp=time.time()-86400, metadata={"mentioned_ids": ["12345678"], "mentions_bot": True},
    ))
    ctx = ReplyContext(ROOM, "12345", PERSONA, prefix+"我昨天说了什么？", MEMBER,
                       extra={"routing": {route: True, "bot_is_addressee": True}, "mentioned_ids": ["12345678"]})
    asyncio.run(app._before_reply_context(ctx))
    assert ctx.extra["memory_injected_evidence_ids"] == [record.id]
    assert "我买了蓝色外套" in str(ctx.system_blocks)
    assert "12345678" not in str(ctx.system_blocks)


@pytest.mark.parametrize("action", ["deleted", "edited", "forgotten"])
def test_bot_cannot_recall_a_revoked_parent(app, action):
    async def run():
        eid = await ingest(app, "旅游想去北海", "beach")
        old = app.store.add_memory(MemoryRecord(ROOM, "旅行想法", persona_id=PERSONA, evidence_ids=[eid]))
        await app._on_reply_sent(ReplySentEvent(
            ROOM, "12345", "你说过想去北海旅行", persona_id=PERSONA, timestamp=time.time()-86400,
            metadata={"bot_msg_id": "bot-1", "trigger_sender_id": MEMBER, "memory_injected_evidence_ids": [eid]},
        ))

        async def request():
            return await app.recall_service.recall(ROOM, "你昨天说了什么", persona_id=PERSONA, sender_id=MEMBER,
                                                   include_raw=True, touch=False)

        assert [hit.content for hit in await request()] == ["你说过想去北海旅行"]
        if action == "edited":
            app.store.update_evidence(eid, text="改去广州")
        elif action == "deleted":
            app.store.delete_evidence(eid)
        else:
            app.store.update_memory_status(old.id, "forgotten")
        assert not await request()
        assert all(t.role != "assistant" for t in raw_index.pending(app.store, ROOM, "test", 8, allowed=app.raw_index._allowed))

    asyncio.run(run())


def test_superseded_plan_only_available_as_historical_quote(app):
    raw = "周三晚上去图书馆取书"
    original = app.store.add_evidence(EvidenceTurn(ROOM, MEMBER, raw, persona_id=PERSONA, timestamp=time.time()-86400),
                                      indexed_tokens=index_text(raw))
    app.store.add_memory(MemoryRecord(ROOM, raw, persona_id=PERSONA, evidence_ids=[original.id],
                                      atom_type="planned", status="superseded"))

    def recall(text):
        return asyncio.run(app.recall_service.recall(ROOM, text, persona_id=PERSONA, sender_id=MEMBER,
                                                     use_vector=False, include_raw=True, touch=False))

    assert not recall("图书馆取书")
    assert [h.content for h in recall("我昨天说了什么")] == [raw]


def test_bounded_idle_passes_rotate_and_keep_oldest_reachable(app, monkeypatch):
    async def run():
        index = app.raw_index
        app.config["raw_memory_groups"] = "*"
        hub = app.handle.hub
        jobs, batches = [], []
        clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
        now = 100.0
        monkeypatch.setattr(raw_indexer, "time", clock)

        async def embed(texts, **kw):
            batches.append((now, texts))
            return [[1.0, 0.0] for _ in texts]

        def enqueue(fn, **kw):
            jobs.append((fn, kw["deferrable_umo"]))
            return True

        def fire():
            timer = index._timer
            assert timer and not timer.cancelled()
            timer.cancel()
            index._dispatch()

        monkeypatch.setattr(hub.llm, "submit_background", enqueue)
        hub.llm.bind_embed(embed)
        quiet = "qq:GroupMessage:11111"
        await ingest(app, "旧群的发言", "quiet", room=quiet)
        for i in range(20):
            await ingest(app, f"旧记录{i}", f"old-{i}")
        await asyncio.gather(index.schedule(IdleTickEvent()), index.schedule(IdleTickEvent()))
        assert len(jobs) == 1 and jobs[0][1] == ROOM
        for step in range(6):
            assert len(jobs) == 1
            fn, room = jobs.pop()
            assert room == (quiet if step == 2 else ROOM)
            await fn()
            if step == 5:
                break
            for i in range(11):
                await ingest(app, f"消息{step}-{i}", f"msg-{step}-{i}")
            now += 9
            fire()
            assert not jobs
            now += 1
            fire()
        assert len(batches) == 6 and not index._timer and not index._scheduled
        assert [at for at, _ in batches] == [100, 110, 120, 130, 140, 150]
        assert "旧记录0" in batches[1][1] and "消息2-10" in batches[3][1]
        assert all(len(texts) <= 10 for _, texts in batches)
        now += 10
        await index.schedule(IdleTickEvent())
        assert len(jobs) == 1
        index.close()
        await jobs.pop()[0]()
        assert len(batches) == 6

    asyncio.run(run())


def test_empty_backoff_wake_disable_and_unload(app, monkeypatch):
    async def run():
        hub, index = app.handle.hub, app.raw_index
        jobs = []

        def enqueue(fn, **kw):
            jobs.append((fn, kw["on_drop"]))
            return True

        monkeypatch.setattr(hub.llm, "submit_background", enqueue)
        fn = AsyncMock(return_value=[[1.0, 0.0]])
        hub.llm.bind_embed(fn)
        await ingest(app, "先处理的消息", "1")
        await index.schedule(IdleTickEvent())
        await jobs.pop()[0]()
        index._next_run = 0
        await index.schedule(IdleTickEvent())
        await jobs.pop()[0]()
        assert index._timer is None and ROOM in index._quiet_until
        index._next_run = 0
        await index.schedule(IdleTickEvent())
        assert not jobs
        index._next_run = time.monotonic() + 10
        await ingest(app, "新消息唤醒", "2")
        assert index._timer is not None and ROOM not in index._quiet_until
        index._next_run = 0
        await index.schedule(IdleTickEvent())
        assert len(jobs) == 1
        app.config["raw_memory_groups"] = ""
        await jobs.pop()[0]()
        assert not index._timer and not index._scheduled
        fn.assert_awaited_once()
        app.config["raw_memory_groups"] = "*"
        index._next_run = 0
        await index.schedule(IdleTickEvent())
        _, drop = jobs.pop()
        drop()
        timer = index._timer
        assert timer is not None
        app.dispose()
        assert timer.cancelled() and index._timer is None and not index._scheduled
        await index.schedule(IdleTickEvent())
        assert not jobs

    asyncio.run(run())
