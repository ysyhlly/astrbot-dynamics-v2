"""Group recipient attribution is independent from topic linkage and permission to talk."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import CoreConfig, RoutingResult
from chat_dynamics.sdk import LLMGateway, register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from chat_dynamics.services.recipient_candidates import EDGE, prepare
from chat_dynamics.services.recipient_review import decide, parse, prompt
from chat_dynamics.services.recipient_route import commit, rank_documents, split_scores
from chat_dynamics.store import CoreSessionStore

ROOM = "local:GroupMessage:test"
NAMES = ("安安",)


def add(dag, uid, txt, ts, *, mid="", name="", mention=(), quote="", **extra):
    return dag.add_message(
        msg_id=mid or str(ts),
        user_id=uid,
        text=txt,
        timestamp=ts,
        sender_name=name or uid,
        mentioned_users=list(mention),
        reply_to_id=quote,
        is_bot=uid == "bot",
        metadata=extra,
    )


def group():
    return ConversationDAG(ROOM)


def snapshot(dag, n, router=None):
    router = router or ConversationRouter()
    base, candidates, history = router.route_deterministic(dag, n, bot_id="bot", bot_names=NAMES)
    plan = prepare(dag, n, base, bot="bot", names=NAMES)
    return router, base, candidates, history, plan


async def solve(dag, node, llm=None, *, configure=None, busy=False):
    router, base, topics, history, plan = snapshot(dag, node)
    if configure:
        configure(router, plan)
    route = await router.attribute_out_of_lock(
        base=base,
        text=node.text,
        author_id=node.user_id,
        bot_id="bot",
        history=history,
        candidates=topics,
        backend="rerank",
        llm=llm or LLMGateway(),
        rerank_provider="local_rerank",
        chat_provider="routing-model",
        umo=ROOM,
        recipients=plan,
        busy=lambda: busy,
    )
    out = commit(dag, node, route, plan, now=node.timestamp)
    if out.topic_id:
        dag.assign_topic(node, out.topic_id)
    dag.threads.commit(node, out, bot_id="bot", allow=True)
    return out, plan


def infer(*args, **kwargs):
    return asyncio.run(solve(*args, **kwargs))


def test_two_interleaved_questions_and_interruption():
    d = group()
    a = add(d, "a", "你显卡买了多少钱？", 1)
    b = add(d, "b", "今天晚上打游戏吗？", 2)
    add(d, "c", "刚到家", 3)
    cost = add(d, "d", "两千六，二手的", 4)
    r, p = infer(d, cost)
    assert r.addressee_ids == ("a",) and p.result.evidence == (a.msg_id,)
    assert cost.metadata[EDGE]["active"] and not cost.reply_to_id and not cost.parent_ids
    assert not r.bot_is_addressee and r.topic_id != a.msg_id
    game = add(d, "c", "九点以后可以", 5)
    r, p = infer(d, game)
    assert r.addressee_ids == ("b",) and p.result.evidence == (b.msg_id,)
    assert not r.bot_is_addressee and not game.reply_to_id


@pytest.mark.parametrize(
    ("params", "text", "targets", "kind"),
    [
        ({"mention": ("b",), "quote": "1"}, "他说得对吗", ("b",), "single"),
        ({"mention": ("a", "b", "a")}, "你们两个来吧", ("a", "b"), "multi"),
        ({"mention": ("all",)}, "通知", (), "room"),
        ({"quote": "1"}, "那你准备几点走？", ("a",), "single"),
        ({"quote": "lost", "reply_to_sender_id": "b"}, "那你呢", ("b",), "single"),
        ({"quote": "lost"}, "你来吗？", (), "unknown"),
        ({}, "安安你看这事怎么办？", ("bot",), "single"),
        ({}, "小禾，你几点来？", ("a",), "single"),
        ({}, "小禾说过自己明天会到", (), "unknown"),
        ({}, "“小禾，你几点来？”", (), "unknown"),
        ({}, "大家今晚准备玩什么？", (), "room"),
        ({}, "我刚才写错了，是明天", (), "self"),
        ({}, "哈哈哈", (), "unknown"),
        ({"image_attachments": ["x"]}, "这张图", (), "unknown"),
        ({"multi_speaker_ambient": True}, "两千六", (), "unknown"),
        ({"hidden": True}, "两千六", (), "unknown"),
        ({"recalled": True}, "两千六", (), "unknown"),
    ],
)
def test_direct_and_non_recipient_outcomes(params, text, targets, kind):
    d = group()
    add(d, "a", "先去商店", 1, name="小禾")
    add(d, "c", "今天我也想去", 2)
    node = add(d, "c", text, 3, **params)
    route, plan = infer(d, node)
    assert route.addressee_ids == targets
    assert route.bot_is_addressee == ("bot" in targets)
    assert plan.result.kind == kind
    if params.get("quote") == "1":
        assert plan.quoted == "a" and node.parent_ids == {"1"}
    assert "recipient" not in route.to_dict() and "shortlist" not in json.dumps(route.to_dict())


def test_duplicate_display_names_are_not_a_vocative_and_self_quote_is_separate():
    d = group()
    add(d, "a", "第一件事", 1, name="松鼠")
    add(d, "b", "第二件事", 2, name="松鼠")
    r, p = infer(d, add(d, "c", "松鼠，你有空吗？", 3))
    assert p.result.source != "peer_call" and not r.addressee_ids
    _, q = infer(d, add(d, "c", "我再补充一句", 4, quote="3"))
    assert q.result.kind == "self" and not d.nodes["4"].metadata[EDGE]["active"]


def test_prior_peer_address_outweighs_a_newer_bystander_and_is_volatile():
    d = group()
    add(d, "a", "想问你周六有空吗？", 2, mention=["c"])
    add(d, "b", "去买东西了", 3)
    r, plan = infer(d, add(d, "c", "我可以帮忙", 4))
    assert plan.top[0].line.uid == "a" and r.addressee_ids == ("a",)
    assert not d.nodes["4"].metadata[EDGE]["active"]
    assert not r.bot_is_addressee
    other = ConversationDAG("local:GroupMessage:other")
    assert not infer(other, add(other, "c", "我可以帮忙", 4))[0].addressee_ids
    d.prune(now=9999)
    assert not d.nodes


def test_one_author_cannot_fill_all_slots_older_anchor_survives_and_is_not_a_receipt():
    d = group()
    add(d, "wallet", "显卡花了多少钱？", 1, mention=["c"])
    for i in range(2, 17):
        add(d, str(i % 4), "今天出去骑车看了海" + str(i), i)
    cur = add(d, "c", "两千六，二手的", 17)
    r, p = infer(d, cur)
    assert len(p.rows) == 12 and p.limit == 16
    assert 1 <= len(p.top) == len({x.line.uid for x in p.top}) <= 3
    assert r.addressee_ids == ("wallet",) and r.addressee_confidence >= 0.85
    data, ids = prompt(p)
    assert "显卡" in data and "wallet" not in data and len(ids) <= 3
    assert len(json.loads(data)["历史"]) <= 9
    assert not cur.reply_to_id and not cur.parent_ids and not r.bot_is_addressee


@pytest.mark.parametrize(
    "case", ["distance", "time", "future", "hidden", "merged", "closed", "deleted", "media", "other", "same_time_later"]
)
def test_do_not_offer_unavailable_or_unrelated_anchors(case):
    d = group()
    if case == "same_time_later":
        cur = add(d, "c", "两千六，二手的", 60)
    src = add(
        d,
        "a",
        "显卡花了多少钱？",
        61 if case == "future" else 60 if case == "same_time_later" else 1,
        mid="suspect",
        mention=["other" if case == "other" else "c"],
    )
    if case in {"hidden", "deleted", "merged", "media"}:
        key = {"merged": "merged_into", "media": "image_attachments"}.get(case, case)
        src.metadata[key] = True
    if case == "closed":
        d.assign_topic(src, "finished")
        d.threads.record(src, closing=True)
    if case == "distance":
        for i in range(2, 34):
            add(d, "b", "昨天更新了系统", i)
    if case != "same_time_later":
        cur = add(d, "c", "两千六，二手的", 902 if case == "time" else 60)
    out, plan = infer(d, cur)
    assert "a" not in out.addressee_ids and not any(p.line.mid == "suspect" for p in plan.picks)


def ambiguous():
    d = group()
    add(d, "member_A", "你打算怎么去学校？", 3)
    add(d, "member_B", "你准备吃什么？", 6)
    return d, add(d, "speaker", "坐地铁过去", 7)


def judge(kind="single", ids=(1,), conf=0.94):
    return json.dumps(dict(kind=kind, refs=list(ids), confidence=conf))


class Gateway:
    def __init__(self, raw=None):
        self.raw, self.chats, self.ranks = raw or judge(), [], []

    async def chat(self, payload, **kw):
        self.chats.append((payload, kw))
        if isinstance(self.raw, Exception):
            raise self.raw
        return self.raw

    async def rerank(self, query, docs, **kwargs):
        self.ranks.append((query, docs, kwargs))
        return [{"index": i, "relevance_score": 0.04} for i, v in enumerate(docs)]


def test_ambiguity_goes_to_exactly_one_bounded_call_with_scoped_choices():
    d, n = ambiguous()
    gw = Gateway()
    r, p = infer(d, n, gw)
    assert len(gw.chats) == len(gw.ranks) == 1 and p.review == "accepted"
    data, kw = gw.chats[0]
    assert all(i not in data for i in ("member_A", "member_B", ROOM, "speaker"))
    assert kw["provider_id"] == "routing-model" and kw["call_type"] == "recipient" and kw["umo"] == ROOM
    assert r.addressee_ids == ("member_A",) and not r.bot_is_addressee and not r.ongoing_bot_thread
    assert r.addressee_confidence < 0.85 and not n.metadata[EDGE]["active"]
    assert r.trace["recipient"]["evidence"] == ["3"] and not n.reply_to_id
    assert "坐地铁" not in json.dumps(r.trace, ensure_ascii=False)


@pytest.mark.parametrize(
    "bad",
    [
        judge(ids=(8,)),
        judge(ids=(1, 2)),
        judge(ids=(True,)),
        judge(ids=(1, 1)),
        judge("multi", (1, 2)),
        judge("room", (1,)),
        judge("self", ()),
        judge(conf=True),
        judge(conf="0.9"),
        judge(conf=float("nan")),
        judge(conf=float("inf")),
        judge(conf=-1),
        judge(conf=1.1),
        "{}",
        '{"kind":"single","kind":"single","refs":[1],"confidence":0.9}',
        "x" * 513,
        '{"kind":"single","refs":[1],"confidence":0.9,"bot":true}',
        "invalid",
    ],
)
def test_invalid_or_unsupported_model_output_abstains(bad):
    d, n = ambiguous()
    r, p = infer(d, n, Gateway(bad))
    assert p.review == "invalid" and not r.addressee_ids and not n.parent_ids


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (TimeoutError(), "timeout"),
        (OSError(), "unavailable"),
        (judge(conf=0.51), "abstained"),
        (judge("unknown", ()), "abstained"),
    ],
)
def test_timeout_or_low_confidence_does_not_pick_nearest(response, status):
    d, n = ambiguous()
    r, p = infer(d, n, Gateway(response))
    assert not r.addressee_ids and not r.bot_is_addressee and p.review == status


def test_plural_requires_distinct_offered_authors():
    d, n = ambiguous()
    n.text = "你们两位都来吧"
    *_, plan = snapshot(d, n)
    assert decide(plan)
    _, refs = prompt(plan)
    assert parse(judge("multi", (1, 2)), plan, refs, 0.65).targets == ("member_A", "member_B")


def test_llm_off_or_busy_does_not_stall_or_claim_recipient():
    d, n = ambiguous()
    gw = Gateway()
    r, p = infer(d, n, gw, busy=True)
    assert not gw.chats and p.review == "busy" and not r.addressee_ids
    d, n = ambiguous()
    r, p = infer(d, n, gw, configure=lambda _, plan: setattr(plan, "check_llm", False))
    assert not gw.chats and not r.addressee_ids


def test_busy_cancellation_and_session_lock_safety():
    async def run():
        d, n = ambiguous()
        gate = asyncio.Event()
        gw = Gateway()
        routers = []

        async def block(*_, **kw):
            gate.set()
            await asyncio.Future()

        gw.chat = block
        task = asyncio.create_task(solve(d, n, gw, configure=lambda r, _: routers.append(r)))
        await asyncio.wait_for(gate.wait(), 1)
        assert routers[0].reviewing
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not routers[0].reviewing and EDGE not in n.metadata

    asyncio.run(run())


def test_recall_between_snapshot_and_commit_invalidates_choice():
    d, n = ambiguous()

    class Recalled(Gateway):
        async def chat(self, payload, **kw):
            d.nodes["3"].metadata["recalled"] = True
            return judge()

    r, p = infer(d, n, Recalled())
    assert not r.addressee_ids and p.result.source == "stale" and EDGE not in n.metadata


def test_combined_sidecar_isolates_topic_thresholds_and_records_one_request():
    async def run():
        d, n = ambiguous()
        for mid in ("3", "6"):
            d.assign_topic(d.nodes[mid], mid)
        calls = []

        async def rank(**kw):
            calls.append(kw)
            return [NS(index=i, relevance_score=v) for i, v in enumerate([0.8, 0.79, 0.1, 0.93])]

        provider = NS(
            base_url="http://astrbot-rerank-sidecar:8090",
            api_suffix="/v1/rerank",
            model="BAAI/bge-reranker-v2-m3",
            provider_config={"type": "vllm_rerank"},
            rerank=rank,
        )
        gw = LLMGateway()
        bind_host_llm_gateway(NS(get_provider_by_id=lambda _: provider), gw, lambda: NS(rerank_provider="local_rerank"))
        r, p = await solve(d, n, gw, busy=True)
        assert len(calls) == 1 and calls[0]["top_n"] == 4
        assert p.rank == "ok" and p.scores["3"] == 0.93 and p.scores["6"] == 0.1
        assert r.topic_id not in ("3", "6") and r.trace["stage"] == "rerank_rejected"
        assert not r.bot_is_addressee

    asyncio.run(run())


@pytest.mark.parametrize(
    "scores",
    [
        [],
        [0, 1, 1],
        [0, 1, 3],
        [False, 1],
        [1],
        [-1, 1],
        ["0", 1],
        [1, 2, 3, 4],
    ],
)
def test_malformed_rank_partitions_are_rejected(scores):
    d, n = ambiguous()
    *_, p = snapshot(d, n)
    extra = rank_documents(p)
    rows = [dict(index=i, relevance_score=0.5) for i in scores]
    assert not split_scores(p, rows, 0, extra) and not p.scores and p.rank == "invalid"


def test_peer_vocative_breaks_old_bot_exchange_no_future_inheritance():
    d = group()
    add(d, "a", "你看过吗？", 1)
    add(d, "bot", "看过了", 2, quote="1")
    add(d, "p", "我刚下班", 3, name="小禾")
    r, p = infer(d, add(d, "a", "小禾，你呢？", 4))
    assert not r.ongoing_bot_thread and r.addressee_ids == ("p",) and p.result.source == "peer_call"
    route = snapshot(d, add(d, "a", "刚才那件事", 5))[1]
    assert not route.ongoing_bot_thread and not route.bot_is_addressee


def test_active_pair_is_a_weak_hint_never_seeds_an_infinite_loop():
    d = group()
    add(d, "a", "我带了一台旧电脑", 3)
    add(d, "b", "那个型号支持双屏", 5)
    n = add(d, "a", "我明天拿过来", 7)
    r, p = infer(d, n)
    assert r.addressee_ids == ("b",) and p.result.source == "pair"
    assert r.addressee_confidence < 0.85 and not n.metadata[EDGE]["active"]
    add(d, "stranger", "昨天天气不错", 8)
    r, p = infer(d, add(d, "a", "还有一些别的东西", 9))
    assert not r.addressee_ids


def test_old_question_needs_evidence_and_cannot_use_time_alone():
    d = group()
    add(d, "a", "这个显卡是多少钱？", 2, mention=["c"])
    out, plan = infer(d, add(d, "c", "两千六，二手的", 230))
    assert out.addressee_ids == ("a",) and plan.result.source == "delayed"
    assert out.addressee_confidence < 0.85
    d = group()
    add(d, "a", "这个显卡是多少钱？", 2, mention=["c"])
    out, _ = infer(d, add(d, "c", "晴天适合爬山", 230))
    assert not out.addressee_ids


def test_quote_and_vocative_keep_separate_recipients():
    d = group()
    add(d, "a", "这本书值得买吗？", 2)
    add(d, "b", "我看过全套", 3, name="小禾")
    node = add(d, "c", "小禾，你觉得呢？", 4, quote="2")
    r, plan = infer(d, node)
    assert plan.quoted == "a" and r.addressee_ids == ("b",)
    assert node.reply_to_id == "2" and node.parent_ids == {"2"} and not r.bot_is_addressee
    assert plan.result.source == "quoted_to_peer"


def test_ingress_metadata_never_supplies_a_fake_direction():
    d = group()
    add(d, "a", "想去哪玩？", 2, mention=["c"])
    prev = add(d, "c", "今天去樱花园", 3)
    r, p = infer(d, prev)
    assert p.result.source == "exchange" and r.addressee_ids == ("a",)
    # An inferred exchange can support one later turn, never masquerade as an explicit @.
    cur = add(d, "a", "我刚才吃完饭了", 4)
    snap = snapshot(d, cur)[-1]
    assert not any(pick.incoming for pick in snap.picks)
    assert any(pick.previous for pick in snap.picks)
    d.nodes["2"].metadata["recalled"] = True
    assert not any(pick.previous for pick in snapshot(d, cur)[-1].picks)


def test_observed_multi_speaker_batch_does_not_forward_a_combined_prompt():
    from chat_dynamics.models import DebounceItem
    from chat_dynamics.services.recipient_route import prepare_turn, recipient_summary

    d = group()
    batch = NS(target_items=[], background_items=[], merged_msg_ids=set(), multi_speaker_ambient=True)
    for i, (uid, txt) in enumerate(
        [("a", "显卡多少钱？"), ("b", "晚上打游戏吗？"), ("z", "两千六，二手的"), ("c", "九点以后可以")], 1
    ):
        n = add(d, uid, txt, i)
        batch.target_items.append(DebounceItem(text=txt, event=None, timestamp=i, user_id=uid, msg_id=str(i)))
    n.metadata["multi_speaker_ambient"] = True
    sess = NS(group_id="test", is_private=False, dag=d, bot_id="bot")
    s = NS(config=CoreConfig(), router=ConversationRouter(), runtime_tuning={"discussion_llm_provider": "local"})
    p = prepare_turn(s, sess, n, batch, RoutingResult())
    assert p.result.kind == "unknown" and p.result.source == "mixed" and not p.picks
    assert d.nodes["3"].metadata[EDGE]["to"] == ("a",)
    assert d.nodes["4"].metadata[EDGE]["to"] == ("b",)
    assert all(not n.metadata[EDGE]["active"] for n in [d.nodes["3"], d.nodes["4"]])
    summary = recipient_summary(sess, n)
    assert summary["recipient"]["to"] == ["b"] and "原话" not in json.dumps(summary)
    sess.is_private = True
    assert recipient_summary(sess, n) == {}
    assert prepare_turn(s, sess, n, batch, RoutingResult()) is None
    assert recipient_summary(s)["enabled"] and recipient_summary(s)["limit"] == 3


@pytest.mark.parametrize("presence", ["sensible", "lively"])
def test_directed_peer_cannot_be_promoted_as_an_open_topic(presence):
    from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics
    from chat_dynamics.services.decision_codec import map_answers_to_decision

    r = RoutingResult(addressee_ids=("a",), addressee_confidence=0.81, reason="recipient_answer")
    inp = DecisionInput(
        umo=ROOM,
        group_id="test",
        user_id="z",
        sender_name="z",
        text="显卡两千六，二手的",
        msg_id="m",
        persona_id="p",
        vibe_mode=GroupChatMode.FAST_BANTER,
        telemetrics=RoomTelemetrics(),
        routing=r,
        presence_knob=presence,
    )
    answers = {
        "action": {"choice": "ignore", "confidence": 0.88},
        "join": {"noul": 0.62},
        "state": {"choice": "observing"},
        "length": {"choice": "brief"},
        "reason": {"choice": "other_recipient"},
    }
    decision = map_answers_to_decision(answers, inp, backend="builtin:jev")
    assert not decision.should_reply and decision.backend == "builtin:jev"
    inp.routing = RoutingResult(reason="recipient_room")
    assert not map_answers_to_decision(answers, inp, backend="builtin:jev").should_reply
    answers["reason"] = {"choice": "open_group_topic", "confidence": 0.91}
    assert map_answers_to_decision(answers, inp, backend="builtin:jev").should_reply
    inp.routing = r
    answers["action"] = {"choice": "reply", "confidence": 0.98}
    answers["join"] = {"noul": 0.98}
    answers["reason"] = {"choice": "open_group_topic"}
    assert map_answers_to_decision(answers, inp, backend="builtin:jev").should_reply


def test_stopped_exchange_cannot_reopen_on_a_late_answer_and_recalled_edge_is_not_reused():
    d = group()
    add(d, "a", "你的显卡花了多少钱？", 1, mention=["c"])
    add(d, "c", "先这样", 2)
    out, p = infer(d, add(d, "c", "两千六，二手的", 3))
    assert not out.addressee_ids and not p.top


def test_interrupted_short_question_exchange_remains_weak():
    d = group()
    add(d, "b", "我去图书馆", 1)
    add(d, "a", "这双鞋有其他配色吗？", 3)
    add(d, "c", "蓝色的也好看", 5)
    out, p = infer(d, add(d, "a", "我觉得可以", 8))
    assert out.addressee_ids == ("c",) and p.result.source == "adjacency"
    assert out.addressee_confidence < 0.85 and not d.nodes["8"].metadata[EDGE]["active"]


def test_self_quote_keeps_the_parent_but_not_a_peer_gate():
    d = group()
    add(d, "a", "东西到了", 1)
    node = add(d, "a", "我再补一下尺寸", 2, quote="1")
    out, p = infer(d, node)
    assert out.reason == "recipient_self" and not out.addressee_ids
    assert p.result.kind == "self" and node.parent_ids == {"1"} and out.topic_id == "1"


def test_quoted_author_cannot_replace_a_peer_call_in_the_next_turn():
    from chat_dynamics.services.recipient_candidates import directed

    d = group()
    add(d, "a", "回复我了吗？", 1)
    add(d, "b", "发出去了", 2, name="小禾")
    relay = add(d, "c", "小禾，你看看", 3, quote="1")
    infer(d, relay)
    assert directed(d, relay) == ("b",)


def test_module_api_reports_real_status_not_just_saved_settings(tmp_path):
    async def run():
        hub, store, scheduler = stack(tmp_path)
        try:
            status = scheduler.overview_snapshot()["recipient_routing"]
            assert status == {
                "enabled": True,
                "recent": 12,
                "lookback": 32,
                "seconds": 900.0,
                "limit": 3,
                "review": True,
            }
            save_full_core_config(scheduler, {"routing_backend": "llm"})
            assert not scheduler.overview_snapshot()["recipient_routing"]["enabled"]
            save_full_core_config(scheduler, {"routing_backend": "rerank", "discussion_llm_provider": ""})
            assert not scheduler.overview_snapshot()["recipient_routing"]["review"]
        finally:
            await scheduler.close()
            store.close()
            await hub.llm.shutdown()

    asyncio.run(run())


def test_weak_shared_topic_does_not_authorize_an_unrelated_bot():
    d = group()
    add(d, "someone", "这个怎么修", 1)
    add(d, "bot", "可以用胶带把边框粘住", 2, quote="1")
    add(d, "peer", "天气怎么样？", 3)
    r, p = infer(d, add(d, "c", "用胶带把边框粘住啊", 4), Gateway())
    assert not r.bot_is_addressee and not r.ongoing_bot_thread and "bot" not in [choice.line.uid for choice in p.top]


def stack(tmp_path):
    hub = reset_hub()
    store = CoreSessionStore(tmp_path / "test.db")
    store.init()
    handle = register_extension(
        "chat_dynamics", "2.0.0", title="Core", description="Core", official=True, api_prefix="/api/dynamics/core"
    )
    config = CoreConfig(
        takeover_all=True,
        private_chat_enabled=True,
        participation_backend="jev",
        bot_names=list(NAMES),
        rerank_provider="local_rerank",
        decision_provider="local_jev",
        shadow_mode=True,
    )
    sched = CoreDialogueScheduler(handle=handle, config=config, store=store)
    save_full_core_config(sched, {"discussion_llm_provider": "routing-model"})
    return hub, store, sched


def test_full_scheduler_commits_before_jev_and_replay_trace_is_local(tmp_path):
    async def run():
        hub, store, sched = stack(tmp_path)
        recorded, model_calls = [], []

        async def jev(state, questions):
            recorded.append(state)
            assert not sched._sessions[ROOM].lock.locked()
            assert sched._sessions[ROOM].dag.nodes["latest"].metadata[EDGE]["to"] == ("a",)
            return None

        async def chat(payload, **kw):
            assert not sched._sessions[ROOM].lock.locked()
            model_calls.append(kw)
            return judge()

        async def rank(query, docs, **kw):
            assert not sched._sessions[ROOM].lock.locked()
            return [dict(index=i, relevance_score=0.08) for i, _ in enumerate(docs)]

        hub.llm.bind_rerank(rank)
        hub.llm.bind_chat(chat)
        sched.decider.bind_jev_evaluator(jev)
        try:
            d = sched._get_or_create_session(ROOM, group_id="test", persona_id="p").dag
            t = time.time()
            add(d, "a", "你去学校坐什么？", t - 5)
            add(d, "b", "你今晚吃什么？", t - 3)
            await sched.ingest_message(
                umo=ROOM,
                group_id="test",
                user_id="speaker",
                sender_name="说话的人",
                text="我坐地铁过去，可以吗？",
                msg_id="latest",
                persona_id="p",
                immediate=True,
            )
            assert len(model_calls) == len(recorded) == 1 and recorded[0]["routing"]["to"] == ["a"]
            assert "shortlist" not in json.dumps(recorded[0])
            snap = store.list_decision_snapshots(umo=ROOM, limit=1)[0]
            assert snap["decision_json"]["graph"]["recipient"]["review"] == "accepted"
            assert snap["decision_json"]["routing"]["addressee_ids"] == ["a"]
            assert not recorded[0]["conversation"].get("quote")
            await sched.ingest_message(
                umo="local:FriendMessage:abc",
                group_id="",
                user_id="abc",
                sender_name="n",
                text="你好呀",
                msg_id="priv",
                is_private=True,
                immediate=True,
            )
            assert EDGE not in sched._sessions["local:FriendMessage:abc"].dag.nodes["priv"].metadata
            assert len(model_calls) == 1
            save_full_core_config(sched, {"recipient_routing_enabled": False, "recipient_review_enabled": False})
            assert not sched.router.recipient_enabled and not sched.router.recipient_review_enabled
            assert not load_full_core_config(sched)["recipient_routing_enabled"]
        finally:
            await sched.close()
            store.close()
            await hub.llm.shutdown()

    asyncio.run(run())
