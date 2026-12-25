"""Regression tests for recipient ownership, stop, and debounce transitions."""

import asyncio
from types import SimpleNamespace

import pytest
from test_audit_core_lifecycle import PRIVATE, ROOM, scene

from chat_dynamics.models import ParticipationDecision
from chat_dynamics.services.commands import handle_dynamics_stop


async def stop(s, uid):
    event = SimpleNamespace(unified_msg_origin=ROOM, get_group_id=lambda: "g", get_sender_id=lambda: uid)
    return await handle_dynamics_stop(s.core, event)


def block_generator(s):
    start, finish, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def generate(ctx, decision):
        if not start.is_set():
            start.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return await s.generate(ctx, decision)

    s.core._reply_generator = generate
    return start, finish, cancelled


@pytest.mark.parametrize("as_command", [True, False])
def test_c02_c03_stop_dequeued_speaker_leaves_first_speaker_and_next_request_intact(tmp_path, as_command):
    async def run():
        async with scene(tmp_path) as s:
            start, finish, _ = block_generator(s)
            await s.enter("a1", immediate=False)
            await s.enter("b1", user="b", immediate=False)
            task = asyncio.create_task(s.core.debounce.flush_session(ROOM))
            await asyncio.wait_for(start.wait(), 2)
            if as_command:
                outcome = await stop(s, "b")
            else:
                await s.enter("b-stop", "别回了", user="b", at=False, immediate=False)
            finish.set()
            await asyncio.wait_for(task, 2)
            await s.core.debounce.flush_session(ROOM)
            assert [d.msg_id for d in s.decisions] == ["a1"]
            assert [ev.metadata["trigger_msg_id"] for ev in s.events] == ["a1"]
            if as_command:
                assert "已停止" in outcome
            await s.enter("b2", user="b")
            assert [row[2] for row in s.sent] == ["a1", "b2"]
    asyncio.run(run())


def test_c02_soft_timeout_can_be_stopped_while_retry_waits_for_turn_lock(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            retry_entered = asyncio.Event()
            original = s.core._on_turn_flushed

            async def track(turn):
                if turn.metadata.get("soft_timeout_fired"):
                    retry_entered.set()
                await original(turn)

            async def wait_once(inp):
                if not inp.force_complete:
                    return ParticipationDecision(False, "wait", wait_for_completion=True, target_msg_id=inp.msg_id)
                return await s.decide(inp)

            s.core._on_turn_flushed = track
            s.core.decider.decide = wait_once
            s.core.debounce.configure(pending_input_soft_timeout=0.01)
            await s.enter("b1", "等一下", "b")
            async with s.core._sessions[ROOM].turn_lock:
                await asyncio.wait_for(retry_entered.wait(), 2)
                result = await stop(s, "b")
            await asyncio.gather(*list(s.core.debounce._background_tasks))
            assert not s.contexts and not s.sent and not s.events and not s.decisions
            assert "已停止" in result
            assert "当前没有" in await stop(s, "b")
            assert not s.core.debounce.pending.active_count()
    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "别回了", "停止回复", "请别再回复我了！", "安安，别说了", "安静点", "shut up", "@bot 停止回复", "机器人闭嘴",
])
@pytest.mark.parametrize("umo", [ROOM, PRIVATE])
def test_c03_standalone_stop_not_masked_by_question_or_custom_decider(tmp_path, text, umo):
    async def run():
        async with scene(tmp_path) as s:
            await s.enter("q", umo=umo, immediate=False)
            await s.enter("stop", text, at=False, umo=umo, immediate=False)
            await s.core.debounce.flush_session(umo)
            await s.enter("single", text, umo=umo)
            assert not s.sent and not s.contexts and not s.events and not s.decisions
            assert not s.core.debounce.pending_fragment_count(umo) and not s.core.debounce.pending.active_count(umo)
            await s.enter("next", "现在可以告诉我吗？", umo=umo)
            assert [c.trigger_text for c in s.contexts] == ["现在可以告诉我吗？"]
    asyncio.run(run())


@pytest.mark.parametrize("text", ["别停", "翻译这句话：别回了", "我没叫你停止回复", "别再回头了", "别回了是什么意思？"])
def test_c03_nonimperatives_remain_eligible(tmp_path, text):
    async def run():
        async with scene(tmp_path) as s:
            await s.enter("q", text)
            assert [c.trigger_text for c in s.contexts] == [text]
    asyncio.run(run())


@pytest.mark.parametrize("text", ["别再回复我了！", "请停止回复", "安静一下", "别说话了"])
def test_c03_stop_after_first_segment_records_only_that_segment(tmp_path, text):
    async def run():
        async with scene(tmp_path) as s:
            async def generate(*_):
                return "先回答第一点|剩下的不要发"

            async def transport(*args):
                result = await s.send(*args)
                if len(s.sent) == 1:
                    await s.enter("stop", text, at=False, immediate=False)
                return result

            s.core._segment_sender, s.core._reply_generator = transport, generate
            await s.enter("q")
            await s.core.debounce.flush_session(ROOM)
            assert [item[1] for item in s.sent] == ["先回答第一点"]
            assert len(s.events) == 1 and s.events[0].segments == ["先回答第一点"]
            assert [d.msg_id for d in s.decisions] == ["q"]
    asyncio.run(run())


