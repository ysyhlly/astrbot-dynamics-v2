"""Verify delivery, refusal, late completion and preemption without rendering or sending."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import reset_hub
from chat_dynamics.sdk.snapshot_turn import bind, current
from dynamics_world.services.bg_tasks import WorldBackgroundTasks
from dynamics_world.services.world_tools import run_tool_take_life_snapshot

U = "夏目安安:GroupMessage:123"
PID = "wb_natsuume_anan"


def fixture(tmp_path, *, result="ok"):
    path = tmp_path / "secret_name.png"
    if result != "missing":
        path.write_bytes(b"temporary")
    snap = dict(renderer="text_only" if result == "text" else "visual_media", file_path=str(path), job_id="one")
    fn = AsyncMock(
        return_value=dict(ok=result != "limit", text="冷却中" if result == "limit" else "生活随手拍", snapshot=snap)
    )
    return NS(snapshot=NS(handle=NS(disposed=False)), cmd_life_snapshot=fn, _check_world_enabled=lambda: None)


async def use(cmd, umo=U, user="sender", persona=PID):
    return await run_tool_take_life_snapshot(cmd, umo=umo, sender_id=user, persona_id=persona, shot_hint="卫衣和阔腿裤")


@pytest.mark.parametrize("outcome", ["ok", "missing", "text", "limit", "disabled"])
def test_no_leak_or_second_request(tmp_path, outcome):
    async def run():
        hub = reset_hub()
        cmd = fixture(tmp_path, result=outcome)
        if outcome == "disabled":
            cmd.snapshot.handle.disposed = True
        with hub.open_turn_staging(U, {}) as turn, bind(turn, "sender", PID):
            for other in [dict(user="peer"), dict(umo=U + "2"), dict(persona="other")]:
                assert "不能" in await use(cmd, **other)
            cmd.cmd_life_snapshot.assert_not_called()
            message = await use(cmd)
            assert ("等待发送" in message) == (outcome == "ok")
            assert "secret_name" not in message and str(tmp_path) not in message
            assert "不能" in await use(cmd)
            assert len(turn.attachments) == int(outcome == "ok")
            cmd.cmd_life_snapshot.assert_awaited_once()
        assert current() is None

    asyncio.run(run())


def test_cancelled_and_late_task_cannot_retarget(tmp_path):
    async def run():
        hub = reset_hub()
        cmd = fixture(tmp_path)
        entered = asyncio.Event()
        finish = asyncio.Event()
        orig = cmd.cmd_life_snapshot

        async def in_flight(**kwargs):
            entered.set()
            await finish.wait()
            return await orig(**kwargs)

        cmd.cmd_life_snapshot = in_flight
        with hub.open_turn_staging(U, {"id": 1}) as prior, bind(prior, "sender", PID):
            t = asyncio.create_task(use(cmd))
            await entered.wait()
        with hub.open_turn_staging(U, {"id": 2}) as next_turn, bind(next_turn, "peer", PID):
            finish.set()
            assert "未附" in await t
            assert not prior.attachments and not next_turn.attachments

    asyncio.run(run())


def test_highlight_waits_for_image_and_wont_repeat_on_requeue():
    async def run():
        received = []

        def submit(job, **kw):
            received.append((job, kw))
            return True

        snapshots = NS(snapshot_proactive_enabled=True, maybe_share_highlight=AsyncMock())
        rt = NS(
            handle=NS(disposed=False, llm=NS(submit_background=submit)),
            _is_enabled=lambda: True,
            snapshot=snapshots,
            _queued_highlights=set(),
            _last_active_session={},
        )
        bg = WorldBackgroundTasks(rt)
        kw = dict(highlight_kind="weather_shift", highlight_text="下雨了", target_umo=U, group_id="123")
        assert bg.schedule_highlight_share(PID, **kw)
        assert not bg.schedule_highlight_share(PID, **kw)
        job, metadata = received[0]
        assert 90 <= metadata["timeout"] <= 480
        await job()
        assert not rt._queued_highlights
        await job()
        snapshots.maybe_share_highlight.assert_awaited_once()
        assert bg.schedule_highlight_share(PID, **kw)
        received[1][1]["on_drop"]()
        assert not rt._queued_highlights

    asyncio.run(run())


def test_policy_stops_snapshot_before_spending(tmp_path):
    from visual_media.runtime import VisualMediaRuntime

    async def run():
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path / "media", {"enable_embedding_search": False, "auto_collect_stickers": False})
        rt.start()
        try:
            rt.library.set_policy(scope_key="123", persona_id=PID, allow_generation=False)
            rt.generation.submit_job = AsyncMock(side_effect=AssertionError("unexpected paid call"))
            with pytest.raises(PermissionError, match="generation_disabled_by_policy"):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/visual/generate",
                    body={"requester_scope": U, "requester_user": "u", "persona_id": PID, "prompt": "日常穿搭"},
                )
            rt.generation.submit_job.assert_not_awaited()
        finally:
            rt.stop()
            reset_hub()

    asyncio.run(run())


def test_gallery_only_without_bound_reply(tmp_path):
    hub = reset_hub()
    cmd = fixture(tmp_path)
    with hub.open_turn_staging(U, {"id": 1}) as turn:
        text = asyncio.run(use(cmd))
        assert "画廊" in text and "未附" in text
        assert not turn.attachments


def test_outfit_prompt_is_consistent():
    from dynamics_world.services.snapshot_service import SnapshotService

    svc = SnapshotService(NS())
    data = {"clock": {"outfit": "毛衣"}, "character": {"name": "安安"}}
    for hint in ("卫衣搭配阔腿裤", "身穿连衣裙", "穿搭镜自拍，背带裤"):
        prompt, _ = svc.build_snapshot_prompt(data, shot_hint=hint)
        assert hint in prompt and "毛衣" not in prompt
    assert "穿着毛衣" in svc.build_snapshot_prompt(data, shot_hint="书桌一角")[0]
