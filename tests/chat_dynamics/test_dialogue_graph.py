"""Black-box acceptance tests for message identity, turn targeting and replay."""

from __future__ import annotations

import asyncio

import pytest

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import register_extension, reset_hub
from chat_dynamics.services.debounce import match_bot_call
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.room_rhythm import _matches_bot_name
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore


def add(dag, mid, uid, text, ts, quote="", mentions=(), **meta):
    return dag.add_message(
        msg_id=mid,
        user_id=uid,
        sender_name=uid,
        text=text,
        timestamp=ts,
        is_bot=uid == "bot",
        reply_to_id=quote,
        mentioned_users=list(mentions),
        metadata=meta,
    )


def route(dag, cur):
    return ConversationRouter().route_deterministic(dag, cur, bot_id="bot", bot_names=("安安", "AI"))


@pytest.mark.parametrize(
    "text,called",
    [
        ("安安，明天几点？", True),
        ("安安在吗", True),
        ("安安啊", True),
        ("安安", True),
        ("安安帮我看看", True),
        ("安安来一下", True),
        ("安安给我来首歌", True),
        ("安安你觉得呢", True),
        ("晚上好，安安！", True),
        ("这首歌怎么样，安安？", True),
        ("安安 想请教个事", True),
        ("她说“安安，帮我看看”", False),
        ("祝你平平安安", False),
        ("安安静静地看书", False),
        ("安安的头像换了吗？", False),
        ("昨天安安说过了", False),
        ("小安安的包", False),
        ("我跟安安约好了", False),
        ("说到安安，我想起一件事", False),
        ("他叫安安", False),
        ("安安说过这事吗？", False),
        ("我跟安安说好了", False),
        ("我想安安心心睡觉", False),
        ("只是提到名字“安安”", False),
    ],
)
def test_name_consistent(text, called):
    dag = ConversationDAG("u")
    r, _, _ = route(dag, add(dag, "a", "user", text, 10))
    assert bool(match_bot_call(text, ["安安"])) == called
    assert _matches_bot_name(text, "安安") == called
    assert r.vocative_mention == called and r.bot_is_addressee == called


def test_quote_or_at_other_beats_nickname():
    dag = ConversationDAG("u")
    add(dag, "x", "other", "问题", 10)
    for mid, quote, mentions in (("a", "x", ()), ("b", "", ("other",))):
        r, _, _ = route(dag, add(dag, mid, "user", "安安，怎么看？", 11, quote, mentions))
        assert r.addressee_ids == ("other",) and not r.vocative_mention and not r.bot_is_addressee


def test_no_future_rows_or_stale_participants():
    dag = ConversationDAG("u")
    a = add(dag, "a", "a", "旧", 5)
    dag.assign_topic(a, "one")
    mid = add(dag, "m", "m", "当前", 10)
    late = add(dag, "b", "b", "晚到的内容", 30)
    dag.assign_topic(late, "one")
    _, c, h = route(dag, mid)
    assert "b" not in {v["id"] for v in h}
    assert all(late.text not in row["recent_messages"] for row in c)
    dag.assign_topic(late, "two")
    assert dag.topics["one"].message_ids == ["a"] and dag.topics["one"].participants == {"a"}
    assert dag.topics["one"].updated_at == 5


def test_real_receipt_rejoins_without_rewriting_raw_id(tmp_path):
    async def run():
        hub = reset_hub()
        handle = register_extension("chat_dynamics", "2.0.0", official=True)
        db = CoreSessionStore(tmp_path / "demo.db")
        db.init()
        received = []
        sent = []

        async def send(*args):
            return ["seg1", "seg2"] if not sent else ["seg3"]

        async def generate(ctx, decision):
            return "我说的是二楼排练室。" if not sent else "在走廊左边。"

        async def no_delay(seconds):
            return None

        handle.on("on_turn_ingested", received.append)
        handle.on("after_reply_sent", sent.append)
        s = CoreDialogueScheduler(
            handle=handle,
            config=CoreConfig(takeover_all=True, bot_names=["安安"]),
            store=db,
            reply_generator=generate,
            segment_sender=send,
            sleep_fn=no_delay,
        )
        s.decider.configure(semantic_completion_enabled=False)
        shared = dict(
            umo="u:GroupMessage:g",
            group_id="g",
            user_id="lin",
            sender_name="lin",
            bot_id="bot",
            persona_id="p",
            immediate=True,
        )
        try:
            await s.ingest_message(**shared, msg_id="m1", text="上次排练在几楼？", mentioned_users=["bot"])
            d = s._sessions[shared["umo"]].dag
            b = sent[0].metadata["bot_msg_id"]
            assert d.nodes["m1"].topic_id == d.nodes[b].topic_id == "m1"
            await s.ingest_message(
                **shared,
                msg_id="m2",
                text="是在走廊哪边？",
                reply_to_id="seg2",
                metadata={"reply_sender_id": "bot", "reply_text": "排练室。"},
            )
            assert len(sent) == 2 and received[-1].metadata["reply_to_id"] == "seg2"
            assert received[-1].metadata["reply_text"] == "排练室。"
            node = d.nodes["m2"]
            assert b in node.parent_ids and node.edge_kinds[b] == "reply"
            assert node.thread_id == "m1" and node.topic_id == "m1"
            snap = db.list_decision_snapshots(umo=shared["umo"])[0]
            assert snap["reply_to_id"] == "seg2" and snap["decision_json"]["routing"]["topic_id"] == "m1"
            assert all(r["timestamp"] > 0 for r in snap["history_window"])
            assert any(r["reply_to_id"] == "m1" and r["is_bot"] for r in snap["history_window"])
        finally:
            await s.close()
            handle.dispose()
            db.close()
            await hub.llm.shutdown()
            await hub.io.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("switch", [{"persona_id": "p2"}, {"bot_id": "bot2"}])
