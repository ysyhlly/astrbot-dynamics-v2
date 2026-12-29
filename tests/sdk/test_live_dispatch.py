"""Regression tests for dispatches which wait across a reload or a live capacity change."""
import asyncio

import pytest

from chat_dynamics.sdk import BUILTIN_PROVIDER_ID, DynamicsHub, LLMGateway, callbacks
from chat_dynamics.sdk.gateway_capacity import GatewayCapacity


@pytest.mark.parametrize("route", ["single", "multi", "adapter"])
def test_slot_rechecks_registration_inside_worker(monkeypatch, route):
    async def run():
        hub = DynamicsHub()
        old = hub.register_extension("custom", "1")
        name = "world.horizon_source" if route == "multi" else "memory.retriever"
        calls = []
        old.register_slot(name, "custom", lambda: calls.append("old"))
        if route != "multi":
            owner = hub.register_extension("dynamics_memory", "1")
            owner.register_slot(name, BUILTIN_PROVIDER_ID, lambda: "fallback")
        hub.slots.set_active(name, ["custom"] if route == "multi" else "custom")
        original = callbacks._EXTENSIONS.run

        async def reload_then_enter(fn, deadline):
            fresh = hub.register_extension("custom", "2")
            fresh.register_slot(name, "custom", lambda: "new")
            return await original(fn, deadline)

        monkeypatch.setattr(callbacks._EXTENSIONS, "run", reload_then_enter)
        if route == "multi":
            assert await hub.slots.invoke_all(name) == {}
        elif route == "adapter":
            selected = hub.slots.get_active_candidates(name)[0]
            with pytest.raises(LookupError, match="unloaded"):
                await hub.slots.invoke_selected(selected, lambda handler: handler())
        else:
            assert await hub.slots.invoke(name) == "fallback"
        assert not calls
        monkeypatch.setattr(callbacks._EXTENSIONS, "run", original)
        if route == "multi":
            assert await hub.slots.invoke_all(name) == {"custom": "new"}
        else:
            assert await hub.slots.invoke(name) == "new"
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["chat", "embed", "rerank"])
def test_queued_backend_invalidated_even_if_same_callable_rebound(kind):
    async def run():
        gateway = LLMGateway(concurrency_limit=1)
        entered = asyncio.Event()
        release = asyncio.Event()
        called = []

        async def backend(arg, **kwargs):
            called.append(arg)
            entered.set()
            await release.wait()
            return arg

        bind = getattr(gateway, "bind_" + kind)
        bind(backend)
        first = asyncio.create_task(gateway._run(kind, 2, "running"))
        await asyncio.wait_for(entered.wait(), 1)
        queued = asyncio.create_task(gateway._run(kind, 2, "waiting"))
        await asyncio.sleep(0)
        gateway.unbind_all()
        bind(backend)
        release.set()
        assert await first == "running"
        with pytest.raises(RuntimeError, match="changed"):
            await queued
        assert await gateway._run(kind, 2, "new") == "new"
        assert called == ["running", "new"]
    asyncio.run(run())


def test_live_limit_tracks_old_calls_and_cancelled_waiters():
    async def run():
        gateway = LLMGateway(concurrency_limit=2)
        hold = [asyncio.Event() for _ in range(4)]
        started = [asyncio.Event() for _ in hold]

        async def backend(prompt, **kwargs):
            index = int(prompt)
            started[index].set()
            await hold[index].wait()
            return prompt

        gateway.bind_chat(backend)
        jobs = [asyncio.create_task(gateway.chat(str(i))) for i in range(2)]
        await asyncio.wait_for(started[1].wait(), 1)
        gateway.configure(concurrency_limit=1)
        jobs.extend(asyncio.create_task(gateway.chat(str(i))) for i in (2, 3))
        await asyncio.sleep(0)
        hold[1].set()
        await jobs[1]
        assert not started[2].is_set()
        gateway.configure(concurrency_limit=2)
        await asyncio.wait_for(started[2].wait(), 1)
        assert not started[3].is_set()
        for event in hold:
            event.set()
        assert await asyncio.gather(*jobs) == ["0", "1", "2", "3"]
        capacity = GatewayCapacity(1)
        await capacity.acquire()
        waiter = asyncio.create_task(capacity.acquire())
        await asyncio.sleep(0)
        capacity.release()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        async with capacity:
            assert capacity.active == 1
    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("concurrent", [True, False])
def test_middleware_timeout_log_keeps_error_class_and_duration(caplog, concurrent):
    hub = DynamicsHub()

    async def fail(_):
        raise asyncio.TimeoutError()

    hub.bus.use("before_decision_context", "example", fail)
    timed_out = []
    asyncio.run(hub.bus.run_middleware("before_decision_context", {}, concurrent=concurrent, timed_out_plugins=timed_out))
    assert timed_out == ["example"]
    assert "TimeoutError" in caplog.text and "elapsed_ms=" in caplog.text
