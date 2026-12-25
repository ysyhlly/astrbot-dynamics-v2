"""Reply-turn ownership, scoped cancellation and I/O accounting."""

import asyncio
from contextvars import Context

import pytest

from chat_dynamics.sdk import DynamicsHub, IORunner, TurnStagingRegistry, reset_hub, turn_staging_status


def test_s05_delayed_tool_cannot_write_to_closed_or_replacement_turn():
    async def run():
        hub = DynamicsHub()
        handle = hub.register_extension("pictures", "1")
        finish = asyncio.Event()
        attachment = {"file_path": "picture", "sticker_id": "late"}

        async def tool():
            await finish.wait()
            assert not handle.has_active_turn("room")
            assert not handle.stage_turn_attachment("room", attachment)
            assert not old.add_attachment(attachment)
            assert handle.turn_staging_status("room") == "expired"

        assert not handle.has_active_turn("room")
        with hub.open_turn_staging("room", {}) as old:
            assert handle.has_active_turn()
            task = asyncio.create_task(tool())
        with hub.open_turn_staging("room", {}) as new:
            finish.set()
            await asyncio.wait_for(task, 1)
            assert not old.attachments and not old.ctx_extra
            assert not new.attachments and not new.ctx_extra
            assert handle.turn_staging_status("room") == "active"
            assert handle.stage_turn_attachment("room", {"file_path": "fresh"})
            assert new.attachments == [{"file_path": "fresh"}]
        assert handle.turn_staging_status("room") == "inactive"

    asyncio.run(run())


def test_s05_foreign_registry_clear_and_umo_mismatch_fail_closed():
    first, second = TurnStagingRegistry(), TurnStagingRegistry()
    with first.open("outer") as outer, first.open("room") as turn:
        assert first.resolve("outer") is None
        assert second.resolve("room") is None
        with second.open("room") as other:
            assert second.resolve("room") is other
            assert first.resolve("room") is None
        assert first.resolve("room") is turn
        first.clear()
        assert first.resolve() is None
        assert not turn.add_attachment({"url": "late"})
        assert not outer.add_attachment({"url": "late"})
    with first.open("") as no_umo:
        assert first.resolve() is no_umo
        assert Context().run(first.resolve) is None
        first.clear()
        assert first.resolve() is None


def test_s05_hub_reset_revokes_direct_and_inherited_bindings():
    hub = reset_hub()
    with hub.open_turn_staging("room") as state:
        assert turn_staging_status("room") == "active"
        hub.reset()
        assert turn_staging_status("room") == "expired"
        assert not state.add_attachment({"file_path": "stale"})
        assert not hub.stage_turn_attachment("room", {"file_path": "stale"})
        with hub.open_turn_staging("room") as current:
            assert turn_staging_status("room") == "active"
            assert hub.stage_turn_attachment("room", {"file_path": "live"})
            assert current.attachments == [{"file_path": "live"}]
        assert turn_staging_status("room") == "expired"
    assert turn_staging_status("room") == "inactive"


@pytest.mark.parametrize("model_queue", [True, False])
def test_s05_each_queued_job_uses_its_own_turn_even_on_reused_worker(model_queue):
    async def run():
        hub = DynamicsHub()
        hub.io = IORunner(workers=1)
        handle = hub.register_extension("tools", "1")
        submit = handle.llm.submit_background if model_queue else handle.submit_io
        started, release = asyncio.Event(), asyncio.Event()
        outcomes = []

        async def occupy():
            started.set()
            await release.wait()

        async def stage(label):
            status = handle.turn_staging_status("room")
            accepted = handle.stage_turn_attachment("room", {"file_path": label})
            outcomes.append((status, accepted))

        try:
            assert submit(occupy)  # The long-lived queue worker starts outside any turn.
            await asyncio.wait_for(started.wait(), 1)
            with hub.open_turn_staging("room") as old:
                assert submit(lambda: stage("old"))
            with hub.open_turn_staging("room") as current:
                assert submit(lambda: stage("current"))
                release.set()
                queue = hub.llm._bg_q if model_queue else hub.io._q
                await asyncio.wait_for(queue.join(), 2)
                assert outcomes == [("expired", False), ("active", True)]
                assert not old.attachments
                assert current.attachments == [{"file_path": "current"}]
        finally:
            await hub.io.shutdown()
            await hub.llm.shutdown()

    asyncio.run(run())


