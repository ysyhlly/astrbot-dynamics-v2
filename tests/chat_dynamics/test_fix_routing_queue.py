"""Offline busy-room replays using the scheduler and real queue registrations."""

import asyncio

import pytest
from test_audit_core_lifecycle import ROOM, scene
from test_audit_core_turns import block_generator, stop

from chat_dynamics.services.debounce import ROOM_SLOT_KEY, DebounceBuffer
from chat_dynamics.services.debounce_queue import MAX_READY_BATCHES


def clock_for(buf):
    now = [0.0]
    buf._clock = buf.pending._clock = lambda: now[0]
    return now


@pytest.mark.parametrize("kind", ["direct", "self_quote", "plain", "multi_edit", "non_date", "replace"])
def test_c01_edit_unstarted_plan_in_place_preserves_evidence_and_order(tmp_path, kind):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            now = clock_for(buf)
            started, release, cancelled = block_generator(s)
            quotes, plans = [], []
            generate = s.core._generate_and_deliver

            async def capture(**kw):
                plans.append(kw["batch_plan"])
                return await generate(**kw)

            async def send(*args):
                quotes.append(args[-1].get("reply_to_msg_id"))
                return await s.send(*args)

            s.core._generate_and_deliver = capture
            s.core._segment_sender = send
            original = object()
            await s.enter("a", "甲的问题", immediate=False)
            await s.enter("note", "路过", user="c", at=False, immediate=False)
            await s.enter("b", "周三开会吗？", user="b", event=original, immediate=False)
            task = asyncio.create_task(buf.flush_session(ROOM))
            await asyncio.wait_for(started.wait(), 2)
            now[0] = 2
            correction = {"non_date": "更正一下，地点是东楼", "replace": "不是周三，是周四"}.get(
                kind, "刚说错了，是周四，不是周三"
            )
            await s.enter("b-fix", correction, user="b", at=kind == "direct", immediate=False,
                          reply_to_id="b" if kind == "self_quote" else "")
            if kind == "multi_edit":
                await s.enter("b-fix2", "说错了，是周五", user="b", at=False, immediate=False)
            assert not cancelled.is_set() and len(s.decisions) == 1
            release.set()
            await asyncio.wait_for(task, 2)
            await buf.flush_session(ROOM)
            assert [(row.user_id, row.msg_id) for row in s.decisions] == [("a", "a"), ("b", "b")]
            assert [row[2] for row in s.sent] == quotes == ["a", "b"]
            assert s.contexts[0].trigger_text == "甲的问题"
            expected = {"multi_edit": "周五开会吗？", "non_date": "周三开会吗？\n【更正，以此为准】更正一下，地点是东楼"}
            assert s.contexts[1].trigger_text == s.decisions[1].text == expected.get(kind, "周四开会吗？")
            assert plans[1].primary_item.event is original
            assert [it.msg_id for it in plans[1].background_items] == ["a", "note"]
            assert [it.text for it in plans[1].target_items[:2]] == ["周三开会吗？", correction]
            assert s.core._sessions[ROOM].dag.nodes["b-fix"].metadata["merged_into"] == "b"
            assert not buf.queue._active and not buf.ready.rooms and not buf.pending._entries
    asyncio.run(run())


