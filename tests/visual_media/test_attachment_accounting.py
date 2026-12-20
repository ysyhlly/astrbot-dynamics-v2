"""Use real store transactions, fake transports and independent scoped receipts."""
import asyncio
from types import SimpleNamespace

import pytest
from test_group_sticker_choices import context, media, offer, pool  # noqa: F401

from chat_dynamics.sdk import ReplyDraft, ReplySentEvent
from visual_media.services.commands import try_deliver_sticker_result

ROOM = "qq:GroupMessage:123"


def test_turn_alias_and_cancelled_draft_are_not_delivery(media):  # noqa: F811
    pool(media)
    ctx = context()
    offered = offer(media, ctx)
    aliases = ctx.extra["visual_sticker_aliases"]
    assert list(aliases.values()) == offered
    assert all(s not in ctx.system_blocks[0] for s in offered)
    meta = {"visual_sticker_ids": tuple(offered), "visual_sticker_aliases": aliases}
    for tag in ("s12", "unrelated", offered[0]):
        bad = ReplyDraft(ROOM, "123", "anan", f"[MEME:{tag}]", metadata=meta.copy())
        assert asyncio.run(media.tools.after_reply_draft(bad)).suppress
    d = ReplyDraft(ROOM, "123", "anan", "[MEME:s2]", metadata=meta.copy())
    assert asyncio.run(media.tools.after_reply_draft(d)).attachments[0]["sticker_id"] == offered[1]
    assert asyncio.run(media.tools.tool_send_sticker(offered[1], scope_key="123"))["ok"]
    assert not media.store.get_sticker(offered[1]).use_count
    assert not media.store.recent_receipts("123", since_ts=0)


def test_confirmed_attachment_is_durable_idempotent_and_atomic(media, monkeypatch):  # noqa: F811
    pool(media)
    meta = {"staged_sticker_ids": ["panic", "smile"], "platform_msg_ids": ["text", "sticker"],
            "attachments": [{"sticker_id": "panic", "platform_msg_ids": ["sticker"]},
                            {"sticker_id": "smile", "platform_msg_ids": []}]}
    ev = ReplySentEvent(ROOM, "123", "稳的", segments=["稳的"], persona_id="anan", metadata=meta)
    with monkeypatch.context() as patch:
        def rollback(*a, **kw):
            raise RuntimeError("record failed")
        patch.setattr(media.library, "record_sent", rollback)
        with pytest.raises(RuntimeError, match="record failed"):
            asyncio.run(media.tools.after_reply_sent(ev))
    assert not media.store.fetchall("SELECT 1 FROM confirmed_sticker_receipts")
    assert not media.feedback_store.list_recent_feedback()
    for _ in range(2):
        asyncio.run(media.tools.after_reply_sent(ev))
    assert media.store.get_sticker("panic").use_count == 1
    assert media.store.get_sticker("smile").use_count == 0
    assert media.tools.intake.stats["delivery_confirmed"] == 1
    assert media.feedback_store.get_sticker_effectiveness("panic")["confirmed_count"] == 1
    assert len(media.store.recent_receipts("123", since_ts=0)) == 1
    assert "panic" not in offer(media, context())


@pytest.mark.parametrize("state", ["cancelled", "failed", "unconfirmed", "missing", "sibling", "invalid"])
def test_text_receipts_and_reused_ids_are_not_confirmation(media, state):  # noqa: F811
    pool(media)
    attachments = [{"sticker_id": "panic", "platform_msg_ids": ["image"], "delivery_status": state}]
    if state == "sibling":
        attachments = [{"sticker_id": name, "platform_msg_ids": ["image"]} for name in ("panic", "smile")]
    if state == "invalid":
        attachments = [{"sticker_id": "panic", "platform_msg_ids": [None, 0, False]}]
    meta = {"staged_sticker_ids": ["panic"], "platform_msg_ids": ["text", "image"]}
    if state != "missing":
        meta["attachments"] = attachments
    asyncio.run(media.tools.after_reply_sent(ReplySentEvent(ROOM, "123", "稳的", segments=["稳的"], metadata=meta)))
    assert not media.store.get_sticker("panic").use_count
    assert not media.store.recent_receipts("123", since_ts=0)


def test_command_needs_actual_receipt(media):  # noqa: F811
    pool(media)
    outcomes = [True, {"retcode": 1, "status": "async", "data":{"message_id": 112}},
                {"status": "ok", "data":{"message_id": 113}}, {"message_id": 113}]

    async def send(*a, **kw):
        return outcomes.pop(0)
    ev = SimpleNamespace(unified_msg_origin=ROOM, get_platform_name=lambda: "aiocqhttp",
                         get_group_id=lambda: "123", bot=SimpleNamespace(call_action=send))
    res = asyncio.run(media.commands.cmd_search_sticker(ev, "心虚"))
    assert res["ok"]
    assert not media.store.recent_receipts("123", since_ts=0)
    for count in [0, 0, 1, 1]:
        assert asyncio.run(try_deliver_sticker_result(ev, res, runtime=media))
        assert len(media.store.recent_receipts("123", since_ts=0)) == count