def test_s06_nested_equal_turns_removed_by_identity():
    registry = TurnStagingRegistry()
    isolated = Context()
    with registry.open("room") as outer:
        with registry.open("room") as inner:
            assert registry.resolve() is inner
            assert isolated.run(registry.resolve, "room") is inner
        assert registry.resolve("room") is outer
        assert isolated.run(registry.resolve, "room") is outer
    assert isolated.run(registry.resolve, "room") is None


def test_s06_concurrent_same_room_turns_allow_out_of_order_exit():
    async def run():
        registry = TurnStagingRegistry()
        opened = []
        releases = [asyncio.Event(), asyncio.Event()]

        async def live(index):
            with registry.open("room") as state:
                opened.append(state)
                await releases[index].wait()
                assert registry.resolve("room") is state

        first = asyncio.create_task(live(0))
        await asyncio.sleep(0)
        second = asyncio.create_task(live(1))
        await asyncio.sleep(0)
        releases[0].set()
        await first
        assert registry.resolve("room") is opened[1]
        releases[1].set()
        await second
        assert registry.resolve("room") is None

    asyncio.run(run())


def test_s14_retained_io_jobs_keep_order_and_balance_join():
    async def run():
        io = IORunner(workers=1)
        ran, dropped = [], []

        async def job(index):
            ran.append(index)

        try:
            for index, owner in enumerate(("b", "a", "b", "a", "c")):
                assert io.submit(lambda i=index: job(i), plugin_id=owner, on_drop=lambda i=index: dropped.append(i))
            assert io.cancel_plugin("a") == 2
            assert io.cancel_plugin("a") == 0
            assert io.cancel_plugin("c") == 1
            await asyncio.wait_for(io._q.join(), 1)
            assert ran == [0, 2] and dropped == [1, 3, 4]
            assert not io._owner_counts and not io._inflight
            assert io.stats()["inflight"] == io.stats()["pending"] == 0
        finally:
            await io.shutdown()

    asyncio.run(run())


def test_s15_sync_factory_error_does_not_leak_running_count_or_owner():
    async def run():
        io = IORunner(workers=1, per_plugin_limit=1)

        drops = []

        def fail():
            raise RuntimeError("gone")

        async def success():
            assert io.stats()["inflight"] == 1

        try:
            assert io.submit(fail, plugin_id="a", on_drop=lambda: drops.append("cleanup"))
            await asyncio.wait_for(io._q.join(), 1)
            assert io.stats()["errors"] == 1 and io.stats()["inflight"] == 0
            assert drops == ["cleanup"]
            assert io.submit(success, plugin_id="a")
            await asyncio.wait_for(io._q.join(), 1)
            assert io.stats()["completed"] == 1 and io.stats()["inflight"] == 0
            assert not io._owner_counts and not io._inflight
        finally:
            await io.shutdown()

    asyncio.run(run())


def test_s14_on_drop_resubmission_cannot_take_space_from_retained_jobs():
    async def run():
        io = IORunner(workers=1, max_queue=4)
        calls, accepted = [], []

        async def job(name):
            calls.append(name)

        def on_drop():
            for item in ("new1", "new2"):
                accepted.append(io.submit(lambda name=item: job(name), plugin_id="c"))

        try:
            for item in ("1", "2", "3"):
                assert io.submit(lambda name=item: job(name), plugin_id="b")
            assert io.submit(lambda: job("dropped"), plugin_id="a", on_drop=on_drop)
            assert io.cancel_plugin("a") == 1
            await asyncio.wait_for(io._q.join(), 1)
            assert accepted == [True, False]
            assert calls == ["1", "2", "3", "new1"]
            assert not io._owner_counts
        finally:
            await io.shutdown()

    asyncio.run(run())
