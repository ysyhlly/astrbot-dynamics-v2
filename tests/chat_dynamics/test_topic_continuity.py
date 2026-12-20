"""Interleaved discussion, delivery receipts and reply-only context."""

from __future__ import annotations

import asyncio

import pytest

from chat_dynamics.models import RoutingResult
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.graph_identity import bind_delivery
from chat_dynamics.services.topic_history import select_history

BOT = "bot"


def push(d, mid, uid, text, stamp, *, quote="", mentions=(), topic="", **meta):
    node = d.add_message(
        msg_id=mid,
        user_id=uid,
        text=text,
        sender_name=uid,
        is_bot=uid == BOT,
        timestamp=stamp,
        reply_to_id=quote,
        mentioned_users=list(mentions),
        metadata=meta,
    )
    if topic:
        d.assign_topic(node, topic)
        if node.is_bot:
            bind_delivery(d, node, [mid + "-a", mid + "-b"], ["第一段", text], [])
        else:
            d.threads.record(node)
    return node


def commit(d, node, r=None):
    route, candidates, rows = (r or ConversationRouter()).route_deterministic(d, node, bot_id=BOT, bot_names=("安安",))
    if route.topic_id:
        d.assign_topic(node, route.topic_id)
    d.threads.commit(node, route, bot_id=BOT, allow=True)
    return route, candidates, rows


def prior():
    d = ConversationDAG("mock:GroupMessage:g")
    push(d, "q", "a", "更新显卡驱动之后就黑屏，怎么回退？", 10, topic="q")
    push(d, "s", BOT, "换回旧版驱动试试", 12, topic="q", quote="q")
    return d


def clutter(d):
    for j in range(34):
        push(d, f"c{j}", f"other{j}", f"今天烤了第{j}盘饼干", 20 + j, topic=f"c{j}")


def test_feedback_survives_interleaving_without_forcing_reply():
    d = prior()
    clutter(d)
    assert d.threads.state_for("q", 120)["waiting_feedback"] == "s"
    n = push(d, "a2", "a", "还是不行啊", 240)
    route, c, rows = commit(d, n)
    assert len(c) <= 8 and route.topic_id == "q" and route.trace["source"] == "continuation"
    assert not route.bot_is_addressee and not route.ongoing_bot_thread and not n.parent_ids
    selected = select_history(rows, d, route, "a2", "a", 4)
    assert {"s", "q"} <= {row["id"] for row in selected}
    assert len(selected) <= 4 and [row["timestamp"] for row in selected] == sorted(row["timestamp"] for row in selected)
    assert not d.threads.state_for("q", 241)["waiting_feedback"]


def test_direct_continuation_marks_inferred_edge_and_closes_on_stop():
    d = prior()
    n = push(d, "a2", "a", "不对，我指的是集显", 14)
    r, _, _ = commit(d, n)
    state = d.threads.state_for("q", 14)
    assert r.topic_id == "q" and state["pending_correction"] == "a2" and state["speaker_focus"] == "a"
    assert n.thread_id == "q" and n.edge_kinds == {"s": "inferred_reply"} and not n.reply_to_id
    push(d, "s2", BOT, "重装一下试试", 16, quote="a2", topic="q")
    assert not d.threads.state_for("q", 16)["pending_correction"]
    close = push(d, "end", "a", "不用再提了", 17)
    commit(d, close)
    assert d.threads.state_for("q", 17)["topic_closed"]
    nxt = push(d, "a3", "a", "还是不行", 19)
    r, cs, _ = commit(d, nxt)
    assert r.topic_id != "q" and not r.ongoing_bot_thread and "q" not in {c["id"] for c in cs}


def test_two_open_items_short_answer_ambiguous_no_false_join():
    d = prior()
    push(d, "q2", "a", "打印机卡纸了怎么办？", 14, topic="q2")
    push(d, "s2", BOT, "检查进纸口再试试", 15, quote="q2", topic="q2")
    n = push(d, "a2", "a", "还是不行", 120)
    route, _, _ = commit(d, n)
    assert route.topic_id not in {"q", "q2"} and not n.parent_ids
    q = push(d, "a3", "a", "还是不行", 121, quote="s-b")
    route, _, _ = commit(d, q)
    assert route.topic_id == "q" and q.parent_ids == {"s"} and q.reply_to_id == "s-b"


