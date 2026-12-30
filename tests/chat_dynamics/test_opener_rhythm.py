"""Confirmed autonomous turns share ambient pacing, including partially delivered turns."""

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene
from test_outreach_quota import ROOM, scheduler_at
from test_reading_openers import GOOD, prepare

from chat_dynamics.models import PacedPlan, PacedSegment


@pytest.mark.parametrize("manual", [False, True])
def test_cycle_origin_controls_room_rhythm(tmp_path, manual):
    async def run():
        scene = Scene(tmp_path)
        try:
            budget = scene.sched.room_budget
            budget.record_human_turn(UMO, now=scene.now - 720, count=24)
            await scene.hub.panel.dispatch("POST", "/api/dynamics/world/autonomy/state", body={
                "action": "adjust", "persona_id": PID, "deltas": {"social_drive": 55},
            })
            await scene.svc.step(now=scene.now, force=manual)
            assert len(scene.captured) == 1
            sent = scene.svc.repo.pending_outcomes_for_umo(UMO)[0]["sent_at"]
            now = sent + 1
            _, _, state = budget.compute_homeostatic_adjustment(UMO, now=now)
            assert state["turns_since_bot_reply"] == (24 if manual else 0)
            assert state["ambient_replies_last_min"] == (0 if manual else 1)
            assert budget.check_ambient_allowed(OTHER, now=now) == (True, "")
            assert budget.check_ambient_allowed(UMO, now=now, is_direct=True) == (True, "")
            assert budget.check_ambient_allowed(UMO, now=now, is_ongoing=True) == (True, "")
            if not manual:
                assert state["seconds_since_bot_reply"] == 1
                assert budget.check_ambient_allowed(UMO, now=now) == (False, "ambient_cooldown")
                budget.configure(ambient_cooldown_seconds=0, budget_sensible=1)
                assert budget.check_ambient_allowed(UMO, now=now) == (False, "ambient_rate_limit")
        finally:
            await scene.close()

    asyncio.run(run())


async def dispatch(scheduler, *, reason="autonomy:musing", room=ROOM, before_segment=None, **metadata):
    return await scheduler.send_proactive_outreach(
        umo=room, text="今天天气很好", persona_id=PID, reason=reason, before_segment=before_segment,
        metadata={"autonomy": True, "autonomy_trigger": "scheduled", **metadata},
    )


@pytest.mark.parametrize("cancel", [False, True])
def test_first_bubble_immediate_and_once(tmp_path, cancel):
    async def run():
        second = asyncio.Event()
        release = asyncio.Event()

        async def sender(umo, gid, text, meta):
            if meta["segment_index"] == 1:
                second.set()
                await release.wait()
            return [str(meta["segment_index"] + 1)]

        async with scheduler_at(tmp_path, sender) as scheduler:
            scheduler._invoke_pacer = AsyncMock(return_value=PacedPlan([PacedSegment("今天"), PacedSegment("天气很好")]))
            task = asyncio.create_task(dispatch(scheduler))
            await asyncio.wait_for(second.wait(), 3)
            assert scheduler.room_budget.check_ambient_allowed(ROOM) == (False, "ambient_cooldown")
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                release.set()
                assert (await task)["platform_msg_ids"] == ["1", "2"]
            _, _, state = scheduler.room_budget.compute_homeostatic_adjustment(ROOM)
            assert state["ambient_replies_last_min"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("event", ["reset", "persona", "failed", "cancel", "maintenance", "manual"])
def test_no_rhythm_change_for_unconfirmed_stale_or_non_autonomous(tmp_path, event):
    async def run():
        async def sender(*_):
            if event == "reset":
                await scheduler.reset_session(ROOM)
            if event == "persona":
                scheduler._sessions[ROOM].persona_id = "switched"
            if event == "cancel":
                raise asyncio.CancelledError
            return event != "failed"

        async with scheduler_at(tmp_path, sender) as scheduler:
            record = scheduler.room_budget.record_bot_reply = Mock()
            if event == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await dispatch(scheduler)
            elif event in {"manual", "maintenance"}:
                reason = "group_affairs" if event == "maintenance" else "manual_outreach"
                assert (await scheduler.send_proactive_outreach(umo=ROOM, text="测试", reason=reason))["sent"]
            else:
                result = await dispatch(scheduler)
                if event == "failed":
                    assert not result["sent"]
                else:
                    assert result["stale_receipt"]
            record.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["postscript", "followup"])
