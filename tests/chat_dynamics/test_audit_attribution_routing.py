"""Admission and topic ownership with synthetic platform events and deterministic votes."""

import asyncio
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.models import (
    CoreConfig,
    DebounceItem,
    DebounceResult,
    DecisionInput,
    GroupChatMode,
    RoomTelemetrics,
    RoutingResult,
)
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services import CoreDialogueScheduler, ingress, recipient_route, threadlm_route
from chat_dynamics.services.decider import BuiltinParticipationDecider
from chat_dynamics.services.decision_codec import build_decision_state
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.host_adapter import extract_event_fields
from chat_dynamics.services.recipient_candidates import answer_shape, prepare
from chat_dynamics.services.room_rhythm import plan_batch_turns
from chat_dynamics.services.topic_history import select_history
from chat_dynamics.services.tuning_sync import resolve_batch_dag_node
from chat_dynamics.store import CoreSessionStore

ROOM = "local:GroupMessage:room"
NAMES = ("安安",)


def add(dag, mid, uid, text, ts, *, name="", reply="", mentions=(), **meta):
    return dag.add_message(
        msg_id=mid, user_id=uid, sender_name=name or uid, text=text, timestamp=ts, reply_to_id=reply,
        mentioned_users=list(mentions), is_bot=uid == "bot", metadata=meta,
    )


def exchange(dag, ts=1):
    add(dag, "q", "a", "给我发张图吧", ts)
    add(dag, "sticker", "bot", "[图片]", ts + 1, reply="q", is_sticker=True)
    add(dag, "peer", "b", "我也发一张", ts + 2, name="小明")


def decision_input(route, text):
    return DecisionInput(
        umo=ROOM, group_id="room", user_id="a", sender_name="甲", text=text, msg_id="m", persona_id="p",
        vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(), routing=route, bot_names=NAMES,
        explicit_mention=route.explicit_mention, vocative_mention=route.vocative_mention,
        explicit_reply_to_bot=route.explicit_reply_to_bot, ongoing_bot_thread=route.ongoing_bot_thread,
    )


@pytest.mark.parametrize(
    ("text", "target", "recipient"),
    [
        ("小明，哈哈你那张图笑死我了", "other", "peer_call"),
        ("大家，笑死我了", "other", "public"),
        ("另一个问题，谁有图", "other", "public"),
        ("哈哈", "target", "ongoing"),
        ("安安，哈哈你那张图笑死我了", "direct", "bot_call"),
    ],
)
def test_l01_feedback_precedes_flush_but_respects_the_same_addressee(text, target, recipient):
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    node = add(dag, "m", "a", text, 4)
    incoming = router.feedback_target(dag, node, bot_id="bot", direct=recipient == "bot_call")
    base, _, _ = router.route_deterministic(dag, node, bot_id="bot", bot_names=NAMES)
    plan = prepare(dag, node, base, bot="bot", names=NAMES)
    route = recipient_route.commit(dag, node, base, plan, now=5)
    assert plan.result.source == recipient
    assert route.bot_is_addressee == (target != "other")
    if recipient == "peer_call":
        assert route.addressee_ids == ("b",)
    assert incoming == ({"kind": "other"} if target == "other" else {"kind": target, "message_id": "sticker"})


@pytest.mark.parametrize("text", ["小明说过这张图很好笑", "“小明，你那张图笑死我了”", "哈哈"])
def test_l01_no_switch_for_reported_name_and_exact_bot_receipts(text):
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    node = add(dag, "m", "a", text, 4)
    assert router.feedback_target(dag, node, bot_id="bot", direct=False)["kind"] == "target"
    quoted = add(dag, "n", "a", "小明，看看", 5, reply="sticker")
    assert router.feedback_target(dag, quoted, bot_id="bot", direct=False)["kind"] == "exact"


