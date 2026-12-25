"""Exercise the boundary between disposing a handle and starting a snapshotted hook."""

import asyncio
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.sdk.bus import EventBus


@pytest.mark.parametrize("middleware", [False, True])
@pytest.mark.parametrize("unregister", ["dispose", "replace", "unsubscribe"])
@pytest.mark.parametrize("sync", [False, True])
def test_waiting_listener_never_uses_closed_instance(middleware, unregister, sync):
    async def scenario():
        hub = DynamicsHub()
        owner = hub.register_extension("memory", "1")
        seen = []
        listener = "before_reply_context" if middleware else "on_idle_tick"
        subscribe = owner.use if middleware else owner.on
        register = hub.bus.use if middleware else hub.bus.subscribe
        run = hub.bus.run_middleware if middleware else hub.bus.emit

        def record(_):
            seen.append("old")

        async def old(arg):
            record(arg)

        async def new(_):
            seen.append("new")

        async def retire(_):
            if unregister == "dispose":
                owner.dispose()
            elif unregister == "replace":
                replacement = hub.register_extension("memory", "2")
                (replacement.use if middleware else replacement.on)(listener, new)
            else:
                unsubscribe()
                unsubscribe()
            remove_retire()

        remove_retire = register(listener, "core", retire, priority=1)
        unsubscribe = subscribe(listener, record if sync else old, priority=2)
        obj = SimpleNamespace(system_blocks=[])
        await run(listener, obj)
        assert seen == []
        await run(listener, obj)
        assert seen == (["new"] if unregister == "replace" else [])
        await hub.llm.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("middleware", [False, True])
def test_removing_a_running_handler_keeps_started_work(middleware):
    async def scenario():
        bus = EventBus()
        begin = asyncio.Event()
        release = asyncio.Event()
        seen = []

        async def running(_):
            begin.set()
            await release.wait()
            seen.append("complete")

        async def current(_):
            seen.append("survives")

        key = "before_reply_context" if middleware else "on_idle_tick"
        attach = bus.use if middleware else bus.subscribe
        run = bus.run_middleware if middleware else bus.emit
        attach(key, "old", running)
        attach(key, "other", current)
        item = SimpleNamespace(system_blocks=[])
        task = asyncio.create_task(run(key, item, concurrent=True))
        await asyncio.wait_for(begin.wait(), 2)
        bus.remove_plugin("old")
        release.set()
        await task
        await run(key, item, concurrent=True)
        assert seen.count("complete") == 1
        assert seen.count("survives") == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("middleware", [False, True])
def test_unloaded_while_still_waiting_on_sync_executor(monkeypatch, middleware):
    from chat_dynamics.sdk import callbacks

    async def scenario():
        bus = EventBus()
        seen = []
        queued = asyncio.Event()
        go = asyncio.Event()
        original = callbacks._EXTENSIONS.run

        async def paused_run(fn, deadline):
            queued.set()
            await go.wait()
            return await original(fn, deadline)

        monkeypatch.setattr(callbacks._EXTENSIONS, "run", paused_run)
        key = "before_reply_context" if middleware else "on_idle_tick"
        register = bus.use if middleware else bus.subscribe
        run = bus.run_middleware if middleware else bus.emit
        register(key, "old", lambda _: seen.append("retired"))
        task = asyncio.create_task(run(key, SimpleNamespace(system_blocks=[]), concurrent=True))
        await asyncio.wait_for(queued.wait(), 2)
        bus.remove_plugin("old")
        go.set()
        await task
        assert not seen

    asyncio.run(scenario())
