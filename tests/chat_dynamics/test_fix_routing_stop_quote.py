"""Command retries and first-bubble quote resolution with offline events and transport."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_audit_core_lifecycle import PRIVATE, ROOM, scene
from test_audit_core_turns import block_generator

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.services.commands import handle_dynamics_stop
from chat_dynamics.services.delivery_control import resolve_auto_quote_msg_id


def command(umo=ROOM, uid="a", mid="stop-1", **kw):
    return SimpleNamespace(
        unified_msg_origin=umo, get_group_id=lambda: "" if umo == PRIVATE else "g", get_sender_id=lambda: uid,
        message_obj=SimpleNamespace(message_id=mid), call_llm=False, stop_event=Mock(), plain_result=Mock(side_effect=str),
        **kw,
    )


@pytest.mark.parametrize("umo", [ROOM, PRIVATE])
def test_c03_one_command_receipt_across_concurrent_replays_reset_and_reconnect(tmp_path, umo):
    async def run():
        async with scene(tmp_path) as s:
            plugin = SimpleNamespace(scheduler=s.core, _reply_plain=ChatDynamicsPlugin._reply_plain)

            async def invoke(event):
                received = [r async for r in ChatDynamicsPlugin.cmd_dynamics_stop(plugin, event)]
                assert event.call_llm and event.stop_event.call_count == 1
                assert event.plain_result.call_count == len(received)
                return received

            await s.enter("stop-1", umo=umo, immediate=False)
            results = await asyncio.gather(*(invoke(command(umo)) for _ in range(6)))
            assert len([r for r in results if r]) == 1
            assert "已停止" in next(r for r in results if r)[0]
            await s.enter("new", umo=umo, immediate=False)
            assert not await invoke(command(umo, mid="", get_message_id=lambda: "stop-1"))
            await s.core.debounce.flush_session(umo)
            assert [m[2] for m in s.sent] == ["new"]
            await s.core.reset_session(umo)
            await s.enter("next", umo=umo, immediate=False)
            assert not await invoke(command(umo, mid="", message_id="stop-1"))
            await s.core.debounce.flush_session(umo)
            assert [m[2] for m in s.sent] == ["new", "next"]
        async with scene(tmp_path) as s:
            await s.enter("reconnect", umo=umo, immediate=False)
            assert not await handle_dynamics_stop(s.core, command(umo))
            await s.core.debounce.flush_session(umo)
            assert [m[2] for m in s.sent] == ["reconnect"]
    asyncio.run(run())


def test_c03_same_id_other_instance_is_independent_and_replay_does_not_abort_live_reply(tmp_path):
    async def run():
        other = "qq-2:GroupMessage:g"
        async with scene(tmp_path) as s:
            for room in (ROOM, other):
                await s.enter("old", umo=room, immediate=False)
                assert "已停止" in await handle_dynamics_stop(s.core, command(room))
            start, finish, cancelled = block_generator(s)
            task = asyncio.create_task(s.enter("new"))
            await asyncio.wait_for(start.wait(), 2)
            assert not await handle_dynamics_stop(s.core, command())
            finish.set()
            await asyncio.wait_for(task, 2)
            await s.core.debounce.flush_session(other)
            assert not cancelled.is_set() and [m[2] for m in s.sent] == ["new"]
    asyncio.run(run())


@pytest.mark.parametrize("stamp", [None, 1712000010, 1712000010000])
def test_c03_no_id_replays_and_stale_timestamps_cannot_cross_rounds(tmp_path, stamp):
    async def run():
        async with scene(tmp_path) as s:
            first = command(mid="", timestamp=stamp)
            await s.enter("old", timestamp=1712000000, immediate=False)
            assert "已停止" in await handle_dynamics_stop(s.core, first)
            await s.enter("new", timestamp=1712000020, immediate=False)
            repeat = command(mid="", timestamp=stamp) if stamp else first
            assert not await handle_dynamics_stop(s.core, repeat)
            assert not await handle_dynamics_stop(s.core, command(mid="", timestamp=1712000015))
            await s.core.debounce.flush_session(ROOM)
            assert [m[2] for m in s.sent] == ["new"]
    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 1, 23, 24, 50])
def test_c06_late_first_bubble_only_quotes_same_valid_question(tmp_path, count):
    async def run():
        async with scene(tmp_path) as s:
            quotes = []

            async def generate(ctx, decision):
                dag = s.core._sessions[ROOM].dag
                for i in range(count):
                    dag.add_message(msg_id=str(i + 1), user_id="other", sender_name="路人", text="插话")
                return "第一段|第二段"

            async def send(*args):
                quotes.append(args[-1].get("reply_to_msg_id"))
                return await s.send(*args)

            s.core._reply_generator, s.core._segment_sender = generate, send
            await s.enter("0")
            assert quotes == ["0" if count else None, None]
            assert [row[2] for row in s.sent] == ["0", "0"]
            assert s.events[0].segments == ["第一段", "第二段"]
    asyncio.run(run())


@pytest.mark.parametrize("case", ["recalled", "deleted", "hidden", "withdrawn", "replacement", "pruned",
                                  "private", "m_1", "b_1", "t_1", "reset"])
def test_c06_invalid_anchors_cannot_force_group_quote_even_on_split(tmp_path, case):
    async def run():
        async with scene(tmp_path) as s:
            umo = PRIVATE if case == "private" else ROOM
            mid = case if "_" in case else "123"
            quotes = []

            async def generate(ctx, decision):
                dag = s.core._sessions[umo].dag
                if case == "reset":
                    await s.core.reset_session(umo)
                    return "不应送出"
                if case == "pruned":
                    dag.max_nodes = 16
                if case == "replacement":
                    del dag.nodes[mid]
                    dag.chronological_ids.remove(mid)
                    dag.add_message(msg_id=mid, user_id="a", sender_name="a", text="相同编号的新节点")
                else:
                    dag.nodes[mid].metadata[case] = True
                for i in range(50):
                    dag.add_message(msg_id=str(i), user_id="other", sender_name="旁人", text="插话")
                return "答复"

            async def send(*args):
                quotes.append(args[-1].get("reply_to_msg_id"))
                return await s.send(*args)

            s.core._reply_generator, s.core._segment_sender = generate, send
            await s.enter(mid, umo=umo)
            assert quotes == ([] if case == "reset" else [None])
            if case in ("pruned", "replacement"):
                assert s.sent[0][1] == s.events[0].reply_text == "关于刚才的会议，答复"
            if case in ("recalled", "deleted", "hidden", "withdrawn"):
                assert s.sent[0][1] == s.events[0].reply_text == "接着刚才的问题，答复"
            if case not in ("replacement", "reset"):
                assert not resolve_auto_quote_msg_id(s.core._sessions[umo], msg_id=mid,
                                                     target_msg_ids={mid}, split_multi_direct=True)
    asyncio.run(run())


def test_c06_merged_fragments_are_not_interjections():
    nodes = [SimpleNamespace(msg_id=str(i)) for i in range(51)]
    sess = SimpleNamespace(is_private=False, dag=SimpleNamespace(get_recent_nodes=lambda count: nodes[-count:]))
    assert resolve_auto_quote_msg_id(sess, msg_id="0", target_msg_ids={"0"}, split_multi_direct=False) == "0"
    assert not resolve_auto_quote_msg_id(sess, msg_id="0", target_msg_ids={n.msg_id for n in nodes},
                                         split_multi_direct=False)
    assert not resolve_auto_quote_msg_id(sess, msg_id="absent", target_msg_ids={"absent"}, split_multi_direct=True)


def test_c06_anchor_frozen_for_all_speakers_before_first_generation(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            start, finish, _ = block_generator(s)
            quotes = []

            async def send(*args):
                quotes.append(args[-1].get("reply_to_msg_id"))
                return await s.send(*args)

            s.core._segment_sender = send
            await s.enter("first", immediate=False)
            await s.enter("later", user="b", immediate=False)
            task = asyncio.create_task(s.core.debounce.flush_session(ROOM))
            await asyncio.wait_for(start.wait(), 2)
            dag = s.core._sessions[ROOM].dag
            dag.chronological_ids.remove("later")
            del dag.nodes["later"]
            dag.add_message(msg_id="later", user_id="b", sender_name="b", text="同号并非同一条消息")
            finish.set()
            await asyncio.wait_for(task, 2)
            assert quotes == ["first", None]
    asyncio.run(run())


def test_c03_numeric_zero_and_getter_only_replay_share_one_reservation(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            await s.enter("old", immediate=False)
            assert "已停止" in await handle_dynamics_stop(s.core, command(mid=0))
            await s.enter("new", immediate=False)
            assert not await handle_dynamics_stop(s.core, command(mid="", get_message_id=lambda: 0))
            await s.core.debounce.flush_session(ROOM)
            assert [row[2] for row in s.sent] == ["new"]
    asyncio.run(run())
