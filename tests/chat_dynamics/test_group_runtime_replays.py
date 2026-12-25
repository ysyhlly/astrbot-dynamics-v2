"""End-to-end local regressions for group participation and delivery failures."""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.sdk import LLMGateway, ReplyContext
from chat_dynamics.services import conversation as cv
from chat_dynamics.services.conversation_dag import ConversationDAG
from chat_dynamics.services.graph_identity import match_bot_call
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from chat_dynamics.services.provider_failure import ProviderAuthError, auth_failure
from chat_dynamics.services.social_voice import Plan, _shape, _variation

ROOM = "qq:GroupMessage:42"


def opener(*, text="这个是回复哪条哦", now=111, person="p", quoted="q", who="bot", meta=None, mentions=()):
    ctx = ReplyContext(ROOM, "42", person, text, "u", "小禾", extra={"natural_group": True})
    dag = ConversationDAG(ROOM)
    dag.add_message(msg_id="q", user_id="bot", sender_name="安安", text="让语音来指挥运镜会怎样？",
                    is_bot=True, timestamp=100, metadata={"own_topic": True, "opener_persona": "p", **(meta or {})})
    dag.add_message(msg_id="t", user_id="u", sender_name="小禾", text=text, timestamp=110,
                    reply_to_id=quoted, mentioned_users=list(mentions), metadata={"reply_sender_id": who})
    cv.link_opener(ctx, dag, "t", now=now)
    return ctx


@pytest.mark.parametrize("q", ["这个是回复哪条哦", "安安你刚才回谁呢", "在跟谁聊啊", "刚才谁问你的？"])
def test_opener_link_and_correction(q):
    ctx = opener(text=q, mentions=["bot"])
    assert "自己主动分享" in build_reply_inputs(ctx)[1]
    assert "自己想" not in cv.ground(ctx, "没有回谁呀，刚好想到了")
    assert cv.ground(ctx, "回给刚才问视频的那个。") == "刚才只是想聊聊这个呀。"
    assert cv.ground(ctx, "[SKIP]") == "[SKIP]"


@pytest.mark.parametrize("kwargs", [
    {"quoted": ""}, {"quoted": "none"}, {"meta": {"own_topic": False}}, {"person": "y"},
    {"meta": {"recalled": True}}, {"who": "other"}, {"now": 1000000}, {"mentions": ["other"]},
    {"text": "别再说了"}, {"meta": {"deleted": True}},
])
def test_do_not_attribute_other_speech(kwargs):
    ctx = opener(**kwargs)
    assert not cv.final_hint(ctx)
    assert cv.ground(ctx, "回给刚才问问题的那位") == "回给刚才问问题的那位"


def test_opener_ordinary_followup_preserves_voice_and_reset():
    ctx = opener(text="语音跟手势哪种好？")
    assert cv.ground(ctx, "跟刚才那种比，更喜欢语音") == "跟刚才那种比，更喜欢语音"
    cv.configure(ctx, {})
    assert not cv.final_hint(ctx) and not ctx.extra.get("own_opener")


def test_recent_shapes_are_not_a_ban_on_personal_pronouns():
    recent = [_shape(x) for x in ("吾辈就怕错过", "好哇", "我还挺喜欢这个的")]
    assert "先讲自己的感受" in _variation(recent)
    assert "先讲自己的感受" in cv.tune_plan(Plan("casual", _variation(recent)), "早安", direct=True).hint
    assert "先讲自己的感受" not in _variation([_shape("那吾辈就来啦"), _shape("看吾辈的")])
    assert "先讲自己的感受" not in _variation([{**_shape("你好"), "self_lead": False}])
    assert "先讲自己的感受" not in _variation(recent + [_shape("好")] * 4)


@pytest.mark.parametrize(("s", "ok"), [
    ("安安会玩那个游戏吗", True), ("安安会不会做饭？", True), ("安安会写推理小说么", True),
    ("安安会玩这个游戏", False), ("听说安安会玩吗", False), ("“安安会画吗”", False),
    ("安安会参加活动吗", False), ("安安的同桌会玩吗", False),
])
def test_name_plus_ability_question(s, ok):
    assert bool(match_bot_call(s, ["安安"])) is ok


