"""Concurrent outreach with the real scheduler, budget, pacer and SQLite store."""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.services.autonomy_gate import _hourly_quota_left
from chat_dynamics.services.platform_send import DeliveryUncertain
from chat_dynamics.store import CoreSessionStore

ROOM = "qq:GroupMessage:101"


@pytest.mark.parametrize("attachment", [False, True])
def test_cancel_after_dispatch_keeps_one_unconfirmed_slot_across_restart(tmp_path, attachment):
    async def run():
        entered = asyncio.Event()
        calls = []

        async def send(*args):
            calls.append(args)
            entered.set()
            await asyncio.Event().wait()

        async with scheduler_at(tmp_path, send) as scheduler:
            task = asyncio.create_task(scheduler.send_proactive_outreach(
                umo=ROOM, text="" if attachment else "在途",
                attachments=[{"type": "image", "url": "https://example.test/a.png"}] if attachment else [],
            ))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not scheduler._outreach_timestamps.get(ROOM)
            assert not _hourly_quota_left(scheduler, ROOM, time.time())

        async with scheduler_at(tmp_path, send) as scheduler:
            assert not _hourly_quota_left(scheduler, ROOM, time.time())
            assert _hourly_quota_left(scheduler, ROOM, time.time() + 3601)
            assert (await scheduler.send_proactive_outreach(umo=ROOM, text="新消息"))["reason"] == "hourly_quota_exceeded"
            assert len(calls) == 1

    asyncio.run(run())


@asynccontextmanager
async def scheduler_at(path: Path, sender: Any):
    reset_hub()
    handle = register_extension("chat_dynamics", "2.0.0", official=True)
    store = CoreSessionStore(path / "core.db")
    store.init()
    scheduler = CoreDialogueScheduler(
        handle=handle, store=store, segment_sender=sender, sleep_fn=lambda _: asyncio.sleep(0),
        config=CoreConfig(enable=True, takeover_groups=["101", "102"], max_concurrent_agents=8),
    )
    scheduler.runtime_tuning.update(proactive_quota_enabled=True, proactive_quota_per_hour=1)
    try:
        yield scheduler
    finally:
        await scheduler.close()
        store.close()
        reset_hub()


def test_parallel_reservation_restart_window_and_disabled(tmp_path: Path) -> None:
    async def run():
        entered, allow = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(umo, *_):
            calls.append(umo)
            if umo == ROOM:
                entered.set()
                await allow.wait()

        async with scheduler_at(tmp_path, send) as scheduler:
            dispatch = scheduler.send_proactive_outreach
            tasks = [asyncio.create_task(dispatch(umo=ROOM, text="你好")) for _ in range(12)]
            await asyncio.wait_for(entered.wait(), 2)
            assert not _hourly_quota_left(scheduler, ROOM, time.time())
            other = await asyncio.wait_for(dispatch(umo="qq:GroupMessage:102", text="早安"), 2)
            assert other["sent"]
            allow.set()
            results = await asyncio.gather(*tasks)
            assert sum(r["sent"] for r in results) == 1
            assert sum(r["reason"] == "hourly_quota_exceeded" for r in results) == 11
            assert calls.count(ROOM) == 1
            stamp, = scheduler._outreach_timestamps[ROOM]

        async with scheduler_at(tmp_path, send) as scheduler:
            assert not _hourly_quota_left(scheduler, ROOM, stamp + 3599)
            assert _hourly_quota_left(scheduler, ROOM, stamp + 3600)
            dispatch = scheduler.send_proactive_outreach
            assert (await dispatch(umo=ROOM, text="重启"))["reason"] == "hourly_quota_exceeded"
            scheduler.runtime_tuning["proactive_quota_enabled"] = False
            assert _hourly_quota_left(scheduler, ROOM, time.time())
            results = await asyncio.gather(*(dispatch(umo=ROOM, text="已关闭") for _ in range(3)))
            assert all(r["sent"] for r in results)
            assert calls.count(ROOM) == 4
            assert ROOM not in scheduler._outreach_timestamps

    asyncio.run(run())


def test_cancel_reject_and_own_recheck(tmp_path: Path) -> None:
    async def run():
        entered = asyncio.Event()
        outcomes = iter([False, True])

        async def send(*_):
            return next(outcomes)

        async with scheduler_at(tmp_path, send) as scheduler:
            async def wait():
                entered.set()
                await asyncio.Event().wait()

            async def check():
                return _hourly_quota_left(scheduler, ROOM, time.time())

            dispatch = scheduler.send_proactive_outreach
            pending = asyncio.create_task(dispatch(umo=ROOM, text="撤销", before_segment=wait))
            await asyncio.wait_for(entered.wait(), 2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert await check()
            failed = await dispatch(umo=ROOM, text="拒收")
            assert not failed["sent"] and await check()
            result = await dispatch(umo=ROOM, text="重试", before_segment=check)
            assert result["sent"] and not await check()

    asyncio.run(run())


def test_confirmed_first_bubble_survives_cancellation(tmp_path: Path) -> None:
    async def run():
        second = asyncio.Event()
        calls = []

        async def send(*_):
            calls.append(True)

        async with scheduler_at(tmp_path, send) as scheduler:
            async def check():
                assert _hourly_quota_left(scheduler, ROOM, time.time())
                if calls:
                    second.set()
                    await asyncio.Event().wait()
                return True

            task = asyncio.create_task(scheduler.send_proactive_outreach(
                umo=ROOM, text="第一段", before_segment=check,
                attachments=[{"type": "image", "url": "https://example.com/photo.png"}],
            ))
            await asyncio.wait_for(second.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(calls) == 1
            assert len(scheduler._outreach_timestamps[ROOM]) == 1
            assert not _hourly_quota_left(scheduler, ROOM, time.time())

    asyncio.run(run())


def test_uncertain_first_bubble_propagates_without_attachment_or_charge(tmp_path: Path) -> None:
    async def run():
        calls = []

        async def send(*args):
            calls.append(args)
            raise DeliveryUncertain("lost receipt")

        async with scheduler_at(tmp_path, send) as scheduler:
            with pytest.raises(DeliveryUncertain):
                await scheduler.send_proactive_outreach(
                    umo=ROOM, text="第一段",
                    attachments=[{"type": "image", "url": "https://example.com/photo.png"}],
                )
            assert len(calls) == 1
            assert not _hourly_quota_left(scheduler, ROOM, time.time())
            assert not scheduler._outreach_timestamps.get(ROOM)
            assert _hourly_quota_left(scheduler, ROOM, time.time() + 3601)
            result = await scheduler.send_proactive_outreach(umo=ROOM, text="另一条")
            assert result["reason"] == "hourly_quota_exceeded" and len(calls) == 1

    asyncio.run(run())
