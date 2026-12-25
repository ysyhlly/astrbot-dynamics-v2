"""Delivered receipts and inbound platform events, with no external services."""

import asyncio
import time

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.store.quote_links import late_count

ROOM = "qq:GroupMessage:42"
SPLIT = "qq:GroupMessage:101_42"


def start(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    return plugin


@pytest.fixture
def rt(tmp_path):
    plugin = start(tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def delivered(rt, reply, *, room=ROOM, receipt="receipt", ts=None):
    event = ReplySentEvent(room, "42", reply, [reply], "p", ts or time.time(), {
        "trigger_sender_id": "101", "trigger_sender_name": "新名片", "platform_msg_ids": [receipt],
        "bot_msg_id": f"bot-{room}-{receipt}", "is_direct": True,
    })
    asyncio.run(rt._on_reply_sent(event))


def turn(text, mid="msg", *, room=ROOM, uid="101", persona="p", receipt="receipt", ts=None, gid="42"):
    return TurnEvent(room, gid, uid, "新名片", text, message_id=mid, persona_id=persona, timestamp=ts or time.time(),
                     metadata={"reply_to_bot": True, "bot_id": "99", "reply_to_sender_id": "99", "reply_to_id": receipt,
                               "feedback_target": {"kind": "exact", "message_id": receipt}})


def render(rt, room=ROOM, gid="42"):
    ctx = ReplyContext(room, gid, "p", "早呀", "101", "新名片", extra={"context_tier": "minimal"})
    asyncio.run(rt._before_reply_context(ctx))
    return "\n".join(ctx.system_blocks)


@pytest.mark.parametrize("question,answer", [
    ("大叔，你是医生还是护士？", "我是医生"),
    ("大叔，你是做什么工作的", "我是工程师"),
    ("大叔，你的职业是什么？", "我是摄影师"),
    ("大叔，你上学还是工作？", "我是学生"),
    ("大叔，早安！你们队里谁负责布景？", "我是布景师"),
    ("大叔，你是医生还是护士？", "是医生哦"),
    ("大叔，你是队长还是后勤", "我是后勤"),
])
def test_m07_answer_is_not_a_change_of_address(rt, question, answer):
    delivered(rt, question)
    asyncio.run(rt._on_turn_ingested(turn(answer)))
    assert len(rt.store.fetchall("SELECT * FROM feedback_quote_links")) == 1
    assert not rt.store.fetchall("SELECT * FROM member_address")
    assert "只用" not in render(rt)


def test_m07_explicit_request_wins_over_subsequent_job_answer(rt):
    delivered(rt, "大叔，你是医生还是护士？")
    asyncio.run(rt._on_turn_ingested(turn("以后叫我明月")))
    assert "只用「明月」" in render(rt)
    delivered(rt, "大叔，你平时从事什么工作？", receipt="second")
    asyncio.run(rt._on_turn_ingested(turn("我是程序员", "other", receipt="second")))
    assert "只用「明月」" in render(rt)


@pytest.mark.parametrize("room", [ROOM, SPLIT])
def test_m20_session_prefix_does_not_change_group_or_widen_receipts(rt, room):
    ts = time.time() - 600
    delivered(rt, "大叔，早安！", room=room, ts=ts)
    other = SPLIT if room == ROOM else ROOM
    asyncio.run(rt._on_turn_ingested(turn("以后叫我小红", "other", room=other)))
    asyncio.run(rt._on_turn_ingested(turn("以后叫我小蓝", "wrong", room=room, gid="43")))
    assert not rt.store.fetchall("SELECT * FROM feedback_quote_links")
    asyncio.run(rt._on_turn_ingested(turn("以后叫我明月", room=room)))
    assert late_count(rt.store, room, "p") == 1
    assert late_count(rt.store, other, "p") == 0
    assert "只用「明月」" in render(rt, room)
    assert "明月" not in render(rt, other)
    assert "明月" not in render(rt, room, "43")


def test_m10_replay_once_across_concurrency_reload_and_feedback_window(tmp_path):
    ts = time.time() - 100
    event = turn("以后叫我小青", ts=ts + 5)
    plugin = start(tmp_path)
    try:
        rt = plugin.runtime
        delivered(rt, "大叔，早安！", ts=ts)

        async def replay():
            await asyncio.gather(*(rt._on_turn_ingested(event) for _ in range(6)))

        asyncio.run(replay())
    finally:
        plugin.dispose()
    plugin = start(tmp_path)
    try:
        rt = plugin.runtime
        asyncio.run(rt._on_turn_ingested(event))
        turns = rt.store.list_unextracted_evidence(ROOM)
        assert len(turns) == 1
        assert rt.store.fetchone("SELECT count(*) n FROM evidence_fts")["n"] == 2
        assert rt.store.fetchone("SELECT message_count FROM social_members")["message_count"] == 1
        assert rt.store.fetchone("SELECT hits FROM social_relations")["hits"] == 1
        assert len(rt.store.fetchall("SELECT * FROM feedback_quote_links")) == 1
        assert not rt.store.feedback.find_matured_pending(ROOM, now=ts + 100)
        for args in ({"room": SPLIT}, {"uid": "102"}, {"persona": "p2"}):
            asyncio.run(rt._on_turn_ingested(turn("同号独立事件", **args)))
        for mid in ("", "", " ", " "):
            asyncio.run(rt._on_turn_ingested(turn("没有可靠编号", mid)))
        assert rt.store.fetchone("SELECT count(*) n FROM evidence WHERE role='user'")["n"] == 8
        assert "只用「小青」" in render(rt)
    finally:
        plugin.dispose()


def test_m10_rollback_does_not_lose_retried_event(rt, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("relation write failed")

    event = turn("刚刚回到家")
    with monkeypatch.context() as m:
        m.setattr(rt.relation_store, "record_turn_interaction", fail)
        with pytest.raises(RuntimeError, match="relation write failed"):
            asyncio.run(rt._on_turn_ingested(event))
    assert not rt.store.list_unextracted_evidence(ROOM)
    assert not rt.store.fetchall("SELECT * FROM evidence_fts")
    asyncio.run(rt._on_turn_ingested(event))
    assert len(rt.store.list_unextracted_evidence(ROOM)) == 1
    assert rt.store.fetchone("SELECT message_count FROM social_members")["message_count"] == 1


@pytest.mark.parametrize("job", ["医生", "工程师", "摄影师", "学生", "程序员"])
def test_m07_an_occupation_after_a_greeting_is_not_a_rename(rt, job):
    delivered(rt, "大叔，早安！")
    asyncio.run(rt._on_turn_ingested(turn("我是" + job)))
    assert not rt.store.fetchall("SELECT * FROM member_address")


def test_m10_two_connections_idempotent_after_reopen_and_hide(tmp_path):
    one, two = start(tmp_path), start(tmp_path)
    try:
        event = turn("今天一起去公园玩吧", "repeated")

        async def replay():
            await asyncio.gather(*(p.runtime._on_turn_ingested(event) for p in (one, two, one, two)))

        asyncio.run(replay())
        assert one.store.fetchone("SELECT count(*) n FROM evidence")["n"] == 1
        one.store.update_evidence(1, hidden=True)
        asyncio.run(two.runtime._on_turn_ingested(turn("不同内容也不能恢复隐藏记录", "repeated")))
        assert not two.store.list_unextracted_evidence(ROOM)
        assert one.store.fetchone("SELECT message_count FROM social_members")["message_count"] == 1
    finally:
        one.dispose()
        two.dispose()