@pytest.mark.parametrize("action", ["stop", "topic", "peer", "other", "shadow", "reset"])
def test_c01_queued_edits_respect_recipient_stop_shadow_and_reset(tmp_path, action):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            clock_for(buf)
            started, release, _ = block_generator(s)
            await s.enter("a", "甲的问题", immediate=False)
            await s.enter("b", "周三开会吗？", user="b", immediate=False)
            task = asyncio.create_task(buf.flush_session(ROOM))
            await asyncio.wait_for(started.wait(), 2)
            if action == "topic":
                await s.enter("b2", "换个话题，晚饭吃什么？", user="b", immediate=False)
            else:
                await s.enter("edit", "说错了，是周四", user="c" if action == "other" else "b",
                              reply_to_id="a" if action == "peer" else "", at=False, immediate=False,
                              observe_only=action == "shadow")
            if action == "stop":
                assert "已停止" in await stop(s, "b")
                await s.enter("next", "下一个问题？", user="b", immediate=False)
            elif action == "reset":
                await s.core.reset_session(ROOM)
                await s.enter("next", "下一个问题？", user="b")
            release.set()
            await asyncio.wait_for(task, 2)
            await buf.flush_session(ROOM)
            expected = ["甲的问题", "周三开会吗？"]
            if action == "topic":
                expected.append("换个话题，晚饭吃什么？")
            if action in ("stop", "reset"):
                expected = (["甲的问题"] if action == "stop" else []) + ["下一个问题？"]
            assert [ctx.trigger_text for ctx in s.contexts] == expected
            assert not buf.queue._active and not buf.ready.rooms
    asyncio.run(run())


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("boundary", ["topic", "name", "cap", "fragments"])
def test_c02_boundaries_preserve_fifo_and_never_join_questions(tmp_path, busy, boundary):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            now = clock_for(buf)
            buf.configure(max_fragments=1 if boundary == "fragments" else 4)
            started, release, _ = block_generator(s)
            if busy:
                first = asyncio.create_task(s.enter("a", "等我回答"))
                await asyncio.wait_for(started.wait(), 2)
            else:
                release.set()
            await s.enter("b1", "会议几点？", user="b", immediate=False)
            now[0] = buf.max_cap if boundary == "cap" else .1
            second = {"topic": "换个话题，吃什么？", "name": "安安，换个话题，吃什么？"}.get(boundary, "吃什么？")
            await s.enter("b2", second, user="b", at=boundary != "name", immediate=not busy)
            if busy:
                assert not s.sent and len(buf.ready.rooms[ROOM].waiting) == 1
                release.set()
                await asyncio.wait_for(first, 2)
            await asyncio.wait_for(buf.flush_session(ROOM), 2)
            assert [row[2] for row in s.sent] == (["a"] if busy else []) + ["b1", "b2"]
            assert [i.text for i in s.decisions][-2:] == ["会议几点？", second]
            assert not buf.queue._active
    asyncio.run(run())


@pytest.mark.parametrize("busy", [True, False])
def test_c02_more_direct_and_ambient_speakers_do_not_postpone_or_evict_first(busy):
    async def run():
        buf = DebounceBuffer(max_fragments=3)
        now = clock_for(buf)
        flushed = []

        async def collect(result):
            flushed.append(result)

        async def enter(uid, text, direct=True):
            await buf.ingest(ROOM, uid, text, None, collect, msg_id=uid, direct_tail=direct, room_batch=True)

        try:
            await buf.set_umo_busy(ROOM, busy)
            await enter("a", "开会吗？")
            slot = buf._slots[ROOM, ROOM_SLOT_KEY]
            original = slot.due_at
            now[0] += .15
            await enter("x", "路过", False)
            await enter("b", "等一下")
            assert slot.due_at == pytest.approx(original)
            await enter("c", "还有我呢？")
            assert [i.msg_id for i in slot.items] == ["a", "b", "c"]
            for i in range(9):
                await enter(str(i), "再问一题？")
            if busy:
                assert not flushed
                await buf.set_umo_busy(ROOM, False)
            await buf.flush_session(ROOM)
            assert [i.msg_id for r in flushed for i in r.items] == ["a", "b", "c", *map(str, range(9))]
            assert all(len(r.items) <= 3 for r in flushed)
            assert flushed[0].metadata["dropped_fragments"] == 1
            assert not buf.queue._active
        finally:
            await buf.close()
    asyncio.run(run())


