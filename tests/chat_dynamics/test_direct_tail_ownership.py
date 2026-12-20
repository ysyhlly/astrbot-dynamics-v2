"""Offline clock replays for direct-address timing and same-speaker ownership."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from chat_dynamics.models import CoreConfig, DebounceResult
from chat_dynamics.sdk import register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler, DebounceBuffer
from chat_dynamics.services.debounce import ROOM_SLOT_KEY
from chat_dynamics.services.delivery_control import register_active_delivery
from chat_dynamics.services.room_rhythm import plan_batch_turns
from chat_dynamics.store import CoreSessionStore


class _Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


def _scheduler(tmp_path: Path, clock: _Clock) -> CoreDialogueScheduler:
    reset_hub()
    store = CoreSessionStore(tmp_path / "timing.db")
    store.init()
    scheduler = CoreDialogueScheduler(
        handle=register_extension("chat_dynamics", "2.1.1", title="Core", official=True),
        config=CoreConfig(enable=True, takeover_all=True, bot_names=["安安", "夏目安安", "Mika"]),
        store=store,
    )
    scheduler.debounce._clock = clock
    scheduler.debounce.pending._clock = clock
    return scheduler


def test_direct_wait_windows_are_selected_only_for_the_addressee(tmp_path: Path) -> None:
    async def run() -> None:
        clock = _Clock()
        scheduler = _scheduler(tmp_path, clock)
        cases = [
            ("安安", [], "", 0.75), ("夏目安安", [], "", 0.75), ("mika", [], "", 0.75),
            ("安安，快看！", [], "", 1.2), ("安安快看？", [], "", 1.2), ("安安在吗？", [], "", 0.35),
            ("安安？", [], "", 0.35), ("夏目安安，在吗", [], "", 0.60), ("安安在干嘛", [], "", 0.60),
            ("吃饭了吗", ["bot"], "", 0.60), ("你怎么看", [], "bot", 0.60),
            ("你在吗？", ["bot"], "", 0.35), ("你还记得上次说的事吧", ["bot"], "", 0.35),
            ("[图片]", ["bot"], "", 1.2), ("我想问个事", ["bot"], "", 1.2),
            ("安安，等一下", [], "", 5.0), ("安安，", [], "", 5.0), ("如果", ["bot"], "", 5.0),
            ("在吗", [], "", 2.0), ("路过问一下？", [], "", 2.0),
            ("我昨天看见安安", [], "", 2.0), ("安安稳稳", [], "", 2.0), ("Mikasa", [], "", 2.0),
            ("Mikasa在吗", [], "", 2.0), ("安安吃饭了吗", [], "", 0.60),
            ("安安", ["bob"], "", 2.0), ("安安在吗", [], "bob", 2.0),
            ("在吗", ["bob"], "bot", 2.0), ("在吗", ["bot", "bob"], "", 0.60),
        ]
        try:
            for i, (text, mentions, quoted, expected) in enumerate(cases):
                umo = f"qq:group:{i}"
                await scheduler.ingest_message(
                    umo=umo, group_id=str(i), user_id="a", sender_name="Alice", text=text,
                    mentioned_users=mentions, reply_to_id="q" if quoted else "",
                    metadata={"reply_to_sender_id": quoted} if quoted else {},
                )
                slot = scheduler.debounce._slots[umo, ROOM_SLOT_KEY]
                assert slot.due_at - clock.now == pytest.approx(expected), (text, mentions, quoted)
        finally:
            await scheduler.close()
            scheduler.store.close()

    asyncio.run(run())


def test_interruption_does_not_move_deadline_or_steal_followup(tmp_path: Path) -> None:
    async def run() -> None:
        clock = _Clock()
        scheduler = _scheduler(tmp_path, clock)
        buf, umo = scheduler.debounce, "qq:group:g"
        flushed: list[DebounceResult] = []

        async def collect(result: DebounceResult) -> None:
            flushed.append(result)

        scheduler._on_turn_flushed = collect

        async def enter(user: str, text: str, mid: str, **kwargs) -> None:
            await scheduler.ingest_message(
                umo=umo, group_id="g", user_id=user, sender_name=user, text=text, msg_id=mid, **kwargs,
            )

        try:
            await enter("a", "安安", "1")
            slot = buf._slots[umo, ROOM_SLOT_KEY]
            original = (slot.timer_task, slot.due_at, slot.last_touch_time, slot.epoch)
            clock.now += 0.2
            await enter("b", "但是", "2")
            await enter("c", "换个话题，明天去哪？", "3")
            await enter("a", "我改天再说，", "4", mentioned_users=["b"])
            await enter("a", "换个话题", "5", reply_to_id="3")
            assert (slot.timer_task, slot.due_at, slot.last_touch_time, slot.epoch) == original
            assert not slot.was_extended
            clock.now += 0.4
            await enter("a", "等一下", "6")
            assert slot.due_at - clock.now == pytest.approx(5.0)
            clock.now += 0.5
            await enter("b", "好了！", "7")
            assert slot.due_at - clock.now == pytest.approx(4.5)
            await enter("a", "更正一下，是明天吗？", "8")
            assert slot.due_at - clock.now == pytest.approx(0.35)
            assert await buf.flush_session(umo) == 1
            plans = plan_batch_turns(
                flushed[0], bot_id="bot", bot_names=tuple(scheduler.config.bot_names), dag=scheduler._sessions[umo].dag,
            )
            assert len(plans) == 1
            assert [it.msg_id for it in plans[0].target_items] == ["1", "6", "8"]
            assert plans[0].primary_item.user_id == "a"
            assert flushed[0].was_extended
        finally:
            await scheduler.close()
            scheduler.store.close()

    asyncio.run(run())


def test_busy_resume_uses_owner_deadline_and_bystanders_cannot_evict_owner() -> None:
    async def run() -> None:
        clock = _Clock()
        buf = DebounceBuffer(clock=clock, max_fragments=3)
        flushed: list[DebounceResult] = []

        async def collect(result: DebounceResult) -> None:
            flushed.append(result)

        try:
            await buf.set_umo_busy("g", True)
            await buf.ingest("g", "a", "在吗", None, collect, room_batch=True, direct_tail=True)
            slot = buf._slots["g", ROOM_SLOT_KEY]
            clock.now += 0.59
            for _ in range(5):
                await buf.ingest("g", "b", "等一下", None, collect, room_batch=True)
            await buf.set_umo_busy("g", False)
            assert slot.due_at - clock.now == pytest.approx(0.05)
            await buf.flush_session("g")
            assert flushed[0].user_id == "a"
            assert flushed[0].speaker_ids == ["a", "b"]
            assert flushed[0].metadata["dropped_fragments"] == 3
            await buf.ingest("g", "b", "普通群聊", None, collect, room_batch=True)
            assert slot.due_at - clock.now == pytest.approx(2.0)
        finally:
            await buf.close()

    asyncio.run(run())


def test_only_a_genuine_continuation_can_cancel_or_claim_the_inflight_request(tmp_path: Path) -> None:
    async def run() -> None:
        clock = _Clock()
        scheduler = _scheduler(tmp_path, clock)
        buf, umo = scheduler.debounce, "qq:group:g"
        flushed: list[DebounceResult] = []

        async def collect(result: DebounceResult) -> None:
            flushed.append(result)

        scheduler._on_turn_flushed = collect
        try:
            await scheduler.ingest_message(
                umo=umo, group_id="g", user_id="a", sender_name="Alice", text="安安", msg_id="m1",
            )
            await buf.flush_session(umo)
            buf.begin_judging(flushed[0])
            delivery, _ = register_active_delivery(
                scheduler, umo=umo, target_speakers={"a"}, is_private=False, can_barge_in_pre_send=True,
            )
            await scheduler.ingest_message(
                umo=umo, group_id="g", user_id="a", sender_name="Alice", text="换个话题", msg_id="m2",
                metadata={"mentioned_ids": ["b"]},
            )
            await scheduler.ingest_message(
                umo=umo, group_id="g", user_id="a", sender_name="Alice", text="等一下", msg_id="m3",
                reply_to_id="older", metadata={"reply_to_sender_id": "b"},
            )
            assert not delivery.cancel_ev.is_set() and buf.is_turn_current(flushed[0])
            assert not buf.pending_fragment_count(umo)
            assert "m2" in scheduler._sessions[umo].dag.nodes and "m3" in scheduler._sessions[umo].dag.nodes
            await scheduler.ingest_message(
                umo=umo, group_id="g", user_id="a", sender_name="Alice", text="别回了", msg_id="m4",
            )
            assert delivery.cancel_ev.is_set() and not buf.is_turn_current(flushed[0])
            await buf.flush_session(umo)
            assert [it.msg_id for it in flushed[1].items] == ["m1", "m4"]
            assert flushed[1].metadata["has_direct_tail"]
        finally:
            await scheduler.close()
            scheduler.store.close()

    asyncio.run(run())


def test_tuned_windows_and_split_multi_direct_are_preserved(tmp_path: Path) -> None:
    async def run() -> None:
        clock = _Clock()
        scheduler = _scheduler(tmp_path, clock)
        buf, umo = scheduler.debounce, "qq:group:g"
        buf.configure(direct_tail_seconds=0.48, direct_complete_tail_seconds=0.25)
        flushed: list[DebounceResult] = []

        async def collect(result: DebounceResult) -> None:
            flushed.append(result)

        scheduler._on_turn_flushed = collect
        try:
            for user, text, mid, mentions, wait in [
                ("a", "安安", "1", [], 0.48), ("b", "帮我看看？", "2", ["bot"], 0.25),
                ("a", "在吗", "3", [], 0.48), ("c", "因为", "4", [], 0.48),
            ]:
                await scheduler.ingest_message(
                    umo=umo, group_id="g", user_id=user, sender_name=user, text=text, msg_id=mid, mentioned_users=mentions,
                )
                assert buf._slots[umo, ROOM_SLOT_KEY].due_at - clock.now == pytest.approx(wait)
            await buf.flush_session(umo)
            plans = plan_batch_turns(
                flushed[0], bot_id="bot", bot_names=tuple(scheduler.config.bot_names), dag=scheduler._sessions[umo].dag,
            )
            assert [[it.msg_id for it in plan.target_items] for plan in plans] == [["1", "3"], ["2"]]
            assert all(plan.split_multi_direct for plan in plans)
        finally:
            await scheduler.close()
            scheduler.store.close()

    asyncio.run(run())
