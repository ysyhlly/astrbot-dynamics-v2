"""Extension lifetime, fail-open hooks and strategy isolation."""

import asyncio
import threading
import time
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, EventBus, ReplyContext, ReplyDraft, SlotRegistry
from chat_dynamics.sdk import callbacks as callback_module
from chat_dynamics.services.scheduler import CoreDialogueScheduler

SINGLE = "chat.decider"
MULTI = "world.horizon_source"
STAGE = "before_reply_context"


@pytest.mark.parametrize("failure", ["exception", "timeout", "suppressed_cancel"])
@pytest.mark.parametrize("with_neighbors", [True, False])
def test_s08_failed_hook_never_commits_partial_blocks(failure, with_neighbors):
    async def run():
        bus = EventBus(default_timeout=0.05)
        ctx = ReplyContext("room", "group", "persona", "test", system_blocks=["base"])
        timeouts, timings = [], {}

        async def bad(arg):
            arg.system_blocks += ["pending"]
            arg.add_block("partial", "sensitive")
            if failure == "exception":
                raise ValueError("synthetic")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if failure == "suppressed_cancel":
                    return arg
                raise

        async def first(arg):
            await asyncio.sleep(0)
            arg.add_block("first", "ok")
            return arg

        bus.use(STAGE, "bad", bad, priority=2)
        if with_neighbors:
            bus.use(STAGE, "last", lambda arg: arg.system_blocks.append("last"), priority=3)
            bus.use(STAGE, "first", first, priority=1)
        result = await bus.run_middleware(
            STAGE, ctx, concurrent=True, hook_timings=timings, timed_out_plugins=timeouts,
        )
        assert result is ctx
        assert ctx.system_blocks == (["base", "[first]\nok", "last"] if with_neighbors else ["base"])
        assert timeouts == ([] if failure == "exception" else ["bad"])
        assert "bad" in timings

    asyncio.run(run())


def test_s10_sync_strategy_timeout_yields_loop_and_preserves_fallback():
    # The loop must be able to dispatch the heartbeat during the blocking call.
    async def run():
        slots = SlotRegistry(max_failures=1)
        loop = asyncio.get_running_loop()
        entered, release, done = asyncio.Event(), threading.Event(), threading.Event()
        heartbeat = []
        context = ContextVar("scope", default="missing")
        context.set("current")

        def blocked():
            loop.call_soon_threadsafe(entered.set)
            release.wait(0.5)
            done.set()
            return "late"

        async def tick():
            await entered.wait()
            heartbeat.append(not done.is_set())

        slots.register(SINGLE, "builtin", "chat_dynamics", lambda: context.get())
        slots.register(SINGLE, "ext", "plugin", blocked)
        slots.set_active(SINGLE, "ext")
        watcher = asyncio.create_task(tick())
        try:
            assert await slots.invoke(SINGLE, timeout=0.04) == "current"
            assert not done.is_set()
            assert slots.is_circuit_open(SINGLE, "ext")
            await asyncio.wait_for(watcher, 1)
            assert heartbeat == [True]
        finally:
            release.set()
        assert await asyncio.to_thread(done.wait, 1)
        assert await slots.invoke(SINGLE) == "current"
        assert slots.is_circuit_open(SINGLE, "ext")

    asyncio.run(run())


def test_s10_hooks_and_sync_awaitable_factory_obey_one_deadline():
    async def run():
        bus = EventBus(default_timeout=0.03)
        release, finished = threading.Event(), threading.Event()
        late, dispatched = [], []

        def slow(ctx):
            release.wait(0.5)
            ctx.system_blocks.append("late")
            finished.set()

        async def success(ctx):
            dispatched.append("done")
            ctx.add_block("fast", "ok")

        bus.use(STAGE, "slow", slow)
        bus.use(STAGE, "factory", lambda ctx: success(ctx))
        ctx = ReplyContext("room", "group", "persona", "test")
        try:
            await bus.run_middleware(STAGE, ctx, concurrent=True, timed_out_plugins=late)
            assert late == ["slow"] and not finished.is_set()
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 1)
        assert dispatched == ["done"] and ctx.system_blocks == ["[fast]\nok"]

    asyncio.run(run())


