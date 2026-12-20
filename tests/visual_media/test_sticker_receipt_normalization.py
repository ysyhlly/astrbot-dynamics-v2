"""Exercise sticker attribution through the SDK hook and in-memory feedback store."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import ReplySentEvent
from visual_media.services.llm_tools import VisualToolSuite
from visual_media.store.feedback_store import StickerFeedbackStore
from visual_media.store.visual_store import VisualStore


@pytest.fixture
def feedback():
    db = VisualStore(":memory:")
    db.init()
    try:
        store = StickerFeedbackStore(db)
        store.ensure_tables()
        yield store
    finally:
        db.close()


@pytest.mark.parametrize(("status", "override", "ids", "expected"), [
    (" ERROR ", "sent", ["42"], "failed"),
    ("sent", " Canceled ", ["42"], "cancelled"),
    ("delivered", "error", ["42"], "failed"),
    ("sent", "sent", None, "unconfirmed"),
    ("sent", "sent", "42", "unconfirmed"),
    ("sent", "delivered", [False, None, " "], "unconfirmed"),
    ("delivered", "sent", [42, " 42 ", None], "sent"),
])
def test_status_and_receipts_agree(feedback, status, override, ids, expected):
    suite = VisualToolSuite(None, SimpleNamespace(data_dir=Path("unused")), None, feedback_store=feedback)
    event = ReplySentEvent("qq:GroupMessage:1", "1", "", persona_id="p", metadata={
        "bot_msg_id": " local ", "platform_msg_ids": [" 42 ", None],
        "staged_sticker_ids": ["a"], "delivery_status": status,
        "attachments": [{"sticker_id": " a ", "platform_msg_ids": ids}],
        "sticker_outcomes": {"a": {"status": override}},
    })
    asyncio.run(suite.after_reply_sent(event))
    row, = feedback.list_recent_feedback()
    sent = expected == "sent"
    assert row["delivery_status"] == expected
    assert row["platform_msg_ids"] == (["42"] if sent else [])
    assert row["outcome_meta"]["sole_sticker_turn"] == ("local" if sent else "")
    assert suite.intake.stats["delivery_" + ("confirmed" if sent else expected)] == 1
    for ref in ({"bot_msg_id": "local"}, {"reply_to_msg_id": "42"}, {"sticker_id": "a"}):
        assert bool(feedback.record_reaction_feedback("1", **ref)) == sent


@pytest.mark.parametrize(("status", "ids", "expected"), [
    ("revoked", ["42"], "cancelled"),
    ("FAILED", ["42"], "failed"),
    ("sent", [None, " "], "unconfirmed"),
])
def test_direct_store_write_invalidates_both_anchors(feedback, status, ids, expected):
    meta = {"sole_sticker_turn": "local", "reason": "test"}
    row = feedback.record_delivery("1", "a", platform_msg_ids=ids, delivery_status=status, outcome_meta=meta)
    assert row["delivery_status"] == expected and not row["platform_msg_ids"]
    assert row["outcome_meta"] == {"sole_sticker_turn": "", "reason": "test"}
    assert meta["sole_sticker_turn"] == "local"