@pytest.mark.parametrize("text", ["小明，哈哈你发的图", "大家，哈哈你们看"])
def test_l01_rapid_fragments_cannot_revive_an_exchange_before_commit(text):
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    switched = add(dag, "m", "a", text, 4)
    assert router.feedback_target(dag, switched, bot_id="bot", direct=False)["kind"] == "other"
    more = add(dag, "more", "a", "笑死我了", 5)
    assert router.feedback_target(dag, more, bot_id="bot", direct=False)["kind"] == "background"
    assert not router.route_deterministic(dag, more, bot_id="bot")[0].ongoing_bot_thread


@pytest.mark.parametrize(("recipient", "score", "ongoing"), [("b", 0.82, False), ("bot", 0.82, True), ("b", 0.2, True)])
def test_l03_joint_attribution_recomputes_followup_and_fallback(recipient, score, ongoing):
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    node = add(dag, "m", "a", "你那张图好好笑", 4)
    base, topics, history = router.route_deterministic(dag, node, bot_id="bot")
    assert base.ongoing_bot_thread
    answer = dict(topic="UNKNOWN", recipient_status="MATCH", recipient_confidence=score, recipients=[recipient])
    chat = AsyncMock(return_value=json.dumps(answer))
    route = asyncio.run(router.attribute_out_of_lock(
        base=base, text=node.text, author_id="a", bot_id="bot", candidates=topics,
        history=history, backend="llm", llm=NS(chat=chat),
    ))
    chat.assert_awaited_once()
    assert route.addressee_ids == (("bot",) if ongoing else ("b",))
    assert route.ongoing_bot_thread is route.bot_is_addressee is ongoing
    inp = decision_input(route, node.text)
    assert asyncio.run(BuiltinParticipationDecider(None).decide(inp)).should_reply is ongoing
    assert bool(build_decision_state(inp)["routing"].get("ongoing")) is ongoing


def test_l03_a_joint_audience_does_not_reuse_an_exclusive_bot_continuation():
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    node = add(dag, "m", "a", "你们两个人觉得怎么样？", 4)
    base, topics, history = router.route_deterministic(dag, node, bot_id="bot")
    answer = dict(topic="UNKNOWN", recipient_status="MATCH", recipient_confidence=0.89, recipients=["b", "bot"])
    chat = AsyncMock(return_value=json.dumps(answer))
    result = asyncio.run(router.attribute_out_of_lock(
        base=base, text=node.text, author_id="a", bot_id="bot", candidates=topics,
        history=history, backend="llm", llm=NS(chat=chat),
    ))
    assert result.addressee_ids == ("b", "bot") and result.bot_is_addressee and not result.ongoing_bot_thread


class AtAll:
    pass


class At:
    def __init__(self, target):
        self.qq = target


def event(components, text="明天停电通知"):
    return NS(
        message_str=text, message_obj=NS(message_id="m", message=components, message_str=text),
        is_at_or_wake_command=True, unified_msg_origin=ROOM, get_group_id=lambda: "room",
        get_self_id=lambda: "bot", get_sender_id=lambda: "a", get_sender_name=lambda: "甲",
        get_messages=lambda: components,
    )