@pytest.mark.parametrize("age,stop_now", [(14.99, False), (15.0, False), (16.0, False), (16.0, True)])
def test_c04_only_claimable_continuations_or_stop_cancel_generation(tmp_path, age, stop_now):
    async def run():
        async with scene(tmp_path) as s:
            start, finish, cancelled = block_generator(s)
            buf = s.core.debounce
            clock = [100.0]
            buf._clock = buf.pending._clock = lambda: clock[0]
            buf.configure(pending_input_timeout=15)
            first = asyncio.create_task(s.enter("first"))
            await asyncio.wait_for(start.wait(), 2)
            clock[0] += age
            await s.enter("second", "停止回复" if stop_now else "只说周三的就好", at=False, immediate=False)
            if age < 15 or stop_now:
                await asyncio.wait_for(cancelled.wait(), 2)
            else:
                await asyncio.sleep(0)
            finish.set()
            await asyncio.wait_for(first, 2)
            await buf.flush_session(ROOM)
            assert cancelled.is_set() == (age < 15 or stop_now)
            expected = "周三几点开会？" + ("\n只说周三的就好" if age < 15 else "")
            assert [ctx.trigger_text for ctx in s.contexts] == ([] if stop_now else [expected])
            assert len(s.events) == (0 if stop_now else 1)
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["debounce", "generating"])
@pytest.mark.parametrize("kind", ["self", "third", "peer_name", "unrelated_self", "reported"])
def test_c05_only_related_fragments_can_merge_or_cancel(tmp_path, phase, kind):
    async def run():
        async with scene(tmp_path) as s:
            sess = s.core._get_or_create_session(ROOM, group_id="g", persona_id="p")
            sess.dag.add_message(msg_id="third", user_id="b", sender_name="小禾", text="在呢")
            sess.dag.add_message(msg_id="ancient", user_id="a", sender_name="a", text="早饭吃什么")
            start, finish, cancelled = block_generator(s)
            if phase == "generating":
                first = asyncio.create_task(s.enter("first"))
                await asyncio.wait_for(start.wait(), 2)
            else:
                await s.enter("first", immediate=False)
            rid = {"self": "first", "third": "third", "unrelated_self": "ancient"}.get(kind, "")
            words = {"peer_name": "小禾，周四你能来吗？", "reported": "小禾说只想听周三的"}.get(kind, "只说周三的就好")
            await s.enter("extra", words, at=False, reply_to_id=rid, immediate=False)
            merge = kind in ("self", "reported")
            if phase == "generating" and merge:
                await asyncio.wait_for(cancelled.wait(), 2)
            finish.set()
            if phase == "generating":
                await asyncio.wait_for(first, 2)
                assert cancelled.is_set() == merge
            await s.core.debounce.flush_session(ROOM)
            assert [c.trigger_text for c in s.contexts] == ["周三几点开会？" + ("\n" + words if merge else "")]
            assert ("merged_into" in sess.dag.nodes["extra"].metadata) == merge
            assert not sess.dag.nodes["first"].reply_to_id
    asyncio.run(run())


@pytest.mark.parametrize("anchor", [0, 1, 2, None])
def test_c07_route_uses_original_vocative_and_generator_uses_complete_input(tmp_path, anchor):
    async def run():
        async with scene(tmp_path) as s:
            lines = ["我今天还要上班。", "明天几点？", "告诉我一下。"]
            if anchor is not None:
                lines[anchor] = "安安，" + lines[anchor]
            for i, line in enumerate(lines):
                await s.enter(str(i), line, at=False, immediate=False)
            await s.core.debounce.flush_session(ROOM)
            assert len(s.decisions) == 1
            inp = s.decisions[0]
            assert inp.text == "\n".join(lines) and not inp.explicit_mention
            assert inp.vocative_mention == inp.routing.bot_is_addressee == (anchor is not None)
            if anchor is not None:
                assert inp.routing.addressee_ids == ("bot",) and inp.msg_id == str(anchor)
                assert s.contexts[0].trigger_text == inp.text
            else:
                assert not s.sent
    asyncio.run(run())


