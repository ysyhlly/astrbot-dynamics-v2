import asyncio
from unittest.mock import AsyncMock

import pytest
from test_group_activity_integration import U
from test_group_activity_integration import core as core
from test_group_activity_integration import isolated_dir as isolated_dir
from test_group_affairs import DUE, UMO, cmd, event, tick
from test_group_affairs import s as s

from chat_dynamics.models import PacedPlan, PacedSegment
from chat_dynamics.services import group_affairs as ga


def subscribe(s):
    assert "已创建" in cmd(s, "创建 活动 看球 今天 13:00")
    assert "已同意" in cmd(s, "提醒我 1")


@pytest.mark.parametrize("rejection", [
    {"reason": "delivery_interrupted"},
    {"reason": "cooldown_active"},
    {"reason": "no_delivery", "dispatch_started": False},
    {"reason": "delivery_interrupted", "segments": [], "platform_msg_ids": [], "attachments": []},
])
def test_retry_once_after_backoff_and_restart(s, rejection):
    subscribe(s)
    normal = s.send_proactive_outreach
    blocked = AsyncMock(return_value={"sent": False, **rejection})
    s.send_proactive_outreach = blocked
    tick(s)
    s.store.close()
    tick(s, DUE + 29)
    assert blocked.await_count == 1
    s.send_proactive_outreach = normal

    async def concurrent_ticks():
        await asyncio.gather(*(ga.tick_affairs(s, DUE + 31) for _ in range(3)))

    asyncio.run(concurrent_ticks())
    tick(s, DUE + 120)
    assert len(s.sent) == 1 and s.sent[0]["umo"] == UMO


@pytest.mark.parametrize("result", [
    {"sent": True, "segments": ["首段"]},
    {"sent": False, "reason": "no_delivery"},
    {"sent": False, "reason": "delivery_uncertain"},
    {"sent": False, "reason": "delivery_interrupted", "dispatch_started": True},
    {"sent": False, "reason": "delivery_interrupted", "segments": ["首段"]},
    {"sent": False, "reason": "delivery_interrupted", "platform_msg_ids": ["receipt"]},
    {"sent": False, "reason": "delivery_interrupted", "partial": True},
    {"sent": False, "reason": "delivery_interrupted", "uncertain": True},
    {"sent": None, "reason": "delivery_interrupted"}, {}, None,
])
def test_ambiguous_partial_or_sent_keeps_claim(s, result):
    subscribe(s)
    s.send_proactive_outreach = AsyncMock(return_value=result)
    tick(s)
    tick(s, DUE + 31)
    tick(s, DUE + 120)
    assert s.send_proactive_outreach.await_count == 1


@pytest.mark.parametrize("change", ["取消提醒 1", "取消 1", "改期 1 今天 14:00", "结束 1", "optout", "expire"])
def test_retry_still_needs_current_version_consent_and_window(s, change):
    subscribe(s)
    normal = s.send_proactive_outreach
    s.send_proactive_outreach = AsyncMock(return_value={
        "sent": False, "reason": "delivery_interrupted", "dispatch_started": False,
    })
    tick(s)
    if change == "optout":
        s.controls.update(UMO, "alice", {"proactive": False})
    elif change != "expire":
        cmd(s, change)
    s.send_proactive_outreach = normal
    if change != "expire":
        tick(s, DUE + 31)
    tick(s, DUE + 3601)
    assert not s.sent


def test_old_interruption_cannot_release_claim_for_rescheduled_delivery(s):
    subscribe(s)
    normal = s.send_proactive_outreach

    async def reschedule(**kw):
        for action in ("改期 1 今天 14:00", "提醒我 1"):
            await ga.handle_affairs(s, event(), action, command=True)
        s.send_proactive_outreach = normal
        await ga.tick_affairs(s, DUE + 3600)
        assert not await kw["before_segment"]()
        return {"sent": False, "reason": "delivery_interrupted"}

    s.send_proactive_outreach = reschedule
    tick(s)
    tick(s, DUE + 3650)
    assert len(s.sent) == 1


def test_pacing_cannot_cross_the_original_hour_deadline(s, monkeypatch):
    subscribe(s)
    elapsed = 0
    monkeypatch.setattr(ga, "monotonic", lambda: elapsed)
    attempts = []

    async def paused(**kw):
        nonlocal elapsed
        elapsed = 2
        attempts.append(await kw["before_segment"]())
        return {"sent": False, "reason": "delivery_interrupted"}

    s.send_proactive_outreach = paused
    tick(s, DUE + 3599)
    tick(s, DUE + 3601)
    assert attempts == [False]


def test_real_dispatch_marks_preflight_and_never_retries_after_first_bubble(core):
    scheduler = core.scheduler
    scheduler._segment_sender = AsyncMock(return_value=True)
    scheduler._invoke_pacer = AsyncMock(return_value=PacedPlan(
        segments=[PacedSegment(text=text, delay_seconds=0.0) for text in ("首段", "尾段")], mode="normal",
    ))

    def send(*admissions):
        return asyncio.run(scheduler.send_proactive_outreach(
            umo=U, text="事务提醒", reason="group_affairs", before_segment=AsyncMock(side_effect=admissions),
        ))

    blocked = send(False)
    assert blocked["dispatch_started"] is False and ga._retryable(blocked)
    scheduler._segment_sender.assert_not_awaited()
    partial = send(True, False)
    assert partial["segments"] == ["首段"] and not ga._retryable(partial)
    scheduler._segment_sender.side_effect = TimeoutError()
    unknown = send(True)
    assert unknown["dispatch_started"] is True and not ga._retryable(unknown)