def test_receipt_finishing_after_identity_change_stays_out_of_new_graph(tmp_path, switch):
    async def run():
        hub = reset_hub()
        handle = register_extension("chat_dynamics", "2.0.0", official=True)
        db = CoreSessionStore(tmp_path / "race.db")
        db.init()
        started = asyncio.Event()
        finish = asyncio.Event()

        async def send(*args):
            started.set()
            await finish.wait()
            return ["old-receipt"]

        async def gen(ctx, decision):
            return "先试试另一种方法。"

        async def no_delay(seconds):
            return None

        s = CoreDialogueScheduler(
            handle=handle,
            config=CoreConfig(takeover_all=True, bot_names=["安安"]),
            store=db,
            reply_generator=gen,
            segment_sender=send,
            sleep_fn=no_delay,
        )
        s.decider.configure(semantic_completion_enabled=False)
        common = dict(umo="u:GroupMessage:g", group_id="g", user_id="a", sender_name="a", bot_id="bot", persona_id="p")
        try:
            first = asyncio.create_task(
                s.ingest_message(
                    **common, msg_id="old", text="安安，怎么回事？", mentioned_users=["bot"], immediate=True
                )
            )
            await asyncio.wait_for(started.wait(), 3)
            await s.ingest_message(**{**common, **switch}, msg_id="current", text="新问题", immediate=False)
            finish.set()
            await asyncio.wait_for(first, 3)
            dag = s._sessions[common["umo"]].dag
            assert "current" in dag.nodes and "old" not in dag.nodes
            assert not dag.receipts.aliases and not any(n.is_bot for n in dag.nodes.values())
            assert not dag.threads.entries
        finally:
            finish.set()
            await s.close()
            handle.dispose()
            db.close()
            await hub.llm.shutdown()
            await hub.io.shutdown()

    asyncio.run(run())


def test_old_segment_and_problem_reach_generator_after_room_interruption(tmp_path):
    async def run():
        import time

        hub = reset_hub()
        handle = register_extension("chat_dynamics", "2.0.0", official=True)
        db = CoreSessionStore(tmp_path / "displaced.db")
        db.init()
        captured = []

        async def send(*args):
            return ["latest-out"]

        async def gen(ctx, decision):
            captured.extend(ctx.history)
            return "这次先把启动项关掉。"

        async def no_delay(seconds):
            return None

        s = CoreDialogueScheduler(
            handle=handle,
            config=CoreConfig(takeover_all=True, bot_names=["安安"], reply_history_messages=6),
            store=db,
            reply_generator=gen,
            segment_sender=send,
            sleep_fn=no_delay,
        )
        s.decider.configure(semantic_completion_enabled=False)
        common = dict(umo="u:GroupMessage:demo", group_id="demo", bot_id="bot", persona_id="p")
        try:
            from chat_dynamics.services.graph_identity import bind_delivery

            dag = s._get_or_create_session(**common).dag
            now = time.time()
            question = add(dag, "orig", "alice", "显卡驱动更新后黑屏", now - 210)
            dag.assign_topic(question, "orig")
            dag.threads.record(question)
            response = add(dag, "resp", "bot", "先开机。换回旧版驱动试试。", now - 200, quote="orig")
            dag.assign_topic(response, "orig")
            bind_delivery(dag, response, ["seg1", "seg2"], ["先开机。", "换回旧版驱动试试。"], [])
            for ix in range(35):
                msg = add(dag, "other-" + str(ix), "peer" + str(ix), "烤饼干", now - 150 + ix)
                dag.assign_topic(msg, msg.msg_id)
            await s.ingest_message(
                **common,
                msg_id="follow",
                user_id="alice",
                sender_name="alice",
                text="试了，还是不行",
                reply_to_id="seg2",
                immediate=True,
            )
            assert 2 <= len(captured) <= 6
            assert {x["id"] for x in captured} >= {"orig", "resp"}
            assert next(x["text"] for x in captured if x["id"] == "resp") == "换回旧版驱动试试。"
            snap = db.list_decision_snapshots(umo=common["umo"])[0]
            assert snap["decision_json"]["graph"]["parent"] == "resp"
            assert snap["decision_json"]["graph"]["source"] == "quote"
            assert snap["decision_json"]["graph"]["quote"] == "platform"
            assert snap["reply_to_id"] == "seg2" and snap["reply_to_text"] == "换回旧版驱动试试。"
            assert len(snap["history_window"]) == 12
        finally:
            await s.close()
            handle.dispose()
            db.close()
            await hub.llm.shutdown()
            await hub.io.shutdown()

    asyncio.run(run())
