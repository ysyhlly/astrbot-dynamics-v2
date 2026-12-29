"""Real middleware, receipts and local SQLite, with no platform or model calls."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.models import CoreConfig, GroupChatMode, RoutingResult
from chat_dynamics.sdk import DynamicsHub, ReplyContext, TurnEvent
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.services.delivery_finalize import finalize_sent_reply
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.tool_profiles import select_context_tier
from chat_dynamics.store import CoreSessionStore
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn

ROOM = "qq:GroupMessage:101"
OWNER = "77"
PID = "p"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def plan(rt, text="我明天去考试", age=15):
    stamp = time.time() - age * 3600
    source = rt.store.add_evidence(EvidenceTurn(ROOM, OWNER, text, group_id="101", timestamp=stamp, persona_id=PID))
    cid = rt.followup_queue.enqueue_cue(umo=ROOM, member_id=OWNER, summary=text, persona_id=PID,
                                        group_id="101", source_evidence_ids=[source.id], now=stamp)
    assert cid
    return cid, source.id


def turn(text, **extra):
    tier = select_context_tier(action="reply", state="casual", length="normal", is_private=False, trigger_text=text)
    assert tier == "minimal"
    return ReplyContext(ROOM, "101", PID, text, sender_id=OWNER, extra={"context_tier": tier, **extra})


@pytest.mark.parametrize("seed,update", [
    ("我明天去考试", "刚交卷啦"), ("明天去面试", "收到 offer 了"), ("明天要考驾照科目三", "科三过啦"),
    ("准备去参加比赛", "刚完赛"), ("今晚开黑", "连跪三把"), ("明天准备抽卡", "出货了"),
    ("今晚打本", "终于通关了"), ("明天去修电脑", "电脑修好啦"),
])
def test_lightweight_update_has_one_matching_cue_and_no_expensive_recall(rt, seed, update):
    cid, _ = plan(rt, seed)
    rt.recall_service.recall = AsyncMock(side_effect=AssertionError("full recall"))
    ctx = asyncio.run(rt._before_reply_context(turn(update)))
    rt.recall_service.recall.assert_not_awaited()
    assert ctx.extra["memory_hits"] == [] and ctx.extra["memory_injected_ids"] == []
    assert ctx.extra["followup_cue_id"] == cid
    assert build_reply_inputs(ctx)[1].count(seed) == 1
    assert not any(b.startswith(("[learning]", "[expression_feedback]", "[memory]")) for b in ctx.system_blocks)


@pytest.mark.parametrize("query", ["我回来了", "刚忙完啦", "晚安", "他考完了", "同学刚交卷啦", "我还没交卷呢",
                                   "考完了吗？", "面完啦", "这场考试取消了", "不是我考完的", "考完了别再问了"])
def test_generic_unrelated_or_closed_turns_do_not_reopen(rt, query):
    plan(rt, "我明天要考试，回来再说，忙完了再聊")
    ctx = asyncio.run(rt._before_reply_context(turn(query)))
    assert not ctx.extra.get("followup_cue_id")
    if query != "考完了吗？":
        assert not rt.followup_queue.build_reactive_followup_block(ROOM, OWNER, persona_id=PID, query=query)[1]


@pytest.mark.parametrize("seed,update", [
    ("室友明天有考试", "刚交卷啦"), ("明天去面试", "桌面完全卡住了"), ("明天考试", "你交卷了"),
    ("明天考试，密码是 abc", "刚交卷啦"), ("明天考科目四", "科三过啦"),
])
def test_new_matches_need_a_specific_safe_event_owned_by_the_speaker(rt, seed, update):
    plan(rt, seed)
    assert not asyncio.run(rt._before_reply_context(turn(update))).extra.get("followup_cue_id")


@pytest.mark.parametrize("trigger", ["", "我回来了", "刚面完", "还没交卷", "交卷了，别问了"])
def test_result_question_alone_cannot_claim_an_event(rt, trigger):
    cid, _ = plan(rt)
    assert not rt.followup_queue.mark_consumed(cid, umo=ROOM, member_id=OWNER, persona_id=PID,
                                               trigger_text=trigger, reply_text="结果怎么样？")


@pytest.mark.parametrize("change", ["member", "room", "persona", "privacy", "delete", "cancel", "correct", "stop",
                                    "early", "expired", "disabled", "mixed", "quoted", "no_learning", "two_events"])
def test_minimal_cue_respects_boundaries(rt, change):
    _, source_id = plan(rt, age={"early": 10, "expired": 75}.get(change, 15))
    ctx = turn("我交卷了")
    if change == "member":
        ctx.sender_id = "88"
    elif change == "room":
        ctx.umo, ctx.group_id = "qq:GroupMessage:102", "102"
    elif change == "persona":
        ctx.persona_id = "other"
    elif change == "privacy":
        rt.chronicle_store.hide_target(ROOM, "member", OWNER)
    elif change == "delete":
        rt.store.delete_evidence(source_id)
    elif change in {"cancel", "correct", "stop"}:
        message = {"cancel": "考试取消了", "correct": "时间改了", "stop": "别再提了"}[change]
        rt.store.add_evidence(EvidenceTurn(ROOM, OWNER, message, persona_id=PID, timestamp=time.time()-20))
    elif change == "disabled":
        rt.config["followup_queue_enabled"] = False
    elif change == "mixed":
        ctx.extra["multi_speaker_ambient"] = True
    elif change == "quoted":
        ctx.extra.update(reply_to_id="x", reply_sender_id="88")
    elif change == "no_learning":
        ctx.extra["no_learning"] = True
    elif change == "two_events":
        plan(rt, "明天下午还有另一场考试")
    out = asyncio.run(rt._before_reply_context(ctx))
    assert not out.extra.get("followup_cue_id")


def test_prefetched_offer_is_read_only_and_rechecked_on_edit(rt):
    cid, source_id = plan(rt)
    ctx = asyncio.run(rt.handle.hub.bus.run_middleware(
        "before_reply_context", turn("刚交卷啦", speculative_prefetch=True), concurrent=True,
    ))
    assert ctx.extra["followup_cue_id"] == cid and ctx.prefetch_valid()
    assert not rt.store.fetchone("SELECT injected_at FROM followup_cues WHERE id=?", (cid,))["injected_at"]
    rt.store.execute("UPDATE evidence SET text='别提了' WHERE id=?", (source_id,))
    assert not ctx.prefetch_valid()


@pytest.mark.parametrize("reply,consumed", [
    ("结果怎么样？", True), ("辛苦啦，还顺利吗？", True), ("考得怎么样？", True),
    ("辛苦啦", False), ("你晚饭吃什么？", False), ("我也会去考试", False),
])
def test_core_carries_owner_and_cue_to_reactive_delivery(rt, tmp_path, reply, consumed):
    cid, _ = plan(rt)
    hub = rt.handle.hub
    core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    store = CoreSessionStore(tmp_path / "core.db")
    store.init()

    async def run():
        sched = CoreDialogueScheduler(handle=core, config=CoreConfig(takeover_all=True), store=store)
        try:
            sess = sched._get_or_create_session(ROOM, group_id="101", persona_id=PID)
            ctx = turn("刚交卷啦")
            await hub.bus.emit("on_turn_ingested", TurnEvent(ROOM, "101", OWNER, "小雨", ctx.trigger_text,
                                                             message_id="t", persona_id=PID))
            ctx = await hub.bus.run_middleware("before_reply_context", ctx, concurrent=True)
            sent = await finalize_sent_reply(
                sched, sess=sess, umo=ROOM, group_id="101", msg_id="t", persona_id=PID,
                vibe_mode=GroupChatMode.FAST_BANTER, routing=RoutingResult(), is_direct=True, is_ongoing=False,
                draft_text="考得怎么样？", sent_segments=[reply], sent_att_records=[], first_sent_ts=time.time(),
                reply_ctx=ctx, platform_msg_ids=["receipt"],
            )
            assert sent.metadata["trigger_sender_id"] == OWNER and sent.metadata["followup_cue_id"] == cid
            row = rt.store.fetchone("SELECT * FROM followup_cues WHERE id=?", (cid,))
            assert row["injected_at"] > 0 and bool(row["consumed_at"]) == consumed
            assert row["status"] == ("consumed" if consumed else "pending")
        finally:
            await sched.close()
            core.dispose()
            store.close()

    asyncio.run(run())