@pytest.mark.parametrize(
    "opts",
    [
        {"mentions": ["else"]},
        {"quote": "missing"},
        {"reply_sender_id": "else"},
        {"image_blocked": True},
        {"image_attachments": ["hidden"]},
        {"multi_speaker_ambient": True},
    ],
)
def test_no_implicit_continuation_if_address_or_modality_changes(opts):
    d = prior()
    n = push(d, "a2", "a", "还是不行", 14, **opts)
    route, _, _ = commit(d, n)
    assert route.topic_id != "q" and not n.parent_ids


def test_later_switch_to_a_peer_breaks_followup_even_without_sender_metadata():
    d = prior()
    push(d, "p", "other", "看群文件", 13)
    push(d, "switch", "a", "发我一下", 14, quote="p")
    n = push(d, "a2", "a", "还是不行", 17)
    route, _, _ = commit(d, n)
    assert not route.ongoing_bot_thread and route.topic_id != "q"


def test_receipts_expire_by_window_and_are_removed_on_prune():
    d = prior()
    assert d.receipts.resolve(d, "s-a", 15).text == "第一段"
    assert d.receipts.resolve(d, "s-b", 15).text == "换回旧版驱动试试"
    assert d.receipts.resolve(d, "s-b", 15, "other") is None
    assert d.receipts.resolve(d, "s-b", 11) is None
    assert not ConversationDAG("other").receipts.resolve(d, "nothing", 15)
    n = push(d, "late", "a", "那句话呢", 1000, quote="s-b")
    r, _, rows = commit(d, n)
    assert r.explicit_reply_to_bot and r.trace.get("quote") == "outside_window"
    assert r.topic_id != "q" and not n.parent_ids and not rows and not d.quoted(n).text
    d.prune(now=6000)
    assert not d.receipts.aliases and not d.threads.entries


def test_different_bot_deliveries_with_same_receipt_never_guess_a_parent():
    d = prior()
    b = push(d, "again", BOT, "另一轮", 13, quote="q", topic="q")
    bind_delivery(d, b, ["s-a"], ["另一轮"], [])
    assert d.receipts.resolve(d, "s-a", 14) is None
    x = push(d, "o", "a", "第二段?", 15, quote="s-a")
    assert not x.parent_ids
    c = push(d, "c", BOT, "合并气泡", 16, quote="q")
    bind_delivery(d, c, ["x", "y"], ["只有一句"], [])
    assert d.receipts.resolve(d, "x", 17).text == ""
    assert d.receipts.resolve(d, "y", 17).msg_id == "c"


def test_prune_reassign_and_rescue_are_bounded():
    d = prior()
    clutter(d)
    n = push(d, "a2", "a", "显卡驱动黑屏的问题找到了", 70)
    _, cs, _ = commit(d, n)
    assert len(cs) == 8 and "q" in {c["id"] for c in cs}
    d.prune(now=5000)
    assert not d.topics and not d.threads.entries and not d.receipts.aliases


def test_closed_recalled_and_muted_inputs_never_restore_history():
    d = prior()
    clutter(d)
    d.nodes["q"].metadata["recalled"] = True
    n = push(d, "a2", "a", "还是不行", 240, quote="s-b")
    r, _, h = commit(d, n)
    out = select_history(h, d, r, n.msg_id, n.user_id, 4)
    assert "q" not in {x["id"] for x in out}
    assert next(x["text"] for x in out if x["id"] == "s") == "换回旧版驱动试试"


def test_weak_public_hint_only_refreshes_text_after_participation():
    d = prior()
    clutter(d)
    n = push(d, "f", "newcomer", "这个显卡降级了怎么还是黑屏", 90)
    base, _, history = ConversationRouter().route_deterministic(d, n, bot_id=BOT)
    before = base.to_dict()

    class Rank:
        async def rerank(self, *_, **kwargs):
            return [{"index": 0, "relevance_score": 0.59}, {"index": 1, "relevance_score": 0.01}]

    candidates = [
        {"id": "q", "summary": "显卡驱动黑屏", "recent_messages": ["降级也没好"]},
        {"id": "c1", "summary": "饼干", "recent_messages": ["烤啦"]},
    ]
    r = asyncio.run(ConversationRouter()._attribute_rerank(base, n.text, candidates, Rank(), "test"))
    assert r.to_dict() == before and r.trace["hint"] == "q" and not n.parent_ids and "trace" not in r.to_dict()
    result = select_history(history, d, r, "f", n.user_id, 4)
    assert [x["id"] for x in result if x.get("topic_id") == "q"] == ["q"]
    assert len(result) == 4 and "q" not in {x["id"] for x in history}
    d.threads.close("q", 99)
    assert select_history(history, d, r, "f", n.user_id, 4) == history


