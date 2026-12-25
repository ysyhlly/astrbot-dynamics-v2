"""Fast observer visibility, bounded ingress and concurrent replay across plugin boundaries."""

import asyncio
import threading

from test_audit_core_lifecycle import ROOM, scene


def test_dispatch_gives_sync_hooks_a_bounded_window_without_cancelling_them(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            entered = threading.Event()
            release = threading.Event()
            finished = []

            def listener(ev):
                entered.set()
                release.wait(3)
                finished.append(ev.message_id)

            s.core.handle.on("on_turn_ingested", listener, priority=50)
            try:
                await asyncio.wait_for(s.enter("question", immediate=False, dispatch_async=True), 0.45)
                assert await asyncio.to_thread(entered.wait, 1)
                assert [e.message_id for e in s.ingested] == ["question"]
                assert finished == []
                await s.enter("question", immediate=False, dispatch_async=True)
                assert s.core._sessions[ROOM].turn_count == 1
            finally:
                release.set()
                await asyncio.gather(*list(s.core._bg_tasks))
            assert finished == ["question"]

    asyncio.run(run())