def test_auth_is_classified_without_resending_or_leaking(caplog):
    class Host:
        config = {"provider_settings": {"fallback_chat_models": ["other"]}}

        async def llm_generate(self, chat_provider_id, **kwargs):
            calls.append(chat_provider_id)
            raise RuntimeError("Error code: 401 oauth token_revoked never-print-this")

    calls, records = [], []
    llm = LLMGateway()
    llm.set_usage_listener(records.append)
    bind_host_llm_gateway(Host(), llm, lambda: NS(reply_provider="current"))
    with pytest.raises(ProviderAuthError, match="401 upstream_authorization_revoked"):
        asyncio.run(llm.chat("test", provider_id="current"))
    assert calls == ["current"] and len(records) == 1 and not records[0].ok
    assert "never-print-this" not in caplog.text + records[0].error
    assert "401" in records[0].error
    assert auth_failure(RuntimeError("spent 401 ms")) is None
    assert auth_failure(TimeoutError("timeout after 401 seconds")) is None


def test_failure_not_misclassified_as_social_silence(tmp_path):
    async def run():
        async def fail(ctx, decision):
            raise ProviderAuthError("upstream_authorization_revoked")

        async def approve(*_):
            return _jev_answers(join=.95, action="reply", confidence=.94)

        sent = []
        _, scheduler, store = _make_scheduler(tmp_path, reply_generator=fail, sent_records=sent)
        scheduler.decider.bind_jev_evaluator(approve)
        try:
            await scheduler.ingest_message(umo=ROOM, group_id="42", user_id="u", sender_name="小禾",
                                           text="帮我想个办法", msg_id="failed", mentioned_users=["bot"],
                                           bot_id="bot", immediate=True)
            row = store.fetchone("SELECT * FROM decision_snapshots WHERE umo=? AND msg_id='failed'", (ROOM,))
            assert row and row["action"] == "generation_failed"
            outcome = json.loads(row["decision_json"])
            assert outcome["planned_action"] in ("reply", "acknowledge")
            assert not outcome["generated"] and not outcome["should_reply"] and "routing" in outcome
            assert store.recent_decisions(umo=ROOM, limit=1)[0]["reason"] == "reply_error:upstream_authorization_revoked"
            assert len(sent) <= 1 and all(v[3].get("fallback_notice") for v in sent)
        finally:
            await scheduler.close()
            store.close()
    asyncio.run(run())


def test_shared_catchphrase_requires_reciprocity_and_expires():
    from chat_dynamics.services.group_interaction import learn_member, member_hint

    state = {}
    learn_member(state, "one", "他说最后一把", "最后一把", 10000)
    learn_member(state, "one", "最后一把了", "好啊", 11000)
    assert not member_hint(state, "one", "最后一把", 34000)
    learn_member(state, "one", "真的是最后一把", "最后一把？", 34000)
    assert "最后一把" not in member_hint(state, "one", "最后一把", 34001)
    assert "最后一把" not in member_hint(state, "two", "最后一把", 60000)
    assert "最后一把" not in member_hint(state, "one", "谁说最后一把的？", 60000)
    assert "最后一把" in member_hint(state, "one", "最后一把就睡", 60000)
    assert "最后一把" not in member_hint(state, "one", "最后一把", 800000)
    learn_member(state, "one", "别开玩笑", "", 60001)
    assert "最后一把" not in member_hint(state, "one", "最后一把", 60100)


def test_agent_auth_failure_never_retries_with_chat_or_staged_side_effect(monkeypatch):
    from chat_dynamics.services import host_adapter as adapter

    async def run(staged):
        calls, records = [], []
        ev = NS(_has_send_oper=False)
        ctx = ReplyContext(ROOM, "42", "p", "测试", "u", "小禾", extra={"event": ev})
        monkeypatch.setattr(adapter, "_reply_tools", lambda *a: (None, True))

        async def agent(**kwargs):
            calls.append("agent")
            ev._has_send_oper = staged
            raise RuntimeError("HTTP 401 token_invalidated never-print-this")

        async def chat(*a, **kw):
            calls.append("chat")
            return "incorrect retry"

        llm = NS(chat=chat, record_usage=lambda **kwargs: records.append(kwargs))
        job = adapter._generate_prepared(NS(tool_loop_agent=agent), llm, ctx, "primary", None,
                                         "", "", "test", [], False, 3, [])
        if staged:
            assert await job == ""
        else:
            with pytest.raises(ProviderAuthError):
                await job
        assert calls == ["agent"] and "never-print-this" not in records[0]["error"]
    asyncio.run(run(False))
    asyncio.run(run(True))


