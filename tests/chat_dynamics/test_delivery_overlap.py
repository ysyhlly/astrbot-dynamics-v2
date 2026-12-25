"""Real draft, pacing, platform callback and finalization with synthetic I/O."""
import asyncio
import time
from unittest.mock import Mock, patch

import pytest

from chat_dynamics.models import (
    CoreConfig,
    DebounceItem,
    DebounceResult,
    GroupChatMode,
    PacedPlan,
    PacedSegment,
    ParticipationDecision,
    RoutingResult,
)
from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub
from chat_dynamics.services import delivery_control as dc
from chat_dynamics.services.latency_trace import TurnLatencyTrace
from chat_dynamics.services.platform_send import DeliveryUncertain
from chat_dynamics.services.room_rhythm import BatchPlan
from chat_dynamics.services.scheduler import CoreDialogueScheduler, UMOSession

FIRST = "那赶紧缩回被窝里，手伸出来玩手机都冻得慌"
SECOND = "吾辈觉得冬天窝被窝玩手机最难熬的是拿手机的那只手，隔一会儿就得换一只进去暖暖"


class Harness:
    def __init__(self):
        reset_hub()
        self.calls, self.sent = [], []
        self.trigger = time.time()
        self.store = Mock()
        self.store.get_kv.return_value = {}
        with patch("chat_dynamics.services.tuning_sync.restore_persisted_state"):
            self.core = CoreDialogueScheduler(
                handle=register_extension("chat_dynamics", "2.1.1", title="Core", official=True),
                config=CoreConfig(takeover_all=True, bot_names=["安安"], private_chat_enabled=True),
                store=self.store, segment_sender=self.send,
            )
        self.core._invoke_pacer = self.pace
        self.core._persist_session_locked = Mock()
        self.core.room_budget.record_bot_reply = Mock()
        self.core.latency_tracker.record = Mock()
        self.delay = 0

    async def pace(self, text, **kwargs):
        return PacedPlan([PacedSegment(text=part, delay_seconds=self.delay) for part in text.split("|")])

    async def send(self, umo, gid, text, meta):
        self.calls.append(text)
        return {"message_id": 100 + len(self.calls)}

    async def reply(self, uid="b", text=SECOND, *, room="g", direct=False, ongoing=False,
                    trigger="今天好冷", quote="", routing=None, attachments=None, private=False, extra=None):
        umo = ("qq:FriendMessage:" if private else "qq:group:") + room
        gid = "" if private else room
        sess = self.core._sessions.setdefault(umo, UMOSession(umo, gid, is_private=private))
        mid = "msg" + uid
        item = DebounceItem(trigger, None, self.trigger, msg_id=mid, user_id=uid, reply_to_id=quote)
        turn = DebounceResult(umo, uid, trigger, [item])
        delivery, keys = dc.register_active_delivery(
            self.core, umo=umo, target_speakers={uid}, is_private=private, can_barge_in_pre_send=True,
        )
        try:
            return await dc.build_and_deliver_draft(
                self.core, sess=sess, turn=turn, batch_plan=BatchPlan(item, [item], [], trigger, False, direct, set(), []),
                delivery=delivery, ctx=ReplyContext(umo=umo, group_id=gid, persona_id="", trigger_text=trigger,
                                                   sender_id=uid, sender_name=uid, history=[], extra=extra or {}),
                umo=umo, group_id=gid, msg_id=mid, target_uid=uid, target_text=trigger, persona_id="",
                vibe_mode=GroupChatMode.CHILL_FADE, mpm=0, routing=routing or RoutingResult(),
                decision=ParticipationDecision(True, action="reply"), draft_text=text, staged_atts=attachments or [],
                short_close=False, allow_ambient_skip=not (direct or ongoing or private), is_direct=direct,
                is_ongoing=ongoing, snapshot_id=7, budget_enter=time.monotonic(),
                trace=TurnLatencyTrace(umo=umo), pending_sent=self.sent,
            )
        finally:
            dc.unregister_active_delivery(self.core, delivery, keys)


def test_pending_trigger_split_receipts_no_duplicate_accounting():
    async def run():
        h = Harness()
        assert await h.reply("a", FIRST.replace("，", "|"), ongoing=True)
        assert not await h.reply(attachments=[{"sticker_id": "s"}])
        assert len(h.calls) == 2 and len(h.sent) == 1
        assert h.sent[0].metadata["platform_msg_ids"] == ["101", "102"]
        sess = h.core._sessions["qq:group:g"]
        assert sess.reply_count == len(sess.dag.nodes) == 1
        h.core.room_budget.record_bot_reply.assert_called_once()
        h.core.latency_tracker.record.assert_called_once()
        h.store.record_decision.assert_called_once()
        assert h.store.record_decision.call_args.kwargs["reason"] == "ambient_delivery_overlap"
        assert not h.store.update_decision_snapshot_action.call_args.kwargs["decision_json"]["should_reply"]
        assert not h.core._delivery_platform_msg_ids
        await h.core.close()
    asyncio.run(run())


