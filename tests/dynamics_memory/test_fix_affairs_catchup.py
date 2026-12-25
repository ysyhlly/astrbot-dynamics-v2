import asyncio
import time
from types import SimpleNamespace as NS

import pytest
from test_catchup import U, add, ask
from test_catchup import plugin as plugin
from test_fix_affairs_timeline import trip

from chat_dynamics.sdk import ReplyContext, ReplyDraft
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from dynamics_memory.services.catchup import EMPTY, natural_request

QUESTION = "刚才最后怎么定的？"


def natural(p, *, route=None, quote="", text=QUESTION, mid="question"):
    if route is None:
        dag = ConversationDAG(U)
        node = dag.add_message(msg_id=mid, user_id="me", sender_name="我", text=text, mentioned_users=["bot"])
        routing, _, _ = ConversationRouter().route_deterministic(dag, node, bot_id="bot")
        assert routing.topic_id == mid and routing.trace["source"] == "new"
        route = routing.to_dict()
    ctx = ReplyContext(U, "42", "p", text, "me", extra={
        "routing": route, "reply_to_id": quote, "event": NS(message_obj=NS(message_id=mid), sender_id="me"),
    })
    draft = ReplyDraft(U, "42", "p", "模型猜测", metadata={"trigger_msg_id": mid})

    async def run():
        bus = p.handle.bus
        await bus.run_middleware("finalize_reply_context", ctx)
        assert ctx.extra["_local_catchup"] and "周日" not in str(ctx.system_blocks)
        return (await bus.run_middleware("after_reply_draft", draft)).text

    return asyncio.run(run())


@pytest.mark.parametrize("count", [78, 79, 80])
def test_real_new_topic_route_matches_command_and_skips_question(plugin, count):
    a, b = trip(plugin, count)
    question = add(plugin, "@助手 " + QUESTION, "question", uid="me", age=1, metadata={"topic_id": "question"})
    plugin.session["recent_nodes"].append(dict(msg_id="question", topic_id="question", user_id="me",
                                                timestamp=question.timestamp))
    for result in (natural(plugin), ask(plugin, "/补课 1h 决定")):
        assert result.index(f"ev:{a.id}") < result.index(f"ev:{b.id}")
        assert "改到周日" in result and "后续改期" in result and "周六" in result
        assert "模型猜测" not in result and f"ev:{question.id}" not in result


def test_new_topic_offers_only_three_recent_visible_discussions(plugin):
    for i in range(5):
        add(plugin, f"决定去地点{i}", f"m{i}", age=50-i, metadata={"topic_id": f"topic{i}"})
    add(plugin, "决定更早的事", "old", age=3605)
    add(plugin, "决定隐私", "hidden", hidden=True)
    add(plugin, "决定过期", "recalled", metadata={"status": "recalled"})
    add(plugin, "决定他群内容", "other", umo="qq:GroupMessage:88_42")
    add(plugin, "决定其他人格", "other-persona", persona_id="q")
    result = natural(plugin)
    assert result.count("▸") == 3 and result.count("ev:") == 3
    assert "/补课 1h 决定" in result and "选择" in result
    assert result.index("地点4") < result.index("地点3") < result.index("地点2")
    assert not any(x in result for x in ("地点0", "地点1", "更早", "隐私", "过期", "他群", "人格"))
    assert "地点1" in ask(plugin, "/补课 1h 决定")


@pytest.mark.parametrize(("topic", "anchor", "expected"), [
    ("trip", "bot-receipt", True), ("trip", "sport", True), ("trip", "", True), ("missing", "", False),
    ("question", "missing", False), ("question", "notice", True), ("", "missing", False),
])
def test_explicit_or_old_anchor_must_never_broaden(plugin, topic, anchor, expected):
    trip(plugin, 79)
    add(plugin, "决定去打球", "sport", metadata={"topic_id": "sport"})
    result = natural(plugin, route={
        "bot_is_addressee": True, "explicit_mention": True, "explicit_reply_to_bot": bool(anchor), "topic_id": topic,
    }, quote=anchor)
    assert "打球" not in result and "选择话题" not in result
    assert ("改到周日" in result) == expected
    assert (EMPTY in result) != expected


def test_visible_existing_anchor_blocks_fallback_even_if_not_a_decision(plugin):
    add(plugin, "在聊春游", "root", age=100, metadata={"topic_id": "question"})
    add(plugin, "决定打球", "sport", age=50)
    assert EMPTY in natural(plugin)


def test_unavailable_old_topic_and_body_never_create_a_fallback(plugin):
    add(plugin, "决定散步", "walk", age=60)
    plugin.session["recent_nodes"].append(dict(msg_id="other", user_id="a", timestamp=time.time(),
                                                topic_id="hidden", text="决定隐藏"))
    result = natural(plugin, route={"bot_is_addressee": True, "vocative_mention": True, "topic_id": "hidden"},
                     text="小助手，刚才讨论最后怎么定的")
    assert EMPTY in result and "散步" not in result and "隐藏" not in result
    assert natural_request("他说刚才最后怎么定的") is None
    assert natural_request("怎么定的") is None
