"""Exercise the actual choice, claim and paced delivery paths without an external sender."""
import asyncio

import pytest
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene
from test_reading_openers import prepare

from chat_dynamics.models import PacedPlan, PacedSegment
from chat_dynamics.services.autonomy_decision import build_speak_prompt, clean_draft
from chat_dynamics.services.autonomy_delivery import repeated_topic


def test_short_interest_cannot_be_recycled_but_unrelated_topics_still_work():
    unanswered = ["阳台种薄荷应该很香"]
    assert repeated_topic("薄荷", unanswered)
    assert not repeated_topic("想养一盆风信子", unanswered)


@pytest.mark.parametrize("draft", [
    "回给刚才问视频生成的那个", "刚才有人问语音视频生成怎么做。",
    "语音视频生成的话，直接传音频就行", "你可以把声音放进视频里。",
    "我试过语音视频生成，效果挺好。", "答应你的视频生成教程整理好了。",
    "吾辈用过语音视频生成工具。", "语音视频生成还挺有趣，不过",
    "我喜欢纸船，尤其是折起来的时候。", "我看过语音视频生成的教程。",
])
def test_spontaneous_rejects_unsupported_drafts(draft):
    intent = {"source": "spontaneous", "draft_text": "对语音视频生成有点好奇"}
    assert not clean_draft(draft, intent=intent, prior=[])[0]


@pytest.mark.parametrize("draft", [
    "要是能用声音生成视频，我想给猫配音。",
    "我没用过视频生成工具，倒是好奇猫叫能生成什么。",
    "我想试试生成一段只有海浪的视频。",
])
def test_thinking_about_technology_does_not_require_a_question(draft):
    intent = {"source": "spontaneous", "draft_text": "对语音视频生成有点好奇"}
    assert clean_draft(draft, intent=intent, prior=[]) == (draft, "")


def test_deferred_thought_is_not_a_conversation_or_an_activity():
    _, prompt = build_speak_prompt(
        state={}, clock={"activity_label": "浇花"}, thought="临时编的提问", group_id="101",
        intent={"source": "spontaneous", "draft_text": "想养薄荷"},
        recent_lines=["谁要视频教程"], prior_openers=["旧开场"],
    )
    assert "想养薄荷" in prompt and "不必提问" in prompt
    assert not any(v in prompt for v in ("浇花", "临时编的提问", "谁要视频教程", "旧开场"))


@pytest.mark.parametrize("source,draft,reason", [
    ("spontaneous", "刚才有人问游戏怎么打卡", "detached_opener"),
    ("spontaneous", "想吃一碗葱油面", "off_topic"),
    ("spontaneous", "[SKIP]", "generation_skipped"),
    ("reading", "语音视频生成的话，直接上传就行", "detached_opener"),
    ("reading", "好喜欢用游戏手柄玩赛车。", "off_topic"),
    ("memory", "上次的电脑修好了。", "unsupported_experience"),
    ("memory", "电脑修理肯定顺利结束了。", "unconfirmed_outcome"),
])
def test_rejection_never_sends_or_consumes(tmp_path, source, draft, reason):
    async def run():
        s = Scene(tmp_path)
        try:
            if source == "reading":
                prepare(s)
            if source == "memory":
                cue = s.cue()
                s.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            s.draft = draft
            result = await s.run()
            assert result["reason"] == reason, result
            assert not s.captured and len(s.prompts) == 2
            assert not s.svc.repo.pending_outcomes_for_umo(UMO)
            if source == "memory":
                assert s.mem.store.fetchone("SELECT status FROM followup_cues WHERE id=?", (cue,))["status"] == "pending"
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("memory", [True, False])
def test_idle_opening_or_real_followup_stays_whole(tmp_path, memory):
    async def run():
        s = Scene(tmp_path)
        try:
            if memory:
                s.cue()
                s.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
                parts = ["上次那台电脑", "后来修好了吗？"]
            else:
                s.decision["new_thought"] = "想养一盆薄荷"
                parts = ["想养一盆薄荷，", "光想想就觉得清凉。"]
            s.draft = "\n".join(parts)
            caps = []

            async def split(**kw):
                caps.append(kw.get("max_fragments"))
                return PacedPlan([PacedSegment(x) for x in parts], backend="custom")

            s.sched._invoke_pacer = split
            result = await s.run()
            assert result["action"] == "speak" and result["llm_calls"] == 2
            assert caps == [1] and [item["text"] for item in s.captured] == [" ".join(parts)]
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("room,outcome,blocked", [
    (UMO, "ignored", True), (UMO, "negative", True), (UMO, "replied", False), (OTHER, "ignored", False),
])
def test_unanswered_topic_is_room_local(tmp_path, room, outcome, blocked):
    async def run():
        s = Scene(tmp_path)
        try:
            repo = s.svc.repo
            at = s.now - 8 * 3600
            repo.insert_cycle(cycle_id="old", persona_id=PID, started_at=at, mode="live")
            repo.finish_cycle("old", umo=room, action="speak", draft_text="薄荷盆栽摆在窗台肯定好看")
            repo.add_outcome("old", room, "old_id", at, at + 300, detail={})
            repo.finish_outcome("old", outcome, now=at + 301)
            s.decision["new_thought"] = "想试试养薄荷盆栽"
            s.draft = "喜欢薄荷盆栽的清香"
            result = await s.run()
            assert result["reason"] == ("unanswered_topic" if blocked else "sent"), result
            assert len(s.prompts) == (1 if blocked else 2)
            assert bool(s.captured) != blocked
            assert all("窗台" not in prompt for _, prompt in s.prompts)
        finally:
            await s.close()
    asyncio.run(run())