@pytest.mark.parametrize("kwargs", [
    {"direct": True}, {"ongoing": True}, {"quote": "old"}, {"trigger": "安安，今天好冷"},
    {"routing": RoutingResult(vocative_mention=True)}, {"routing": RoutingResult(explicit_reply_to_bot=True)},
    {"trigger": "怎么解决手冷"}, {"trigger": "结果我找到办法了"}, {"room": "other"},
    {"text": "窝在被窝玩手机最难熬的是手，结果猫把手机抢走了"},
    {"text": "窝被窝玩手机最难熬的是手，哈哈这叫手冻模式"},
    {"text": "被窝里玩手机，手机掉下来砸脸可比手冷痛多了"},
    {"text": "明天一起去看流星雨吧"}, {"text": "", "attachments": [{"sticker_id": "s"}]},
])
def test_protected(kwargs):
    async def run():
        h = Harness()
        assert await h.reply("a", FIRST, ongoing=True)
        assert await h.reply(**kwargs)
        assert len(h.sent) == 2
        await h.core.close()
    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["ok", "failed", "uncertain", "missing", "error", "cancel", "shutdown"])
def test_adjacent_dispatch(outcome):
    async def run():
        h = Harness()
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(umo, gid, text, meta):
            if text != FIRST:
                return await h.send(umo, gid, text, meta)
            entered.set()
            await release.wait()
            if outcome == "uncertain":
                raise DeliveryUncertain()
            if outcome == "error":
                meta["_platform_msg_ids"].append("999")
                raise RuntimeError("transport failed")
            if outcome == "failed":
                return False
            if outcome == "missing":
                return True
            meta["_platform_msg_ids"].append("999")
            return True

        h.core._segment_sender = send
        first = asyncio.create_task(h.reply("a", FIRST, ongoing=True))
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(h.reply())
        await asyncio.sleep(0)
        assert not h.calls
        if outcome == "shutdown":
            await h.core.close()
            assert not await asyncio.wait_for(second, 1)
        if outcome in ("cancel", "shutdown"):
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            release.set()
            await first
        assert await asyncio.wait_for(second, 1) == (outcome not in ("ok", "shutdown"))
        assert not h.core._sessions["qq:group:g"].dag._delivery_overlap.pending
        if outcome != "shutdown":
            await h.core.close()
    asyncio.run(run())


def test_receipt_during_opening_pace():
    async def run():
        h = Harness()
        entered, release = asyncio.Event(), asyncio.Event()

        async def sleep(_):
            entered.set()
            await release.wait()

        h.core._sleep = sleep
        h.delay = 1
        second = asyncio.create_task(h.reply())
        await asyncio.wait_for(entered.wait(), 1)
        h.delay = 0
        assert await h.reply("a", FIRST, ongoing=True)
        release.set()
        assert not await second
        assert h.calls == [FIRST]
        await h.core.close()
    asyncio.run(run())

@pytest.mark.parametrize("case", ["new_trigger", "expired", "topic", "private", "reset", "same_subject"])
def test_boundaries(case):
    async def run():
        h = Harness()
        private = case == "private"
        routing = RoutingResult(topic_id="old", topic_confidence=1)
        assert await h.reply("a", FIRST, ongoing=True, routing=routing, private=private)
        sess = next(iter(h.core._sessions.values()))
        text = SECOND
        if case == "private":
            assert not hasattr(sess.dag, "_delivery_overlap")
        elif case == "new_trigger":
            h.trigger = time.time() + 0.01
        elif case == "expired":
            state = sess.dag._delivery_overlap
            state.last = (time.monotonic() - 30, *state.last[1:])
        elif case == "topic":
            routing = RoutingResult(topic_id="new", topic_confidence=1)
        elif case == "reset":
            sess.dag = type(sess.dag)(sess.umo)
        elif case == "same_subject":
            text = FIRST.replace("冻", "热")
        assert await h.reply(text=text, routing=routing, private=private)
        assert len(h.sent) == 2
        await h.core.close()
    asyncio.run(run())


def test_replaced_graph_during_pacing():
    async def run():
        h = Harness()
        h.delay = 1

        async def reset(_):
            sess = h.core._sessions["qq:group:g"]
            sess.dag = type(sess.dag)(sess.umo)

        h.core._sleep = reset
        assert not await h.reply()
        assert not h.calls and not h.sent
        await h.core.close()
    asyncio.run(run())


@pytest.mark.parametrize(("trigger", "protected"), [
    ("这个开关留着干嘛的，装饰啊\n窝在被窝里玩手机多好", False),
    ("我心里特别难受，能陪陪我吗", True),
    ("刚刚同学昏倒了", True),
    ("冷成这样我该怎么办", True),
    ("你这是干嘛", True),
    ("我想有人安慰一下", True),
])
def test_supportive_label_alone_does_not_mask_overlapping_statement(trigger, protected):
    async def run():
        h = Harness()
        try:
            assert await h.reply("a", FIRST, ongoing=True, extra={"expression_mode": "support"})
            outcome = await h.reply("b", SECOND.replace("，", "，|"), trigger=trigger,
                                    extra={"expression_mode": "support"})
            assert bool(outcome) == protected
            assert len(h.sent) == (2 if protected else 1)
        finally:
            await h.core.close()
    asyncio.run(run())
