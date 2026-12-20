"""Regression tests for skipping redundant reviews of directed peer replies."""

from __future__ import annotations

import asyncio

import pytest

from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.recipient_candidates import EDGE, prepare
from chat_dynamics.services.recipient_review import decide
from chat_dynamics.services.recipient_route import commit


def conversation(*, two_incoming=False, ongoing=False, text="坐地铁过去"):
    dag = ConversationDAG("local:GroupMessage:direction")

    def add(mid, uid, message, stamp, *, at=False, quote=""):
        return dag.add_message(
            msg_id=mid,
            user_id=uid,
            sender_name=uid,
            text=message,
            timestamp=stamp,
            is_bot=uid == "bot",
            reply_to_id=quote,
            mentioned_users=["visitor"] if at else [],
        )

    if ongoing:
        add("start", "visitor", "我准备出发了", 1)
        add("prior", "bot", "去学校吗？", 2, quote="start")
    add("question", "a", "去学校怎么走？", 3, at=True)
    add("other", "b", "中午想吃什么？", 4, at=two_incoming)
    node = add("current", "visitor", text, 5)
    router = ConversationRouter()
    base, topics, history = router.route_deterministic(dag, node, bot_id="bot")
    plan = prepare(dag, node, base, bot="bot")
    return dag, node, router, base, topics, history, plan


def test_displaced_directed_peer_keeps_rerank_but_skips_extra_review():
    async def run():
        dag, node, router, base, topics, history, plan = conversation()
        calls = []

        class Gateway:
            async def rerank(self, query, docs, **kwargs):
                calls.append("rank")
                return [dict(index=i, relevance_score=0.02) for i in range(len(docs))]

            async def chat(self, *args, **kwargs):
                calls.append("review")
                return "{}"

        route = await router.attribute_out_of_lock(
            base=base, text=node.text, author_id=node.user_id, bot_id="bot", candidates=topics, history=history,
            backend="rerank", llm=Gateway(), rerank_provider="rank", chat_provider="review",
            umo=dag.umo, recipients=plan,
        )
        out = commit(dag, node, route, plan, now=5)
        assert calls == ["rank"] and plan.rank == "ok" and plan.review == "skip"
        assert out.addressee_ids == ("a",) and out.addressee_confidence == 0.67
        assert not out.bot_is_addressee and not out.ongoing_bot_thread
        assert not node.reply_to_id and not node.parent_ids and not node.metadata[EDGE]["active"]
        assert out.trace["recipient"]["evidence"] == ["question"]

    asyncio.run(run())


def test_direction_is_discarded_if_the_question_was_recalled():
    dag, node, _, base, _, _, plan = conversation()
    assert not decide(plan) and plan.result.source == "direction"
    dag.nodes["question"].metadata["recalled"] = True
    route = commit(dag, node, base, plan, now=5)
    assert not route.addressee_ids and not route.bot_is_addressee
    assert plan.result.source == "stale" and EDGE not in node.metadata


@pytest.mark.parametrize("options", [{"two_incoming": True}, {"ongoing": True}, {"text": "你们都过来吗？"}])
def test_ambiguous_or_ongoing_exchange_keeps_review(options):
    plan = conversation(**options)[-1]
    assert decide(plan)
    assert plan.ongoing or plan.result.source != "direction"


def test_competing_score_below_required_margin_still_reviews():
    plan = conversation()[-1]
    plan.scores = {"question": 0.0, "other": 0.40}
    assert decide(plan)
    assert plan.top[0].score - plan.top[1].score < 0.20
    assert not plan.result.targets
