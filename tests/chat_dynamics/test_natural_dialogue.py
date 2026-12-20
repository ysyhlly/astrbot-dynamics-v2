"""Offline dialogue regressions. All platform calls are intercepted by the test scheduler."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS

import pytest
from test_agency import OTHER, PID, UMO, Agency
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.sdk import ReplyContext, ReplySentEvent
from chat_dynamics.services import conversation as cv
from chat_dynamics.services import group_interaction as gi
from chat_dynamics.services import growth_context as gc
from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.reply_output import public_text
from chat_dynamics.services.social_voice import Plan
from dynamics_memory.services.conversation_trace import lookup


def context(text="我来啦", uid="writer", *, umo=UMO, pid=PID, direct=True, active=True, **extra):
    row = ReplyContext(
        umo,
        umo.split(":")[-1],
        pid,
        text,
        uid,
        "小禾",
        extra={"context_tier": "minimal", "routing": {"explicit_mention": direct}, "tool_profile": "lean", **extra},
    )
    cv.configure(row, {"natural_dialogue_personas": [PID] if active else []})
    return row


def plan(row, *, direct=True, ongoing=False, multi=False, quiet=False, mode="brief"):
    cv.prepare(row, direct=direct, ongoing=ongoing, multi=multi, quiet=quiet, mode=mode)
    return row


@pytest.mark.parametrize(
    "text,scene",
    [
        ("我来啦\n[图片]", "hello"),
        ("好久不见", "hello"),
        ("宝宝宝宝！", "call"),
        ("安安安安♥", "call"),
        ("我明明一直在欸", "correct"),
        ("我说的是我刚才画的，不是你写的", "correct"),
        ("我午饭吃得也不多", "update"),
        ("一个半小时\n的通勤", "update"),
        ("我吃我的小蛋糕", "share"),
        ("妈的，一个25\n算了算了，有就不错了", "settle"),
        ("没中", "loss"),
        ("我想知道怎么找回草稿", ""),
        ("谢谢你能不能帮我看看", ""),
        ("安安帮我改文章", ""),
        ("好吧", "ack"),
        ("我想死", ""),
        ("别拿我开玩笑了", ""),
        ("对不起，和好吧", "reconcile"),
        ("我想笑哈哈", "play"),
    ],
)
def test_intent(text, scene):
    assert cv.scene(text) == scene


@pytest.mark.parametrize(
    "row",
    [
        context(is_private=True),
        context(umo="demo:FriendMessage:101"),
        context(active=False),
        context(pid="else"),
        context(umo="demo:PrivateMessage:101"),
    ],
)
def test_off_by_default_and_group_only(row):
    role = "松弛敏锐有主见、带点冷吐槽与小傲娇\n" + cv._LEGACY_LENGTH
    row.add_block("dynamics_style", cv._LEGACY_STYLE)
    row.extra["conversation_trace"] = {"seen": True}
    plan(row)
    system, user = build_reply_inputs(row, persona_prompt=role)
    assert role in system and cv._LEGACY_STYLE in system and "近期就在" not in user
    assert cv.ground(row, "稀客啊") == "稀客啊"
    assert not cv.active(row)


def test_only_known_instructions_are_projected():
    card = "特定自称与边界\n" + cv._LEGACY_LENGTH + "\n" + cv._DEMO + "\n自定义示范\n安安：[SKIP]"
    row = context()
    row.add_block("dynamics_style", cv._LEGACY_STYLE + "\n自定义提示）")
    row.extra.update(conversation_trace={"seen": True}, _image_context={"text_takes_priority": True})
    plan(row)
    system, user = build_reply_inputs(row, persona_prompt=card)
    assert "特定自称与边界" in system and "自定义示范" in system and "自定义提示" in system
    assert "80%" not in system and "歪楼" not in system
    assert "近期就在本群" in user and "轻松接一句" not in user
    assert cv.ground(row, "稀客，今天居然冒头了") == "来啦"
    assert "时间" in user
    assert "来迟" not in cv.final_hint(plan(context("我来啦")))
    assert cv.ground(plan(context("宝宝宝宝！")), "喊这么甜图什么") == "在呀"
    assert cv.ground(plan(context("宝宝宝宝！"), direct=False), "喊这么甜图什么") == "[SKIP]"
    assert cv.ground(plan(context("我一直在")), "行行行，吾辈记错了还不行") == "啊，弄错了"
    assert cv.ground(plan(context("我一直在")), "是吾辈记岔了，闭嘴吧你") == "是吾辈记岔了"
    assert cv.ground(plan(context("一个半小时")), "好远。回去都十一点了吧？") == "好远。"
    assert cv.ground(plan(context("宝宝宝宝！")), "诶！") == "诶！"
    assert cv.ground(plan(context("老顾客能打折吗哈哈")), "可以，收你五毛") == "可以，收你五毛"


def test_preserve_serious_help_and_quiet():
    for kind in ("support", "listen", "curious", "light", "comfort", "answer"):
        v = Plan(kind, "原来的具体要求")
        assert cv.tune_plan(v, "我来啦", direct=True) is v
    assert not cv.final_hint(plan(context("我来啦"), quiet=True))
    assert not cv.final_hint(plan(context("别再提这个了")))
    assert not cv.final_hint(plan(context("怎么帮我恢复文件"), mode="answer"))
    assert not cv.final_hint(plan(context("我好难受"), mode="support"))
    multi = context("这事后来怎样", multi_speaker_ambient=True)
    multi.extra["conversation_trace"] = {"subject": "写作"}
    assert "写作" not in cv.final_hint(plan(multi, multi=True))
    assert "写作" not in cv.final_hint(plan(context("我来啦")))
    assert "招呼" in cv.final_hint(plan(context("我来啦")))
    assert cv.tune_plan(Plan("banter", "挑一个好笑的点接半句，梗到就停。"), "今天有点冷", direct=True).mode == "casual"
    assert cv.tune_plan(Plan("banter", "好笑"), "真的太好笑哈哈", direct=True).mode == "banter"


@pytest.mark.parametrize(
    "source,visible",
    [
        ("未完成的候选句\n\n另一个候选句\n</think>咦，在呢", "咦，在呢"),
        ("<THINK>草稿\n</THINK>好啊", "好啊"),
        ("<think>中间<analysis>隐藏</analysis>也隐藏</think>只发这句", "只发这句"),
        ("<think>没写完", ""),
        ("<think>草稿</think>", ""),
        ("没写完</think", ""),
        ("<reasoning>草稿</reasoning> 好的", "好的"),
        ("用 `<think>` 和 `</think>` 标记", "用 `<think>` 和 `</think>` 标记"),
        ("“在吗”是这么说的", "“在吗”是这么说的"),
        ("普通聊天，好啊", "普通聊天，好啊"),
        ("<think>草稿</think>[SKIP]", "[SKIP]"),
        ("我输出：甲\n字数10左右", ""),
        ("看下这段\n```html\n<think>示例</think>\n```", "看下这段\n```html\n<think>示例</think>\n```"),
        ("[MEME:abc]", "[MEME:abc]"),
        ("<think>计划</think>正文<think>其他", ""),
        ("草稿</THINK>甲</think>乙", "乙"),
    ],
)
def test_public_text(source, visible):
    assert public_text(source) == visible
    assert public_text(visible) == visible


async def pair(s, text, reply, seconds, *, uid="writer", mid="i1", receipt=None, override=None):
    if receipt is None:
        receipt = "recv-" + mid
    ts = time.time() - seconds
    s.evidence(text, uid, mid, ts)
    meta = {
        "trigger_sender_id": uid,
        "trigger_text": text,
        "trigger_msg_id": mid,
        "is_direct": True,
        "is_ongoing": False,
        "bot_msg_id": "bot" + mid,
        "platform_msg_ids": [receipt] if receipt else [],
        **(override or {}),
    }
    await s.mem._on_reply_sent(ReplySentEvent(UMO, "101", reply, [reply], PID, ts + 4, meta))


def test_continuity_real_store_and_parallel_middleware(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            await pair(s, "我在写小说，开头有一只秘密的松鼠", "后来呢？", 120)
            row = context("终于写完了！")
            facts = lookup(s.mem, row, PID)
            assert facts == {"seen": True, "exchanged": True, "tone": "interested", "subject": "写作", "asked": True}, (
                facts
            )
            row = await s.hub.bus.run_middleware("before_reply_context", row, concurrent=True)
            assert row.extra["conversation_trace"] == facts
            hint = cv.final_hint(plan(row))
            assert "写作" in hint and "下文" in hint and "松鼠" not in hint
            for other in [
                context(uid="third"),
                context(umo=OTHER),
                context(pid="other"),
                context(is_private=True),
                context(multi_speaker_ambient=True),
            ]:
                assert lookup(s.mem, other, other.persona_id) == {}
            assert lookup(s.mem, context("好久不见", direct=False), PID) == {"seen": True}
            assert "subject" not in lookup(s.mem, context("我吃了蛋糕"), PID)
            assert not lookup(s.mem, context("别提这个了"), PID)
            assert not lookup(s.mem, row, PID, now=time.time() + 90000)
            await pair(s, "我指的是画画", "哦，我刚才弄错了", 80, mid="fix")
            facts = lookup(s.mem, context("终于写完了！"), PID)
            assert facts.get("tone") == "reset" and not facts.get("subject")
            s.mem.chronicle_store.hide_target(UMO, "member", "writer")
            assert lookup(s.mem, row, PID) == {}
        finally:
            await s.close()

    asyncio.run(run())


def test_no_unverified_recall(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            await pair(s, "我在写小说", "后来呢？", 180, receipt="")
            await pair(s, "在写小说", "后来呢？", 146, mid="i2", override={"trigger_text": "我在写小说"})
            await pair(s, "我在写小说", "后来呢？", 126, mid="i3", override={"is_direct": False, "is_ongoing": False})
            await pair(s, "我在写小说", "后来呢？", 114, mid="i4", override={"is_private": True})
            await pair(s, "我在写小说", "后来呢？", 103, mid="i5")
            s.mem.store.execute("UPDATE evidence SET hidden=1 WHERE message_id='i5'")
            row = context("终于写完了！")
            assert lookup(s.mem, row, PID) == {"seen": True}
            await pair(s, "写小说", "好耶！", 45, mid="i6")
            assert lookup(s.mem, row, PID).get("tone") == "glad"
            assert "tone" not in lookup(s.mem, row, PID, now=time.time() + 550)
            await pair(s, "别开玩笑了", "好的", 27, mid="stop")
            assert lookup(s.mem, row, PID) == {"seen": True}
        finally:
            await s.close()

    asyncio.run(run())


def test_short_experience_only_if_relevant_and_permitted(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            msg = "我画了一个新的钟楼设计，终于封顶了"
            await pair(s, msg, "钟楼的尖顶好看！", 120)
            q = "你还在画钟楼设计吗"
            assert cv.wants_experience(context(q))
            for row in [
                context("我来啦"),
                context(q, is_private=True),
                context(q, multi_speaker_ambient=True),
                context(q, active=False),
            ]:
                assert not cv.wants_experience(row)

            async def recall(c):
                await gc.reply_context(s.svc, c)
                return "\n".join(c.system_blocks)

            assert "封顶" in await recall(context(q))
            assert "封顶" not in await recall(context(q, active=False))
            assert "封顶" not in await recall(context(q, uid="else"))
            assert "封顶" not in await recall(context(q, umo=OTHER))
            s.mem.chronicle_store.hide_target(UMO, "member", "writer")
            assert "封顶" not in await recall(context(q))
            assert not s.captured and not s.prompts
        finally:
            await s.close()

    asyncio.run(run())


def test_short_group_sampling_is_scoped_and_keeps_model():
    class Provider:
        provider_config = {"custom_extra_body": {"other": True}}

        async def text_chat(self, **kwargs):
            return self.provider_config["custom_extra_body"]

    original = Provider()

    async def fallback(**kw):
        return "fallback"

    async def run():
        row = context("宝宝宝宝", expression_mode="reaction")
        selected = gi.sampling_mode(row)
        assert selected == "dialogue_reaction"
        host = NS(get_provider_by_id=lambda pid: original)
        args = dict(chat_provider_id="localhost/gemma-4-12b-it-qat", prompt="hi", system_prompt="sys")
        result = await gi.generate(host, fallback, args, selected)
        assert result["reasoning_effort"] == "none" and result["other"] and "max_tokens" not in result
        assert original.provider_config == {"custom_extra_body": {"other": True}}
        assert "reasoning_effort" not in await gi.generate(host, fallback, args, "reaction")
        assert await gi.generate(host, fallback, {**args, "chat_provider_id": "other"}, selected) == "fallback"
        assert gi.sampling_mode(context("你好", expression_mode="reaction", is_private=True)) == ""
        assert gi.sampling_mode(context("你好", expression_mode="reaction", active=False)) == "reaction"

    asyncio.run(run())


@pytest.mark.parametrize("prefetch", [True, False])
def test_real_scheduler_filters_before_split_and_records_only_public_text(tmp_path, prefetch):
    async def run():
        sent = []
        contexts = []
        events = []

        async def generate(ctx, decision):
            contexts.append(ctx)
            return "候选一\n\n候选二\n\n控制语句</think>在呢"

        async def observe(e):
            events.append(e)

        hub, sched, store = _make_scheduler(tmp_path, sent_records=sent, reply_generator=generate)

        async def yes(*args):
            return _jev_answers()

        sched.decider.bind_jev_evaluator(yes)
        sched.handle.on("after_reply_sent", observe)
        try:
            assert load_full_core_config(sched)["natural_dialogue_personas"] == []
            save_full_core_config(sched, {"natural_dialogue_personas": [PID]})
            assert sched.runtime_tuning["natural_dialogue_personas"] == [PID]
            assert load_full_core_config(sched)["natural_dialogue_personas"] == [PID]
            sched.runtime_tuning["speculative_prefetch_enabled"] = prefetch
            await sched.ingest_message(
                umo=UMO,
                group_id="101",
                user_id="writer",
                sender_name="甲",
                text="安安安安♥",
                msg_id="x",
                bot_id="bot",
                mentioned_users=["bot"],
                persona_id=PID,
                immediate=True,
            )
            assert [x[2] for x in sent] == ["在呢"]
            assert contexts[0].extra.get("conversation_scene") == "call"
            assert events[0].metadata["natural_group"] and events[0].metadata["conversation_scene"] == "call"
            assert events[0].reply_text == "在呢" and events[0].metadata["draft_text"] == "在呢"
            assert "候选" not in json.dumps(events[0].metadata, ensure_ascii=False)
            assert "候选" not in str(sched._sessions[UMO].dag.get_recent_nodes(3))
            save_full_core_config(sched, {"natural_dialogue_personas": []})
            assert not sched.runtime_tuning["natural_dialogue_personas"]
        finally:
            await sched.close()
            store.close()

    asyncio.run(run())


@pytest.mark.parametrize("text", ["好吧", "嗯嗯", "哦", "知道了", "收到", "行吧"])
def test_ambient_acknowledgement_never_overrides_a_real_addressee(text):
    params = dict(ambient=True, routing=NS(), attachments=[], reply_meta={})
    assert cv.skip_empty_interjection(text, "brief", **params)
    for change in (
        {"routing": NS(ongoing_bot_thread=True)},
        {"routing": NS(explicit_mention=True)},
        {"routing": NS(explicit_reply_to_bot=True)},
        {"routing": NS(vocative_mention=True)},
        {"ambient": False},
        {"attachments": [{"type": "image"}]},
        {"reply_meta": {"reply_to_id": "abc"}},
        {"reply_meta": {"_agency_match": True}},
    ):
        assert not cv.skip_empty_interjection(text, "brief", **{**params, **change})
    assert not cv.skip_empty_interjection(text, "answer", **params)
    assert not cv.skip_empty_interjection(text + "，可我其实有点难过", "brief", **params)


def test_low_information_guard_is_bounded_to_group_and_scene():
    row = plan(context("我吃我的小蛋糕"), direct=False)
    assert cv.ground(row, "深夜吃蛋糕，快乐加倍") == "[SKIP]"
    assert cv.ground(row, "什么口味的呀") == "什么口味的呀"
    assert cv.ground(plan(context("蛋糕让快乐加倍吗？"), mode="answer"), "当然，快乐加倍") == "当然，快乐加倍"
    corrected = plan(context("不至于，我午饭吃的也不多"))
    assert "靠零食" not in cv.ground(corrected, "那就是一天就靠零食撑着呗")
    assert "一顿" not in cv.ground(corrected, "那你一天就吃一顿？还挺能省")
    corrected.history = [{"user_id": "other", "text": "我平时吃一顿"}]
    assert "一顿" not in cv.ground(corrected, "那你一天就吃一顿？")
    corrected.history = [{"user_id": "writer", "text": "我平时吃一顿"}]
    assert cv.ground(corrected, "那你说的一顿呢") == "那你说的一顿呢"
    assert cv.ground(plan(context("我说的是画画")), "啊吾辈搞错了，那加个窗户试试？") == "啊吾辈搞错了"
    assert (
        cv.ground(plan(context("我说的是画画，怎么改？")), "啊吾辈搞错了，那加个窗户试试？")
        == "啊吾辈搞错了，那加个窗户试试？"
    )
    assert cv.ground(corrected, "还以为吾辈猜对了") == "还以为吾辈猜对了"
    assert cv.ground(plan(context("我来啦")), "你好\n\n或者：\n\n晚上好") == "你好"
    assert public_text("方案甲\n或者：\n方案乙") == "方案甲\n或者：\n方案乙"
    assert cv.ground(plan(context("算了算了，有就不错了")), "嗯，早点睡吧") == "嗯"
    assert cv.ground(plan(context("我来啦")), "[MEME:test]") == "[MEME:test]"


def test_historical_drafts_never_enter_reply_prompt():
    row = context("这句话怎么理解")
    row.history = [
        {"is_bot": True, "text": "候选一</think>可见答案"},
        {"is_bot": False, "text": "人类说的 <think> 示例"},
    ]
    row.extra.update(reply_to_bot=True, reply_text="候选二</think>引用的回答")
    _, user = build_reply_inputs(row)
    assert "候选" not in user and "人类说的 <think> 示例" in user
    assert "可见答案" in user and "引用的回答" in user


def test_proactive_sanitize_before_splitting(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            result = await s.sched.send_proactive_outreach(
                umo=UMO, group_id="101", persona_id=PID, text="草稿\n\n选一个</think>只有这句"
            )
            assert result["sent"] and [r["text"] for r in s.captured] == ["只有这句"]
            bad = await s.sched.send_proactive_outreach(umo=UMO, group_id="101", persona_id=PID, text="<think>未完成")
            assert not bad["sent"] and len(s.captured) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_staged_middleware_cannot_restore_private_draft(tmp_path):
    async def run():
        sent = []

        async def gen(ctx, decision):
            return "正常回答"

        async def taint(draft):
            draft.text = "候选细节\n\n模拟内部标记</think>最终可公开"
            return draft

        _, sched, store = _make_scheduler(tmp_path, sent_records=sent, reply_generator=gen)

        async def yes(*args):
            return _jev_answers()

        sched.decider.bind_jev_evaluator(yes)
        sched.handle.use("after_reply_draft", taint)
        try:
            await sched.ingest_message(
                umo=UMO,
                group_id="101",
                user_id="writer",
                sender_name="甲",
                text="好久不见",
                msg_id="x",
                bot_id="bot",
                mentioned_users=["bot"],
                persona_id=PID,
                immediate=True,
            )
            assert [x[2] for x in sent] == ["最终可公开"]
        finally:
            await sched.close()
            store.close()

    asyncio.run(run())