@pytest.mark.parametrize("component", [AtAll(), At("all")])
def test_l04_at_all_survives_host_ingress_dag_and_decision(tmp_path, monkeypatch, component):
    async def run():
        hub, store = DynamicsHub(), CoreSessionStore(tmp_path / "core.db")
        store.init()
        scheduler = CoreDialogueScheduler(
            handle=hub.register_extension("chat_dynamics", "2"), store=store,
            config=CoreConfig(takeover_all=True, bot_names=list(NAMES), shadow_mode=True),
        )
        scheduler.router.threadlm_enabled = False
        session = scheduler._get_or_create_session(ROOM, group_id="room", persona_id="p", bot_id="bot")
        exchange(session.dag, time.time() - 5)
        turns, inputs = [], []
        hub.register_extension("audit", "2").on("on_turn_ingested", turns.append)
        ingest_message = scheduler.ingest_message

        async def immediate(**kwargs):
            kwargs.update(dispatch_async=False, immediate=True)
            return await ingest_message(**kwargs)

        async def decide(inp, _mid):
            inputs.append(inp)
            return await scheduler.decider.decide(inp)

        monkeypatch.setattr(scheduler, "ingest_message", immediate)
        monkeypatch.setattr(scheduler, "_invoke_decider", decide)
        monkeypatch.setattr(ingress.ha, "resolve_persona", AsyncMock(return_value=("p", "")))
        plugin = NS(
            scheduler=scheduler, context=NS(), _start_idle_pump=lambda: None,
            web_host=NS(usage_policy=NS(note_message=lambda *args: None)),
        )
        try:
            await ingress.ingest(plugin, event([component]))
            assert len(turns) == len(inputs) == 1
            turn, inp = turns[0], inputs[0]
            assert turn.metadata["at_all"] and not turn.mentions_bot and not turn.metadata["mentioned_ids"]
            assert turn.metadata["feedback_target"] == {"kind": "other"}
            assert session.dag.nodes["m"].metadata["at_all"]
            assert inp.metadata["at_all"] and build_decision_state(inp)["conversation"]["at_all"]
            assert inp.routing.trace["recipient"]["source"] == "at_all"
            assert not inp.routing.addressee_ids and not inp.routing.bot_is_addressee
            assert not inp.ongoing_bot_thread and not session.last_decision.should_reply
            later = add(session.dag, "later", "a", "请提前安排", time.time() + 1)
            assert not scheduler.router.route_deterministic(session.dag, later, bot_id="bot")[0].ongoing_bot_thread
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_l04_broadcast_flag_stays_with_merged_announcement_and_out_of_a_direct_request():
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    first = add(dag, "notice", "a", "明天停电", 4, at_all=True)
    second = add(dag, "detail", "a", "提前安排", 5)

    def batch(*nodes):
        items = [
            DebounceItem(n.text, None, n.timestamp, msg_id=n.msg_id, user_id="a", mentioned_users=n.mentioned_users)
            for n in nodes
        ]
        turn = DebounceResult(ROOM, "a", "", items)
        plan = plan_batch_turns(turn, bot_id="bot", bot_names=NAMES, dag=dag)[0]
        node, _, _, meta = resolve_batch_dag_node(dag, plan, turn, bot_id="bot", now=7)
        return router.route_deterministic(dag, node, bot_id="bot", bot_names=NAMES)[0], meta, plan

    route, meta, plan = batch(first, second)
    assert plan.primary_item.msg_id == "detail" and meta["at_all"]
    assert not route.ongoing_bot_thread and not route.bot_is_addressee
    direct = add(dag, "direct", "a", "帮忙看一下", 6, mentions=["bot"])
    route, meta, plan = batch(first, direct)
    assert route.explicit_mention and not meta.get("at_all")
    assert [it.msg_id for it in plan.target_items] == ["direct"]


@pytest.mark.parametrize("people", [[], ["bot"], ["b"]])
def test_l04_broadcast_does_not_synthesize_or_erase_individual_mentions(people):
    fields = extract_event_fields(event([AtAll(), *(At(uid) for uid in people)]), bot_id="bot")
    assert fields["at_all"] and fields["mentioned_users"] == fields["mentioned_ids"] == people
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    exchange(dag)
    node = add(dag, "m", "a", "安安，明天停电通知", 4, mentions=people, at_all=True)
    base, topics, history = router.route_deterministic(dag, node, bot_id="bot", bot_names=NAMES)
    assert base.addressee_ids == tuple(people)
    assert base.bot_is_addressee == ("bot" in people)
    assert not base.vocative_mention and not base.ongoing_bot_thread
    if not people:
        chat = AsyncMock()
        out = asyncio.run(router.attribute_out_of_lock(
            base=base, text=node.text, author_id="a", bot_id="bot", candidates=topics, history=history,
            backend="llm", llm=NS(chat=chat),
        ))
        assert not out.bot_is_addressee
        chat.assert_not_awaited()