def test_c08_two_real_barge_ins_do_not_force_a_new_speaker_complete(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            now = [100.0]
            buf = s.core.debounce
            buf._clock = buf.pending._clock = lambda: now[0]
            buf.configure(pending_input_timeout=15.0, pending_input_soft_timeout=0)
            observed = {}

            async def decide(inp):
                if inp.user_id == "b":
                    entry = buf.pending.pending_for(ROOM, "b", now=now[0])
                    observed["b"] = (inp.force_complete, entry and (
                        entry.started_at, entry.result.start_time, entry.deadline, entry.coalesce_count,
                    ))
                    if not inp.force_complete:
                        return ParticipationDecision(False, "wait", wait_for_completion=True)
                return await s.decide(inp)

            s.core.decider.decide = decide
            for idx in (1, 2):
                start, finish, cancelled = block_generator(s)
                task = asyncio.create_task(s.enter("a1") if idx == 1 else buf.flush_session(ROOM))
                await asyncio.wait_for(start.wait(), 2)
                now[0] += 1
                await s.enter(f"a{idx + 1}", "还有一点", at=False, immediate=False)
                await asyncio.wait_for(cancelled.wait(), 2)
                await asyncio.wait_for(task, 2)
            now[0] += 1
            await s.enter("b1", "等一下", user="b", immediate=False)
            s.core._reply_generator = s.generate
            await buf.flush_session(ROOM)
            assert s.decisions[-1].force_complete and s.decisions[-1].user_id == "a"
            assert observed["b"] == (False, (103.0, 103.0, 118.0, 0))
            assert buf.pending.active_count(ROOM) == 1
            assert [c.sender_id for c in s.contexts] == ["a"]
    asyncio.run(run())


def test_c04_a_full_room_does_not_drop_the_question_on_claim(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            start, finish, cancelled = block_generator(s)
            s.core.debounce.configure(max_fragments=2)
            a = asyncio.create_task(s.enter("a"))
            await asyncio.wait_for(start.wait(), 2)
            await s.enter("b", "周四呢？", user="b", immediate=False)
            await s.enter("add", "只说周三的就好", at=False, immediate=False)
            finish.set()
            await asyncio.wait_for(a, 2)
            await s.core.debounce.flush_session(ROOM)
            assert not cancelled.is_set()
            assert [m[2] for m in s.sent] == ["a", "b"]
            assert s.contexts[0].trigger_text == "周三几点开会？"
    asyncio.run(run())


def test_c02_stop_while_ingress_hook_is_awaited_only_skips_old_request(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            entered, release = asyncio.Event(), asyncio.Event()

            async def hold(event):
                if event.message_id == "first":
                    entered.set()
                    await release.wait()

            s.core.handle.on("on_turn_ingested", hold)
            task = asyncio.create_task(s.enter("first"))
            await asyncio.wait_for(entered.wait(), 2)
            assert "已停止" in await stop(s, "a")
            await s.enter("next")
            release.set()
            await asyncio.wait_for(task, 2)
            assert [r[2] for r in s.sent] == ["next"]
            assert "当前没有" in await stop(s, "a")
    asyncio.run(run())


def test_c03_c05_stop_quoted_to_a_third_person_does_not_cancel_the_bot(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            start, finish, cancelled = block_generator(s)
            task = asyncio.create_task(s.enter("first"))
            await asyncio.wait_for(start.wait(), 2)
            await s.enter("to-peer", "停止回复", at=False, reply_to_id="other",
                          metadata={"reply_sender_id": "b"}, immediate=False)
            finish.set()
            await asyncio.wait_for(task, 2)
            assert not cancelled.is_set() and [r[2] for r in s.sent] == ["first"]
            assert not s.core.debounce.pending_fragment_count(ROOM)
    asyncio.run(run())


def test_c02_stop_before_first_plan_gets_turn_lock_keeps_other_plan(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            await s.enter("a", immediate=False)
            await s.enter("b", user="b", immediate=False)
            async with s.core._sessions[ROOM].turn_lock:
                task = asyncio.create_task(s.core.debounce.flush_session(ROOM))
                await asyncio.sleep(0)
                assert s.core.debounce.pending_fragment_count(ROOM) == 0
                assert "已停止" in await stop(s, "a")
            await asyncio.wait_for(task, 2)
            assert [r[2] for r in s.sent] == ["b"]
            assert [d.user_id for d in s.decisions] == ["b"]
    asyncio.run(run())


def test_c02_finished_plan_is_not_reported_as_queued_while_another_generates(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            entered, release = asyncio.Event(), asyncio.Event()

            async def generate(ctx, decision):
                if ctx.sender_id == "b":
                    entered.set()
                    await release.wait()
                return await s.generate(ctx, decision)

            s.core._reply_generator = generate
            await s.enter("a", immediate=False)
            await s.enter("b", user="b", immediate=False)
            task = asyncio.create_task(s.core.debounce.flush_session(ROOM))
            await asyncio.wait_for(entered.wait(), 2)
            result = await stop(s, "a")
            release.set()
            await asyncio.wait_for(task, 2)
            assert "当前没有" in result
            assert [r[2] for r in s.sent] == ["a", "b"]
            assert not s.core.debounce.queue._active
    asyncio.run(run())


def test_c02_stop_while_context_waits_does_not_run_decider_after_release(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            entered, release = asyncio.Event(), asyncio.Event()

            async def hold(inp):
                entered.set()
                await release.wait()
                return inp

            s.core.handle.use("before_decision_context", hold)
            task = asyncio.create_task(s.enter("before"))
            await asyncio.wait_for(entered.wait(), 2)
            assert "已停止" in await stop(s, "a")
            release.set()
            await asyncio.wait_for(task, 2)
            assert not s.decisions and not s.contexts and not s.sent
            assert not s.core.debounce.queue._active
    asyncio.run(run())