@pytest.mark.parametrize("stage", [STAGE, "after_reply_draft"])
def test_s10_sync_sequential_timeout_cannot_overwrite_a_later_hook(stage):
    async def run():
        release, finished = threading.Event(), threading.Event()
        bus = EventBus(default_timeout=0.04)
        ctx = ReplyContext("room", "group", "p", "test") if stage == STAGE else ReplyDraft("room", "group", "p", "ok")

        def slow(item):
            release.wait(1)
            if stage == STAGE:
                item.add_block("invalid", "too late")
                item.extra["wrong"] = True
            else:
                item.text = "stale"
                item.attachments[0]["file_path"] = "replaced"
                item.attachments.append({"file_path": "stale"})
            finished.set()

        def good(item):
            if stage == STAGE:
                item.add_block("valid", "ready")
                item.extra["valid"] = True
            else:
                item.text = "good"
            return item

        bus.use(stage, "slow", slow)
        bus.use(stage, "good", good)
        if stage == "after_reply_draft":
            ctx.attachments.append({"file_path": "original"})
        late = []
        try:
            out = await bus.run_middleware(stage, ctx, timed_out_plugins=late)
            assert out is ctx and late == ["slow"]
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 1)
        if stage == STAGE:
            assert ctx.system_blocks == ["[valid]\nready"] and ctx.extra == {"valid": True}
        else:
            assert ctx.text == "good" and ctx.attachments == [{"file_path": "original"}]

    asyncio.run(run())


def test_s10_saturated_workers_stay_bounded_and_skip_cancelled_queue(monkeypatch):
    async def run():
        # Use a private pool so this test is independent of previous SDK calls.
        pool = callback_module._SyncCalls(1)
        monkeypatch.setattr(callback_module, "_EXTENSIONS", pool)
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        calls = []

        def slow():
            calls.append("slow")
            loop.call_soon_threadsafe(started.set)
            release.wait(1)
            return "late"

        def queued():
            calls.append("expired")

        slots = SlotRegistry()
        slots.register(SINGLE, "builtin", "chat_dynamics", lambda: "safe")
        slots.register(SINGLE, "slow", "ext", slow)
        slots.set_active(SINGLE, "slow")
        try:
            first = asyncio.create_task(slots.invoke(SINGLE, timeout=0.05))
            await asyncio.wait_for(started.wait(), 1)
            tasks = [asyncio.create_task(pool.run(queued, time.monotonic() + 2)) for _ in range(3)]
            await asyncio.sleep(0)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with pytest.raises(asyncio.TimeoutError, match="queue is full"):
                await pool.run(queued, time.monotonic() + 2)
            assert await first == "safe"
        finally:
            release.set()
            await asyncio.to_thread(pool._pool.shutdown)
        assert calls == ["slow"]

    asyncio.run(run())


def test_s10_sync_success_can_edit_draft_attachment_and_metadata():
    bus = EventBus()
    draft = ReplyDraft("room", "group", "p", "text", attachments=[{"file_path": "before"}])

    def update(item):
        item.attachments[0]["file_path"] = "after"
        item.metadata["reviewed"] = True

    bus.use("after_reply_draft", "sync", update)
    assert asyncio.run(bus.run_middleware("after_reply_draft", draft)) is draft
    assert draft.attachments == [{"file_path": "after"}] and draft.metadata == {"reviewed": True}


def test_s08_decision_hooks_merge_only_completed_context_blocks():
    async def run():
        bus = EventBus()
        decision = SimpleNamespace(context_blocks={"base": "keep"}, extra={})

        async def failed(ctx):
            ctx.context_blocks["partial"] = True
            raise ValueError("rejected")

        async def first(ctx):
            await asyncio.sleep(0)
            ctx.context_blocks["first"] = 1
            ctx.context_blocks["priority"] = "first"
            return ctx

        def last(ctx):
            ctx.context_blocks["priority"] = "last"
            ctx.context_blocks["last"] = 2
            ctx.extra["ok"] = True

        bus.use("before_decision_context", "one", first, priority=1)
        bus.use("before_decision_context", "two", failed, priority=2)
        bus.use("before_decision_context", "three", last, priority=3)
        out = await bus.run_middleware("before_decision_context", decision, concurrent=True)
        assert out is decision and out.extra["ok"]
        assert out.context_blocks == {"base": "keep", "first": 1, "last": 2, "priority": "last"}

    asyncio.run(run())