def test_continuation_only_resets_silence(tmp_path, kind):
    async def run():
        async with scheduler_at(tmp_path, AsyncMock(return_value=True)) as scheduler:
            budget = scheduler.room_budget
            budget.record_human_turn(ROOM, now=time.time() - 720, count=24)
            extra = {"postscript": True, "autonomy_trigger": "postscript"} if kind == "postscript" else {"followup_cue_id": 7}
            result = await dispatch(scheduler, reason="autonomy:" + kind, **extra)
            assert result["sent"]
            _, _, state = budget.compute_homeostatic_adjustment(ROOM, now=result["sent_at"] + 1)
            assert state["turns_since_bot_reply"] == state["ambient_replies_last_min"] == 0
            assert state["seconds_since_bot_reply"] == 1

    asyncio.run(run())


def test_rhythm_error_does_not_lose_receipt(tmp_path):
    async def run():
        async with scheduler_at(tmp_path, AsyncMock(return_value=["confirmed"])) as scheduler:
            scheduler.room_budget.record_bot_reply = Mock(side_effect=ValueError)
            result = await dispatch(scheduler)
            assert result["sent"] and result["platform_msg_ids"] == ["confirmed"]
            assert scheduler._outreach_timestamps[ROOM] == [result["sent_at"]]
            scheduler.room_budget.record_bot_reply.assert_called_once()

    asyncio.run(run())


def test_legacy_autonomous_opener_and_disabled_hourly_quota(tmp_path):
    async def run():
        async with scheduler_at(tmp_path, AsyncMock(return_value=True)) as scheduler:
            scheduler.runtime_tuning["proactive_quota_enabled"] = False
            result = await scheduler.send_proactive_outreach(
                umo=ROOM, text="今天的阳光很好", reason="autonomy:discussion", metadata={"autonomy": True},
            )
            assert result["sent"]
            assert scheduler.room_budget.check_ambient_allowed(ROOM) == (False, "ambient_cooldown")

    asyncio.run(run())


@pytest.mark.parametrize("mode,reason", [
    ("ghost", "ghost_mode"), ("zero", "ambient_rate_limit"), ("recent", "ambient_cooldown"),
])
def test_scheduled_opener_rechecks_room_after_await_and_releases_hourly_slot(tmp_path, mode, reason):
    async def run():
        sender = AsyncMock(return_value=True)
        async with scheduler_at(tmp_path, sender) as scheduler:
            budget = scheduler.room_budget

            async def update():
                await asyncio.sleep(0)
                if mode == "ghost":
                    scheduler.store.set_kv("group_profiles", {"101": {"presence_knob": "ghost"}})
                elif mode == "zero":
                    budget.configure(budget_sensible=0)
                else:
                    budget.record_bot_reply(ROOM, now=time.time() - 1, is_ambient=True)
                return True

            result = await dispatch(scheduler, before_segment=update)
            assert result == {"sent": False, "reason": reason}
            sender.assert_not_awaited()
            assert scheduler.store.get_kv("outreach_hour:" + ROOM) == {"sent": {}, "pending": {}}
            _, _, rhythm = budget.compute_homeostatic_adjustment(ROOM)
            assert rhythm["ambient_replies_last_min"] == int(mode == "recent")
            assert not rhythm.get("ambient_pending")
            scheduler.store.set_kv("group_profiles", {"101": {"presence_knob": "ghost"}, ROOM: {"presence_knob": "lively"}})
            budget.configure(ambient_cooldown_seconds=0, budget_sensible=0, budget_lively=2)
            assert (await dispatch(scheduler))["sent"]
            sender.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["manual", "followup", "postscript", "affairs"])
