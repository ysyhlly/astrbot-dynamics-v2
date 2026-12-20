"""Deterministic SDK queue handoffs and sticker-specific receipt diagnostics."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from chat_dynamics.sdk import PersonaChangedEvent, ReplySentEvent, TurnEvent
from visual_media.services import persona_intake, persona_review
from visual_media.services.llm_tools import VisualToolSuite

ROOM = "qq:GroupMessage:100"
ROLE = "role"


@pytest.fixture
def suite(monkeypatch):
    jobs = []

    def submit(factory, **options):
        jobs.append((factory, options))
        return True

    cfg = {
        "auto_collect_stickers": True,
        "sticker_intake": "persona_qq",
        "sticker_intake_personas": [ROLE],
        "vision_provider_id": persona_review.LOCAL_VISION,
    }
    llm = SimpleNamespace(chat=AsyncMock(), submit_background=submit)
    handle = SimpleNamespace(disposed=False, submit_io=submit, llm=llm)
    store = SimpleNamespace(pending_transaction=nullcontext, get_preference=lambda *_: None)
    library = SimpleNamespace(data_dir=Path("fake/data/visual"), store=store, stickers_dir=Path("unused"))
    tools = VisualToolSuite(handle, library, None, config_getter=lambda: cfg, feedback_store=Mock())
    pic = SimpleNamespace(sha="synthetic", frames=1, preview="offline")
    media = persona_intake.media
    monkeypatch.setattr(media, "read_materialized", lambda *_: b"fake")
    monkeypatch.setattr(media, "decode", lambda _: pic)
    monkeypatch.setattr(media, "check", lambda *_: None)
    monkeypatch.setattr(media, "save", AsyncMock(return_value="saved"))
    return tools, jobs


async def prepare(tools, jobs):
    event = TurnEvent(
        umo=ROOM, group_id="100", sender_id="44", sender_name="sample", text="[图片]", persona_id=ROLE,
        metadata={"qq_sticker_indices": [0], "sticker_traits": ["冷吐槽"]},
    )
    tools.intake.submit(event, [{"bytes": b"fake"}])
    factory, options = jobs.pop(0)
    assert options["name"] == "visual_media:sticker_prepare"
    await factory()
    assert tools.intake._busy and tools.intake._inflight
    return jobs.pop(0)


def assert_released(tools, jobs):
    assert not jobs and not tools._bg_collect_events
    assert not tools.intake._busy and not tools.intake._inflight and not tools.intake._epochs
    persona_intake.media.save.assert_not_awaited()


@pytest.mark.parametrize("mode", ["invalidated", "expired", "drop", "denied", "timeout"])
def test_review_retry_admission_and_cleanup(suite, monkeypatch, mode):
    tools, jobs = suite
    now = 10000
    monkeypatch.setattr(persona_intake, "time", SimpleNamespace(monotonic=lambda: now))
    chat = tools.handle.llm.chat
    chat.side_effect = [TimeoutError()] if mode == "timeout" else ['{"scope":"skip","scope":"public"}']

    async def run():
        nonlocal now
        review, options = await prepare(tools, jobs)
        if mode == "denied":
            def deny(factory, **kw):
                kw["on_drop"]()
                return False

            tools.handle.llm.submit_background = deny
        await review()
        assert chat.await_args.kwargs["timeout"] < options["timeout"]
        assert chat.await_args.kwargs["local_only"]
        if mode == "timeout":
            assert not tools.intake._recent and not tools.intake.stats["retry_queued"]
            assert tools.intake.stats["review_TimeoutError"] == 1
        elif mode == "denied":
            assert tools.intake.stats["retry_dropped"] == 1
        else:
            retry, retry_options = jobs.pop(0)
            assert retry_options["name"] == "visual_media:persona_retry"
            assert tools.intake.stats["invalid_format"] == 1
            assert tools._bg_collect_events
            if mode == "invalidated":
                tools.intake.invalidate(PersonaChangedEvent(ROOM, ROLE, "different"))
            elif mode == "expired":
                now += 361
            else:
                retry_options["on_drop"]()
                retry_options["on_drop"]()
            await retry()
        chat.assert_awaited_once()
        assert_released(tools, jobs)

    asyncio.run(run())


@pytest.mark.parametrize("requeue", [True, False])
def test_cancelled_review_can_be_requeued_or_finally_dropped(suite, requeue):
    tools, jobs = suite

    async def run():
        entered = asyncio.Event()

        async def blocked(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        chat = tools.handle.llm.chat
        chat.side_effect = blocked
        review, options = await prepare(tools, jobs)
        task = asyncio.create_task(review())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if requeue:
            chat.side_effect = None
            chat.return_value = '{"scope":"skip"}'
            await review()
            assert chat.await_count == 2 and tools.intake.stats["rejected"] == 1
        else:
            options["on_drop"]()
            assert not tools.intake._recent
        assert_released(tools, jobs)

    asyncio.run(run())


@pytest.mark.parametrize(("receipts", "status", "expected"), [
    ([], "sent", "unconfirmed"),
    ([""], "sent", "unconfirmed"),
    (["   "], "sent", "unconfirmed"),
    ([None], "sent", "unconfirmed"),
    (["42"], "sent", "confirmed"),
    (["42"], "failed", "failed"),
    (["42"], "cancelled", "cancelled"),
])
def test_only_usable_sticker_receipts_confirm_delivery(suite, receipts, status, expected):
    tools, _ = suite
    event = ReplySentEvent(ROOM, "100", "", persona_id=ROLE, metadata={
        "staged_sticker_ids": ["a"], "delivery_status": status, "bot_msg_id": "local",
        "platform_msg_ids": ["42"], "attachments": [{"sticker_id": "a", "platform_msg_ids": receipts}],
    })
    asyncio.run(tools.after_reply_sent(event))
    recorded = tools.feedback_store.record_delivery.call_args.kwargs
    assert tools.intake.stats["delivery_" + expected] == 1, dict(tools.intake.stats)
    if expected == "unconfirmed":
        assert recorded["delivery_status"] == "unconfirmed"
        assert not recorded["platform_msg_ids"]
    if expected == "confirmed":
        assert recorded["outcome_meta"]["sole_sticker_turn"] == "local"
    else:
        assert not recorded["outcome_meta"]["sole_sticker_turn"]


def test_barge_in_cancellation_overrides_sent_status_in_feedback(suite):
    tools, _ = suite
    event = ReplySentEvent(ROOM, "100", "", persona_id=ROLE, metadata={
        "staged_sticker_ids": ["a"], "barge_in_cancelled": True, "delivery_status": "sent",
        "bot_msg_id": "local", "platform_msg_ids": ["42"],
        "attachments": [{"sticker_id": "a", "platform_msg_ids": ["42"]}],
    })
    asyncio.run(tools.after_reply_sent(event))
    recorded = tools.feedback_store.record_delivery.call_args.kwargs
    assert tools.intake.stats["delivery_cancelled"] == 1
    assert recorded["delivery_status"] == "cancelled"