def test_public_hint_cannot_reinstate_direct_or_quoted_speech():
    d = prior()
    d.nodes["q"].mentioned_users = ["peer"]
    clutter(d)
    n = push(d, "f", "newcomer", "显卡黑屏", 95)
    _, _, h = ConversationRouter().route_deterministic(d, n, bot_id=BOT)
    r = RoutingResult(topic_id="f", trace={"hint": "q", "stage": "rerank_hint", "hint_score": 0.60})
    assert select_history(h, d, r, "f", n.user_id, 4) == h


def test_no_lexical_assumption_when_two_topics_share_the_same_short_phrase():
    d = ConversationDAG("sample")
    push(d, "m", "a", "驱动黑屏，电脑坏了", 1, topic="m")
    push(d, "n", "b", "驱动黑屏，显卡烧了", 2, topic="n")
    node = push(d, "new", "c", "驱动黑屏", 4)
    r, _, _ = commit(d, node)
    assert r.topic_id == "new" and not r.trace.get("hint")


def test_status_reset_on_handoff_and_joke():
    d = prior()
    n = push(d, "z", "b", "哈哈这个梗好好笑", 18, quote="s")
    commit(d, n)
    state = d.threads.state_for("q", 18)
    assert not state["pending_question"] and not state["waiting_feedback"]
    assert state["shared_joke"] == "z" and state["speaker_focus"] == "b"
    assert not d.threads.state_for("q", 1000)


def test_displaced_receipt_never_uses_combined_bubbles_as_segment():
    d = prior()
    b = push(d, "bm", BOT, "首个气泡\\n后一个气泡", 22, quote="q")
    d.assign_topic(b, "q")
    bind_delivery(d, b, ["r1", "r2", "r3"], ["首个气泡", "后一个气泡"], [])
    n = push(d, "n", "a", "是哪一个？", 24, quote="r3")
    r, _, h = commit(d, n)
    assert r.explicit_reply_to_bot and r.topic_id == "q"
    assert not d.quoted(n).text
    out = select_history(h, d, r, n.msg_id, n.user_id, 6)
    assert not any(x["id"] == "bm" and x["text"] for x in out)


def test_closed_topic_explicit_return_allowed_and_third_party_honored():
    d = prior()
    d.threads.close("q", 15)
    n = push(d, "n", "a", "接着聊", 19, quote="s-a", mentions=["someone"])
    r, _, _ = commit(d, n)
    assert r.topic_id == "q" and r.addressee_ids == ("someone",) and not r.bot_is_addressee
    assert not r.explicit_reply_to_bot and not r.ongoing_bot_thread


def test_waiting_persists_while_owner_goes_to_try_it():
    d = prior()
    n = push(d, "try", "a", "我去试试", 14)
    commit(d, n)
    assert d.threads.state_for("q", 20)["waiting_feedback"] == "s"
    clutter(d)
    m = push(d, "follow", "a", "试过了，还是不行", 180)
    r, _, h = commit(d, m)
    assert r.topic_id == "q" and not r.bot_is_addressee
    out = select_history(h, d, r, m.msg_id, m.user_id, 4)
    assert {"q", "s"} <= {x["id"] for x in out}


def test_explicit_third_party_followup_never_inherits_prior_mention():
    d = prior()
    n = push(d, "n", "a", "安安怎么看", 14, mentions=["peer"])
    r, _, _ = commit(d, n)
    assert not r.bot_is_addressee and not n.parent_ids
    m = push(d, "m", "a", "还是不行", 16)
    r, _, _ = commit(d, m)
    assert r.topic_id != "q" and not r.bot_is_addressee


def test_unrelated_new_question_not_a_generic_followup():
    for i, text in enumerate(
        ["这个月的工资多少？", "那个游戏新出的角色叫什么？", "另外问一下怎么做菜？", "那如果明天下雨我们去哪儿？"]
    ):
        d = prior()
        n = push(d, "nf" + str(i), "a", text, 16 + i)
        r, _, _ = ConversationRouter().route_deterministic(d, n, bot_id=BOT)
        assert r.topic_id != "q" and not n.parent_ids, text


def test_current_persona_does_not_accept_a_stale_debounced_turn():
    from chat_dynamics.models import DebounceResult
    from chat_dynamics.services.debounce import DebounceBuffer

    manager = DebounceBuffer()
    old = DebounceResult(
        umo="group:g", user_id="a", consolidated_text="old", items=[], metadata={"session_generation": 0}
    )
    assert manager.is_turn_current(old)
    manager.evict_session("group:g")
    assert not manager.is_turn_current(old)