def test_opener_budget_does_not_block_other_delivery_types(tmp_path, kind):
    async def run():
        async with scheduler_at(tmp_path, AsyncMock(return_value=True)) as scheduler:
            scheduler.config.presence_knob = "ghost"
            budget = scheduler.room_budget
            budget.configure(budget_sensible=0, budget_lively=0)
            if kind == "affairs":
                result = await scheduler.send_proactive_outreach(umo=ROOM, text="提醒", reason="group_affairs")
            elif kind == "manual":
                result = await dispatch(scheduler, autonomy_trigger="manual")
            elif kind == "postscript":
                result = await dispatch(scheduler, reason="autonomy:postscript", postscript=True, autonomy_trigger="postscript")
            else:
                result = await dispatch(scheduler, reason="autonomy:followup", followup_cue_id=10)
            assert result["sent"]
            _, _, rhythm = budget.compute_homeostatic_adjustment(ROOM)
            assert rhythm["ambient_replies_last_min"] == 0 and not rhythm.get("ambient_pending")

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_split_sessions_reserve_until_receipt_and_release_on_failure(tmp_path, cancel):
    async def run():
        entered, finish = asyncio.Event(), asyncio.Event()
        left, right = "qq:GroupMessage:11_101", "qq:GroupMessage:22_101"

        async def sender(umo, *_):
            if umo == left:
                entered.set()
                await finish.wait()
                return False
            return True

        async with scheduler_at(tmp_path, sender) as scheduler:
            budget = scheduler.room_budget
            budget.configure(ambient_cooldown_seconds=0, budget_sensible=1)
            task = asyncio.create_task(dispatch(scheduler, room=left))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                blocked = await asyncio.wait_for(dispatch(scheduler, room=right), 3)
                assert blocked == {"sent": False, "reason": "ambient_rate_limit"}
                _, _, pending = budget.compute_homeostatic_adjustment(right)
                assert pending["ambient_pending"] == 1 and pending["ambient_replies_last_min"] == 0
                assert budget.check_ambient_allowed(right, is_direct=True)[0]
                assert budget.check_ambient_allowed(right, is_ongoing=True)[0]
            finally:
                if cancel:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    finish.set()
                    assert not (await task)["sent"]
            assert budget.check_ambient_allowed(right)[0]
            assert (await dispatch(scheduler, room=right))["sent"]
            _, _, settled = budget.compute_homeostatic_adjustment(left)
            assert settled["ambient_replies_last_min"] == 1 and not settled.get("ambient_pending")

    asyncio.run(run())


def test_blocked_reading_intent_is_retryable_without_failures(tmp_path):
    async def run():
        scene = Scene(tmp_path)
        try:
            prepare(scene)
            scene.draft = GOOD
            scene.core.set_kv("group_profiles", {UMO: {"presence_knob": "ghost"}})
            await scene.hub.panel.dispatch("POST", "/api/dynamics/world/autonomy/state", body={
                "action": "adjust", "persona_id": PID, "deltas": {"social_drive": 55},
            })
            await scene.svc.step(now=scene.now)
            cycle = scene.svc.repo.list_cycles(PID)["items"][0]
            assert cycle["reason"] == "send_blocked:ghost_mode", cycle
            saved = scene.ledger.get(cycle["intent_id"])
            assert saved["status"] == "pending" and not saved["fail_count"] and not saved["claimed_by"]
            assert not scene.svc.repo.pending_outcomes_for_umo(UMO) and not scene.captured
            scene.core.set_kv("group_profiles", {})
            await scene.svc._run_cycle(PID, scene.now + 1, trigger="scheduled")
            assert scene.ledger.get(cycle["intent_id"])["status"] == "sent"
            assert len(scene.captured) == 1
        finally:
            await scene.close()

    asyncio.run(run())
