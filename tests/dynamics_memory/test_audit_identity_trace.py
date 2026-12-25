"""A received batch needs all its original, in-order, same-author evidence."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.models import DebounceItem, DebounceResult, GroupChatMode
from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from chat_dynamics.services.conversation_dag import ConversationDAG
from chat_dynamics.services.recipient_route import mark_fragments
from chat_dynamics.services.reply_metadata import _build_reply_sent_metadata
from chat_dynamics.services.room_rhythm import plan_batch_turn
from chat_dynamics.services.tuning_sync import resolve_batch_dag_node
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.services.conversation_trace import lookup

ROOM = "qq:GroupMessage:101_42"
EXPECTED = {"seen": True, "exchanged": True, "subject": "写作", "asked": True, "tone": "interested"}


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def context(text):
    return ReplyContext(ROOM, "42", "p", text, "101", "作者",
                        extra={"natural_group": True, "routing": {"explicit_mention": True}, "context_tier": "minimal"})


async def exchange(rt, *, split=True, anchor=0, override=None):
    dag = ConversationDAG(ROOM)
    ts = time.time() - 95
    items = []
    for i, part in enumerate(["我的小说", "写到一半了"] if split else ["我的小说写到一半了"]):
        mid = f"m{i}"
        mentions = ["99"] if i == anchor else []
        items.append(DebounceItem(part, None, ts + i, msg_id=mid, user_id="101", mentioned_users=mentions))
        dag.add_message(msg_id=mid, user_id="101", sender_name="作者", text=part, timestamp=ts + i,
                        mentioned_users=mentions)
        await rt._on_turn_ingested(TurnEvent(ROOM, "42", "101", "作者", part, message_id=mid, timestamp=ts + i,
                                             persona_id="p", metadata={"bot_id": "99", "mentioned_ids": mentions}))
    batch = DebounceResult(ROOM, "101", "", items)
    plan = plan_batch_turn(batch, bot_id="99", bot_names=(), dag=dag)
    node, uid, text, _ = resolve_batch_dag_node(dag, plan, batch, bot_id="99", now=ts + 2)
    mark_fragments(dag, node, plan, uid)
    meta = _build_reply_sent_metadata(
        sess=SimpleNamespace(dag=dag, is_private=False), bot_msg_id="b1", msg_id=node.msg_id,
        vibe_mode=GroupChatMode.CHILL_FADE, is_direct=True, is_ongoing=False, draft_text="后来呢？",
        sent_att_records=[], reply_ctx=context(text), platform_msg_ids=["receipt"],
    )
    meta.update(override or {})
    await rt._on_reply_sent(ReplySentEvent(ROOM, "42", "后来呢？", ["后来呢？"], "p", ts + 3, meta))
    return meta


@pytest.mark.parametrize("split,anchor", [(False, 0), (True, 0), (True, 1)])
def test_l07_primary_can_be_first_or_last(rt, split, anchor):
    meta = asyncio.run(exchange(rt, split=split, anchor=anchor))
    if split:
        assert meta["trigger_msg_ids"] == ["m0", "m1"]
        assert meta["trigger_msg_id"] == f"m{anchor}"
    rt.store.close()
    rt.store.init()
    ctx = context("终于搞定了")
    asyncio.run(rt._before_reply_context(ctx))
    assert ctx.extra["conversation_trace"] == EXPECTED
    assert "小说" not in str(ctx.extra["conversation_trace"])


@pytest.mark.parametrize("change", [
    "umo='qq:GroupMessage:42'", "group_id='43'", "sender_id='102'", "persona_id='p2'", "hidden=1",
    "text='别人的小说'", "timestamp=timestamp-500", "timestamp=timestamp-2", "role='assistant'",
    "metadata_json='{\"recalled\":true}'", "metadata_json='{\"is_private\":true}'",
    "metadata_json='{\"feedback_target\":{\"kind\":\"other\"}}'", "metadata_json='{\"no_learning\":true}'",
    "missing", "duplicate", "receipt_lost",
])
def test_l07_lost_or_ambiguous_fragment_is_not_a_conversation(rt, change):
    asyncio.run(exchange(rt, override={"trigger_msg_ids": ["m0", "m1"]}))
    if change == "missing":
        rt.store.execute("DELETE FROM evidence WHERE message_id='m1'")
    elif change == "duplicate":
        rt.store.execute("""INSERT INTO evidence(umo,persona_id,group_id,sender_id,text,message_id,timestamp)
                            SELECT umo,persona_id,group_id,sender_id,text,message_id,timestamp
                            FROM evidence WHERE message_id='m1'""")
    elif change == "receipt_lost":
        rt.store.execute("UPDATE utterance_feedback SET platform_msg_ids_json='[\"other\"]'")
    else:
        rt.store.execute(f"UPDATE evidence SET {change} WHERE message_id='m1'")
    assert lookup(rt, context("终于搞定了"), "p") == {"seen": True}


@pytest.mark.parametrize("ids", [["m1", "m0"], ["m1"], [], ["m0", "m0"], ["m0", "missing"], "m0,m1", None])
def test_l07_no_guessing_from_text_or_unordered_ids(rt, ids):
    asyncio.run(exchange(rt, override={"trigger_msg_ids": ids}))
    assert lookup(rt, context("终于搞定了"), "p") == {"seen": True}
    rt.store.execute("UPDATE evidence SET metadata_json=json_remove(metadata_json,'$.trigger_msg_ids') WHERE role='assistant'")
    assert lookup(rt, context("终于搞定了"), "p") == {"seen": True}


def test_l07_legacy_single_turn_still_matches_exactly(rt):
    asyncio.run(exchange(rt, split=False))
    row = rt.store.fetchone("SELECT id,metadata_json FROM evidence WHERE role='assistant'")
    meta = json.loads(row["metadata_json"])
    meta.pop("trigger_msg_ids", None)
    rt.store.execute("UPDATE evidence SET metadata_json=? WHERE id=?", (json.dumps(meta), row["id"]))
    assert lookup(rt, context("终于搞定了"), "p") == EXPECTED
    rt.store.execute("UPDATE evidence SET text='写到一半了' WHERE id=1")
    assert lookup(rt, context("终于搞定了"), "p") == {"seen": True}