def test_s11_rejected_update_preserves_health_active_and_desired_selections():
    slots = SlotRegistry(max_failures=1)
    slots.register(MULTI, "a", "one", lambda: "a")
    slots.register(MULTI, "b", "two", lambda: "b")
    slots.set_active(MULTI, ["b", "a"])
    slots.record_failure(MULTI, "a", "unavailable")
    before = slots.slot_snapshot(MULTI)
    with pytest.raises(KeyError):
        slots.set_active(MULTI, ["a", "a", "missing"])
    assert slots.slot_snapshot(MULTI) == before
    assert slots.is_circuit_open(MULTI, "a")
    slots.register(MULTI, "missing", "three", lambda: "new")
    assert slots.get_active(MULTI) == ["b", "a"]
    slots.set_active(MULTI, ["a", "a", "b"])
    assert slots.get_active(MULTI) == ["a", "b"]
    assert not slots.is_circuit_open(MULTI, "a")


@pytest.mark.parametrize("slot", [SINGLE, MULTI])
@pytest.mark.parametrize("old_failed", [True, False])
def test_s13_late_completion_does_not_change_replacement_health(slot, old_failed):
    async def run():
        hub = DynamicsHub()
        slots = hub.slots = SlotRegistry(max_failures=1)
        entered, release = asyncio.Event(), asyncio.Event()
        old = hub.register_extension("plugin", "1")

        async def outdated():
            entered.set()
            await release.wait()
            if old_failed:
                raise RuntimeError("old")
            return "old"

        if slot == SINGLE:
            slots.register(slot, "builtin", "chat_dynamics", lambda: "fallback")
        old.register_slot(slot, "custom", outdated)
        selection = "custom" if slot == SINGLE else ["custom"]
        slots.set_active(slot, selection)
        invoke = slots.invoke if slot == SINGLE else slots.invoke_all
        task = asyncio.create_task(invoke(slot))
        await asyncio.wait_for(entered.wait(), 1)
        old.dispose()
        new = hub.register_extension("plugin", "2")
        new.register_slot(slot, "custom", lambda: "current")
        if not old_failed:
            slots.record_failure(slot, "custom", "new failure")
        expected = slots.slot_snapshot(slot)
        release.set()
        await asyncio.wait_for(task, 1)
        assert slots.slot_snapshot(slot) == expected
        assert slots.get_active(slot) == selection
        if old_failed:
            assert await invoke(slot) == ("current" if slot == SINGLE else {"custom": "current"})

    asyncio.run(run())


@pytest.mark.parametrize("slot", [SINGLE, MULTI])
def test_s13_manual_candidate_reporting_after_reload_is_isolated(slot):
    async def run():
        hub = DynamicsHub()
        slots = hub.slots = SlotRegistry(max_failures=1)
        entered, release = asyncio.Event(), asyncio.Event()

        async def old_handler():
            entered.set()
            await release.wait()
            raise RuntimeError("stale")

        async def manual():
            if slot == SINGLE:
                return await CoreDialogueScheduler._invoke_slot(
                    SimpleNamespace(hub=hub), slot, lambda handler: handler(), str, lambda: "fallback",
                )
            # Multi-method adapters select a candidate and report by ID in
            # the same task, including across an await in a source poll.
            (candidate,) = slots.get_active_candidates(slot)
            try:
                await candidate.handler()
            except RuntimeError as exc:
                slots.record_failure(slot, candidate.provider_id, exc)
            return "fallback"

        slots.register(slot, "p", "plugin", old_handler)
        slots.set_active(slot, "p" if slot == SINGLE else ["p"])
        task = asyncio.create_task(manual())
        await asyncio.wait_for(entered.wait(), 1)
        slots.remove_plugin("plugin")
        slots.register(slot, "p", "plugin", lambda: "new")
        expected = slots.slot_snapshot(slot)
        release.set()
        assert await task == "fallback"
        assert slots.slot_snapshot(slot) == expected
        (current,) = slots.get_active_candidates(slot)
        slots.record_failure(slot, current.provider_id, "real failure")
        assert slots.is_circuit_open(slot, "p")

    asyncio.run(run())