def test_autonomy_receipt_to_real_scheduler_and_grounded_answer(tmp_path):
    from test_autonomy_live_regressions import PID, UMO, Scene

    async def run():
        scene = Scene(tmp_path)
        try:
            scene.sched.runtime_tuning.update(natural_dialogue_personas=[PID])
            seen = []

            async def respond(ctx, decision):
                seen.append(build_reply_inputs(ctx)[1])
                return "回给刚才问视频生成的那个。"

            scene.sched._reply_generator = respond
            sess = scene.sched._get_or_create_session(UMO, group_id="101", is_private=False, persona_id=PID, bot_id="bot")
            sess.last_activity = scene.now - 1500
            outcome = await scene.run()
            assert outcome["action"] == "speak", outcome.get("reason")
            dag = scene.sched._sessions[UMO].dag
            assert dag.nodes["platform-1"].metadata["own_topic"]
            await scene.sched.ingest_message(
                umo=UMO, group_id="101", persona_id=PID, user_id="speaker", sender_name="小禾", bot_id="bot",
                msg_id="in_reply", text="这个是回复哪条哦", reply_to_id="platform-1", immediate=True,
                mentioned_users=["bot"],
            )
            assert seen and "自己主动分享" in seen[0]
            assert len(scene.captured) == 2
            assert "刚才问" not in scene.captured[-1]["text"]
        finally:
            await scene.close()
    asyncio.run(run())


def test_affect_transits_actual_mention_pipeline_and_apology(tmp_path):
    from dynamics_world.runtime import DynamicsWorldRuntime

    async def run():
        seen = []

        async def respond(ctx, decision):
            seen.append([s for s in ctx.system_blocks if "world_social_aftereffect" in s])
            return "聊点别的。"

        hub, sched, store = _make_scheduler(tmp_path, reply_generator=respond)
        world = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"persona_id": "p"})
        try:
            for i, (uid, text) in enumerate([
                ("a", "你就是个废物"), ("b", "早上好"), ("a", "你在吗"), ("a", "对不起，我刚才说重了。"),
            ]):
                await sched.ingest_message(
                    umo=ROOM, group_id="42", persona_id="p", user_id=uid, sender_name="群友", text=text,
                    msg_id=f"msg{i}", mentioned_users=["bot"], bot_id="bot", immediate=True,
                )
            assert len(seen) == 4
            assert seen[0] and not seen[1] and seen[2] and "道歉" in str(seen[3])
        finally:
            await sched.close()
            world.dispose()
            store.close()
    asyncio.run(run())


def test_no_penalty_for_followups_or_interests_in_a_busy_room():
    ctx = ReplyContext(ROOM, "42", "p", "又是这句", "u", "小禾", extra={"natural_group": True, "expression_mode": "casual"})
    dag = ConversationDAG(ROOM)
    for n in range(2):
        assert not cv.room_hint(ctx, dag, now=120)
        dag.add_message(msg_id=str(n), user_id="bot", sender_name="安安", text="前一回合", is_bot=True, timestamp=100+n)
    assert "[SKIP]" in cv.room_hint(ctx, dag, now=120)
    assert not cv.room_hint(ctx, dag, now=200)
    ctx.extra["routing"] = {"ongoing_bot_thread": True}
    assert not cv.room_hint(ctx, dag, now=120)
    ctx.extra["routing"] = {}
    for s in ("有人知道怎么办吗？", "好难过，想求助", "别拿我开玩笑", "后来我终于过了"):
        ctx.trigger_text = s
        assert not cv.room_hint(ctx, dag, now=120)
    ctx.trigger_text = "今晚在看推理小说"
    assert "不同看法" in cv.room_hint(ctx, dag, now=120)
    ctx.extra["is_private"] = True
    assert not cv.room_hint(ctx, dag, now=120)
