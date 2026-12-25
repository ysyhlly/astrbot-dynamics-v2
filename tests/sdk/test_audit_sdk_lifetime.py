"""A saved model proxy belongs to its originating extension registration."""

import asyncio

import pytest

from chat_dynamics.sdk import DynamicsHub, LLMGateway


def test_s07_old_proxy_cannot_submit_call_or_cancel_replacement_jobs():
    async def run():
        hub = DynamicsHub()
        first = hub.register_extension("mem", "1")
        stale = first.llm
        saved_submit = stale.submit_background
        calls, callbacks = [], []

        async def backend(prompt, **kwargs):
            calls.append(prompt)
            return "ok"

        hub.llm.bind_chat(backend)
        first.dispose()
        try:
            assert not saved_submit(lambda: hub.llm.chat("stale"), on_drop=lambda: callbacks.append("stale"))
            fresh = hub.register_extension("mem", "1")
            assert not stale.submit_background(lambda: hub.llm.chat("old"), plugin_id="other")
            assert not first.llm.submit_background(lambda: hub.llm.chat("resurrected"))
            for request in (stale.chat("bad"), stale.rerank("bad", ["a"]), stale.embed(["bad"])):
                with pytest.raises(RuntimeError, match="disposed"):
                    await request
            assert fresh.llm.submit_background(lambda: fresh.llm.chat("good"), name="memory-extract:room")
            assert stale.cancel_plugin() == 0
            await asyncio.wait_for(hub.llm._bg_q.join(), 1)
            assert calls == ["good"] and callbacks == []
        finally:
            await hub.llm.shutdown()

    asyncio.run(run())


def test_s07_accepted_jobs_release_once_on_dispose_without_blocking_new_handle():
    async def run():
        hub = DynamicsHub()
        hub.llm = LLMGateway(bg_per_plugin_limit=1)
        old = hub.register_extension("same", "1")
        stale = old.llm
        started = asyncio.Event()
        runs, drops = [], []

        async def blocked():
            started.set()
            await asyncio.Event().wait()

        async def fresh():
            runs.append("fresh")

        def release():
            drops.append(stale.submit_background(fresh))

        try:
            assert stale.submit_background(blocked, on_drop=release)
            await asyncio.wait_for(started.wait(), 1)
            active = hub.register_extension("same", "2")
            assert active.llm.submit_background(fresh)
            await asyncio.wait_for(hub.llm._bg_q.join(), 1)
            assert drops == [False] and runs == ["fresh"]
            assert not hub.llm._bg_owner_counts and not hub.llm._bg_inflight
        finally:
            await hub.llm.shutdown()

    asyncio.run(run())


def test_s07_scoped_job_cannot_escape_disposal_by_overriding_attribution():
    async def run():
        hub = DynamicsHub()
        old = hub.register_extension("own", "1")
        calls, drops = [], []

        async def job():
            calls.append(True)

        try:
            assert old.llm.submit_background(job, plugin_id="alias", on_drop=lambda: drops.append(True))
            hub.register_extension("own", "2")
            await asyncio.wait_for(hub.llm._bg_q.join(), 1)
            assert not calls and drops == [True]
        finally:
            await hub.llm.shutdown()

    asyncio.run(run())


def test_s07_scoped_foreground_waiter_rechecks_owner_after_semaphore():
    async def run():
        hub = DynamicsHub()
        hub.llm = LLMGateway(concurrency_limit=1)
        stale = hub.register_extension("own", "1").llm
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def backend(prompt, **kwargs):
            calls.append(prompt)
            started.set()
            await release.wait()
            return "ok"

        hub.llm.bind_chat(backend)
        busy = asyncio.create_task(hub.llm.chat("first"))
        await asyncio.wait_for(started.wait(), 1)
        pending = asyncio.create_task(stale.chat("stale"))
        await asyncio.sleep(0)
        current = hub.register_extension("own", "2")
        release.set()
        await busy
        with pytest.raises(RuntimeError, match="disposed"):
            await pending
        assert await current.llm.chat("good") == "ok"
        assert calls == ["first", "good"]

    asyncio.run(run())
