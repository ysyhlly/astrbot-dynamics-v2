"""Transport order, graph causality, and per-session receipt commits."""

import asyncio

import pytest
from test_audit_core_lifecycle import ROOM, scene


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("author", ["", "bot", "other"])
def test_c10_quote_before_and_after_confirmation_same_parent_topic_and_recipient(tmp_path, early, author):
    async def run():
        async with scene(tmp_path) as s:
            entered, release = asyncio.Event(), asyncio.Event()

            async def send(*args):
                if args[-1]["trigger_msg_id"] == "question":
                    entered.set()
                    await release.wait()
                return await s.send(*args)

            async def quote():
                await s.enter("followup", "是在几楼呀？", user="b", at=False, immediate=False,
                              reply_to_id="receipt-1", metadata={"reply_sender_id": author})

            s.core._segment_sender = send
            task = asyncio.create_task(s.enter("question"))
            await asyncio.wait_for(entered.wait(), 2)
            dag = s.core._sessions[ROOM].dag
            if early:
                await quote()
                assert not dag.nodes["followup"].parent_ids
            release.set()
            await asyncio.wait_for(task, 2)
            if not early:
                await quote()
            await s.core.debounce.flush_session(ROOM)
            child = dag.nodes["followup"]
            parent = dag.quoted(child)
            assert child.reply_to_id == "receipt-1"
            if author == "other":
                assert parent is None and not child.parent_ids
                # A conflicting author is rejected before any custom decision handler runs.
                assert [d.msg_id for d in s.decisions] == ["question"]
                recorded = s.store.list_decision_snapshots(umo=ROOM)[0]
                assert recorded["msg_id"] == "followup" and not recorded["explicit_reply_to_bot"]
                assert recorded["decision_json"]["reason"] == "other_recipient"
                assert len(s.events) == 1
                return
            assert s.decisions[-1].msg_id == "followup"
            assert parent and parent.msg_id == s.events[0].metadata["bot_msg_id"]
            assert parent.timestamp <= child.timestamp and parent.text == "收到啦"
            assert child.edge_kinds == {parent.msg_id: "reply"}
            assert child.topic_id == parent.topic_id == child.thread_id == "question"
            assert s.decisions[-1].routing.addressee_ids == ("bot",)
            assert s.decisions[-1].explicit_reply_to_bot
            assert s.decisions[-1].metadata["reply_to_sender_id"] == "bot"
            assert s.decisions[-1].metadata["reply_to_text"] == "收到啦"
            assert len(s.events) == 2 and s.contexts[-1].sender_id == "b"
            assert "receipt-1" not in dag._waiting_children
    asyncio.run(run())


def test_c10_quote_predating_dispatch_of_specific_bubble_cannot_bind(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            async def two(*_):
                return "第一段|第二段"

            async def send(*args):
                if not s.sent:
                    await s.enter("future", "引用未来气泡", at=False, reply_to_id="receipt-2", immediate=False)
                return await s.send(*args)

            s.core._reply_generator, s.core._segment_sender = two, send
            await s.enter("question")
            dag = s.core._sessions[ROOM].dag
            child = dag.nodes["future"]
            assert dag.quoted(child) is None and not child.parent_ids
            parent = dag.quoted(dag.add_message(msg_id="real", user_id="a", sender_name="A", text="真的引用",
                                                reply_to_id="receipt-2"))
            assert parent and parent.text == "第二段"
    asyncio.run(run())


def test_c06_receipt_queued_on_state_lock_revalidates_at_commit(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            returned = asyncio.Event()

            async def send(*args):
                await s.core._sessions[ROOM].lock.acquire()
                returned.set()
                return await s.send(*args)

            s.core._segment_sender = send
            task = asyncio.create_task(s.enter("old"))
            await asyncio.wait_for(returned.wait(), 2)
            sess = s.core._sessions[ROOM]
            try:
                await s.core.reset_session(ROOM)
            finally:
                sess.lock.release()
            await asyncio.wait_for(task, 2)
            assert s.store.get_session(ROOM) is None and not sess.reply_count
            assert not sess.dag.receipts.aliases and not s.events and ROOM not in s.core.room_budget._states
            assert not s.core._delivery_platform_msg_ids
    asyncio.run(run())


def test_c10_quote_during_second_send_recovers_only_its_own_text(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            async def generate(ctx, _):
                return "先讲星期一|这里只说星期二" if ctx.sender_id == "a" else "可以呀"

            async def send(*args):
                if len(s.sent) == 1:
                    await s.enter("follow", "那几点呢？", user="b", at=False, reply_to_id="receipt-2", immediate=False)
                return await s.send(*args)

            s.core._reply_generator, s.core._segment_sender = generate, send
            await s.enter("question")
            await s.core.debounce.flush_session(ROOM)
            dag = s.core._sessions[ROOM].dag
            parent = dag.quoted(dag.nodes["follow"])
            assert parent and parent.text == "这里只说星期二"
            assert len(s.events) == 2 and s.decisions[-1].explicit_reply_to_bot
            assert s.decisions[-1].metadata["reply_text"] == parent.text
            assert dag.nodes["follow"].topic_id == "question"
    asyncio.run(run())