@pytest.mark.parametrize(("threshold", "action", "reply"), [(95, "reply", False), (40, "reply", True), (30, "ignore", False)])
def test_l05_name_threshold_and_explicit_ignore_cannot_be_promoted_by_ambient_calibration(threshold, action, reply):
    async def jev(_state, questions):
        choices = dict(action=action, reason="addressed_question", state="casual", length="normal")
        return {
            "join": {"type": "noul", "noul": 0.4},
            **{
                key: dict(type="choice", choice=value, confidence=1.0,
                          probabilities={v: float(value == v) for v in questions[key]["criteria"]})
                for key, value in choices.items()
            },
        }

    judge = BuiltinParticipationDecider(None, name_reply_threshold=threshold, jev_evaluator=jev)
    called = decision_input(RoutingResult(vocative_mention=True, bot_is_addressee=True), "安安，今晚吃火锅还是烧烤好呢？")
    result = asyncio.run(judge.decide(called))
    assert result.backend == "builtin:jev" and result.should_reply is reply
    ambient = decision_input(RoutingResult(), "今晚吃火锅还是烧烤好呢？")
    ordinary = asyncio.run(judge.decide(ambient))
    assert ordinary.should_reply is (action == "reply")
    assert ordinary.backend == ("builtin:jev:ambient_calibrated" if action == "reply" else "builtin:jev")


@pytest.mark.parametrize(("text", "parent"), [
    ("十八点三十分", "time"), ("18点30", "time"), ("18:30", "time"),
    ("8：05", "time"), ("明天18:30出发", "time"), ("1830", "price"),
])
def test_l12_time_and_price_link_to_their_own_questions_with_a_stubbed_vote(monkeypatch, text, parent):
    dag, router = ConversationDAG(ROOM), ConversationRouter()
    for mid, uid, question, stamp in [("time", "a", "明天几点出发？", 1), ("price", "b", "你显卡买了多少钱？", 2)]:
        q = add(dag, mid, uid, question, stamp)
        dag.assign_topic(q, mid)
        dag.threads.record(q)
    node = add(dag, "m", "c", text, 3)
    base, topics, history = router.route_deterministic(dag, node, bot_id="bot")
    owner = NS(router=router, config=NS(bot_names=NAMES, routing_backend="rerank"))
    sess = NS(dag=dag, bot_id="bot", group_id="room", is_private=False)
    batch = NS(multi_speaker_ambient=False, background_items=[], merged_msg_ids=set(), image_attachments=[])
    plan = recipient_route.prepare_turn(owner, sess, node, batch, base)
    uid = dag.nodes[parent].user_id
    monkeypatch.setattr(threadlm_route, "_predict", lambda *_: threadlm_route.Vote("peer", uid, parent))

    async def rank(_query, docs, **_kw):
        return [dict(index=i, score=0.03) for i in range(len(docs))]

    route = asyncio.run(router.attribute_out_of_lock(
        base=base, text=text, author_id="c", bot_id="bot", candidates=topics, history=history,
        backend="rerank", llm=NS(rerank=rank), recipients=plan, umo=ROOM,
    ))
    out = recipient_route.commit(dag, node, route, plan, now=4)
    if text == "明天18:30出发":
        # This already has a strong lexical match. The supplemental join must not replace it.
        assert out.trace["source"] == "lexical" and "topic_link" not in out.trace
        assert out.trace["recipient"]["source"] == "answer"
    else:
        assert out.trace["topic_link"] == {"kind": "answer", "parent": parent, "via": []}
    assert out.topic_id == parent and out.addressee_ids == (uid,)
    assert not node.reply_to_id and not node.parent_ids and not out.bot_is_addressee
    assert [row["id"] for row in select_history([], dag, out, "m", "c", 4)] == [parent]


@pytest.mark.parametrize("text", ["25:30", "18:75", "18:30？", "18:30，250元", "明天18:30，2500"])
def test_l12_invalid_ambiguous_or_question_is_not_a_clock_answer(text):
    assert not answer_shape("几点出发？", text)
    assert not answer_shape("你买了多少钱？", text)


@pytest.mark.parametrize("text", ["原价：2500", "到手价:99", "250元", "1280"])
def test_l12_an_amount_after_a_label_still_answers_a_price_question(text):
    assert answer_shape("你买了多少钱？", text)
    assert not answer_shape("几点出发？", text)