def test_c02_bounded_busy_overflow_prioritizes_direct_and_reports_saturation(caplog):
    async def run():
        buf = DebounceBuffer(max_fragments=1)
        clock_for(buf)
        flushed = []

        async def collect(result):
            flushed.append(result.user_id)

        async def enter(uid, direct):
            await buf.ingest(ROOM, uid, "问题？", None, collect, direct_tail=direct, room_batch=True, immediate=True)

        try:
            await buf.set_umo_busy(ROOM, True)
            await enter("ambient", False)
            for i in range(MAX_READY_BATCHES + 8):
                await enter(str(i), True)
            assert not flushed
            assert len(buf.ready.rooms[ROOM].waiting) == MAX_READY_BATCHES
            assert buf.ready.dropped_batches == buf.ready.dropped_fragments == 9
            assert "queue full" in caplog.text
            assert len(buf.queue._active) == MAX_READY_BATCHES and not buf._background_tasks
            await buf.set_umo_busy(ROOM, False)
            await asyncio.wait_for(buf.flush_session(ROOM), 2)
            assert flushed == list(map(str, range(MAX_READY_BATCHES)))
            assert not buf.queue._active and not buf.ready.rooms
        finally:
            await buf.close()
    asyncio.run(run())


def test_c02_stop_then_new_generation_under_pressure(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            clock_for(buf)
            started, release, _ = block_generator(s)
            task = asyncio.create_task(s.enter("active"))
            await asyncio.wait_for(started.wait(), 2)
            for i in range(MAX_READY_BATCHES + 3):
                await s.enter(str(i), f"问题{i}？", user="b" if i else "c")
            assert buf.ready.dropped_batches == 3
            assert "已停止" in await stop(s, "b")
            await s.enter("next", "现在几点？", user="b")
            release.set()
            await asyncio.wait_for(task, 2)
            await asyncio.wait_for(buf.flush_session(ROOM), 2)
            assert [row[2] for row in s.sent] == ["active", "0", "next"]
            assert not buf.queue._active and not buf.ready.rooms
    asyncio.run(run())


def test_c02_stop_releases_sealed_questions_even_with_bystanders():
    async def run():
        buf = DebounceBuffer(max_fragments=2)
        clock_for(buf)
        sent = []

        async def collect(result):
            sent.append(result.user_id)

        try:
            await buf.set_umo_busy(ROOM, True)
            for _ in range(MAX_READY_BATCHES + 2):
                await buf.ingest(ROOM, "c", "路过", None, collect, room_batch=True)
                await buf.ingest(ROOM, "b", "问题？", None, collect, room_batch=True, direct_tail=True, immediate=True)
            assert buf.pending_fragment_count(ROOM) == 2 * MAX_READY_BATCHES
            assert not buf._background_tasks
            assert await buf.discard_user(ROOM, "b")
            assert not buf.pending_fragment_count(ROOM) and not buf.queue._active
            await buf.ingest(ROOM, "b", "下一个？", None, collect, room_batch=True, direct_tail=True, immediate=True)
            await buf.set_umo_busy(ROOM, False)
            await buf.flush_session(ROOM)
            assert sent == ["b"] and buf.ready.dropped_batches == 2
        finally:
            await buf.close()
    asyncio.run(run())


def test_c02_callback_can_submit_again_without_waiting_for_itself(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            async def follow_up(event):
                if event.metadata["trigger_msg_id"] == "a":
                    await s.enter("b", "新问题？", user="b")

            s.core.handle.on("after_reply_sent", follow_up)
            await asyncio.wait_for(s.enter("a"), 2)
            await asyncio.wait_for(s.core.debounce.flush_session(ROOM), 2)
            assert [row[2] for row in s.sent] == ["a", "b"]
            assert not s.core.debounce.queue._active
    asyncio.run(run())


def test_c02_automatic_cap_seals_while_busy_then_drains_without_new_input():
    async def run():
        buf = DebounceBuffer(max_cap=0.05)
        completed = asyncio.Event()
        flushed = []

        async def collect(result):
            flushed.append(result.consolidated_text)
            completed.set()

        try:
            await buf.set_umo_busy(ROOM, True)
            await buf.ingest(ROOM, "b", "等一下", None, collect, room_batch=True, direct_tail=True)
            sealed = asyncio.Event()
            enqueue = buf.ready.enqueue

            def observe(turn, callback):
                enqueue(turn, callback)
                sealed.set()

            buf.ready.enqueue = observe
            await asyncio.wait_for(sealed.wait(), 1)
            assert not flushed and buf.active_slot_count(ROOM) == 0
            await buf.set_umo_busy(ROOM, False)
            await asyncio.wait_for(completed.wait(), 1)
            assert flushed == ["等一下"] and not buf.queue._active
        finally:
            await buf.close()
    asyncio.run(run())


def test_c02_first_direct_request_survives_one_member_flood_and_no_claim_loss(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            clock_for(buf)
            started, release, cancelled = block_generator(s)
            task = asyncio.create_task(s.enter("active"))
            await asyncio.wait_for(started.wait(), 2)
            for i in range(MAX_READY_BATCHES):
                await s.enter(f"spam-{i}", "换个话题，再问一题？", user="b")
            await s.enter("other", "我也有问题", user="c")
            assert buf.ready.dropped_batches == 1
            await s.enter("extra", "我的补充", at=False)
            assert not cancelled.is_set()
            release.set()
            await asyncio.wait_for(task, 2)
            await asyncio.wait_for(buf.flush_session(ROOM), 5)
            assert [row[2] for row in s.sent] == [
                "active", *(f"spam-{i}" for i in range(MAX_READY_BATCHES - 1)), "other",
            ]
            assert not buf.queue._active and not buf.ready.rooms
    asyncio.run(run())


def test_c01_correct_latest_sealed_topic_behind_busy_sender(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            clock_for(buf)
            started, release, _ = block_generator(s)
            task = asyncio.create_task(s.enter("active"))
            await asyncio.wait_for(started.wait(), 2)
            await s.enter("one", "周三开会吗？", user="b")
            await s.enter("two", "换个话题，周五吃什么？", user="b")
            await s.enter("fix", "说错了，是周六", user="b", at=False, reply_to_id="two")
            release.set()
            await asyncio.wait_for(task, 2)
            await asyncio.wait_for(buf.flush_session(ROOM), 2)
            assert [(row.msg_id, row.text) for row in s.decisions[1:]] == [
                ("one", "周三开会吗？"), ("two", "换个话题，周六吃什么？"),
            ]
    asyncio.run(run())


def test_c01_full_busy_slot_can_still_accept_correction(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            clock_for(buf)
            buf.configure(max_fragments=1)
            started, release, _ = block_generator(s)
            task = asyncio.create_task(s.enter("active"))
            await asyncio.wait_for(started.wait(), 2)
            await s.enter("one", "东楼开会吗？", user="b", immediate=False)
            await s.enter("edit", "不是东楼，是西楼", user="b", at=False, immediate=False)
            release.set()
            await asyncio.wait_for(task, 2)
            await buf.flush_session(ROOM)
            assert [(row.msg_id, row.text) for row in s.decisions[1:]] == [("one", "西楼开会吗？")]
            assert not buf.ready.dropped_batches
    asyncio.run(run())


def test_c01_c02_rejected_topic_cannot_redirect_correction_to_an_older_one(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            buf = s.core.debounce
            clock_for(buf)
            await buf.set_umo_busy(ROOM, True)
            for i in range(MAX_READY_BATCHES + 1):
                await s.enter(str(i), "周三开会吗？", user="b")
            await s.enter("edit", "说错了，是周四", user="b")
            assert buf.ready.dropped_batches == 2
            room = buf.ready.rooms[ROOM]
            assert not any(batch.corrections for batch in room.waiting)
            assert all(batch.closed == {"b"} for batch in room.waiting)
            await s.core.reset_session(ROOM)
            assert not buf.ready.rooms and not buf.queue._active
    asyncio.run(run())
