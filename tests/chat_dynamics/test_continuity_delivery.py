"""Run continuity through the scheduler and host prompt without contacting QQ or a model."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from test_autonomy_live_regressions import Scene
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.models import GroupChatMode, ParticipationDecision, RoutingResult
from chat_dynamics.sdk import ReplyContext, TurnEvent
from chat_dynamics.services.delivery_finalize import finalize_sent_reply
from chat_dynamics.services.host_adapter import build_reply_inputs, generate_host_reply
from chat_dynamics.services.latency_trace import TurnLatencyTrace
from chat_dynamics.services.prefetch import PrefetchJob, resolve_reply_context
from dynamics_memory.services.runtime import DynamicsMemoryRuntime

ROOM = "qq:GroupMessage:101"
PLAN = "我的论文还差一章，明天继续写"
UPDATE = "今天接着改论文"


@pytest.mark.parametrize("prefetch", [True, False])
@pytest.mark.parametrize("change", ["none", "withdraw", "no_learning", "failed_send"])
def test_cross_day_from_ingestion_to_host_and_receipt(tmp_path, prefetch, change):
    async def run():
        prompts, events, offers = [], [], []

        async def chat(prompt, **kw):
            prompts.append(prompt)
            return "论文最后一章最费劲啦"

        async def generate(ctx, decision):
            return await generate_host_reply(SimpleNamespace(), SimpleNamespace(chat=chat), ctx,
                                             configured_provider_id="offline")

        async def send(umo, gid, text, meta):
            return False if change == "failed_send" else ["actual-id"]

        async def decide(*args):
            return _jev_answers(reason="ongoing_thread")

        hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=generate)
        scheduler._segment_sender = send
        scheduler.decider.bind_jev_evaluator(decide)
        scheduler.runtime_tuning.update(speculative_prefetch_enabled=prefetch, natural_dialogue_personas=["p"])
        memory = DynamicsMemoryRuntime(tmp_path / "memory.db", hub=hub)
        memory.config.update(enable_vectors=False, enable_rerank=False, impression_enabled=False)

        async def finalize(ctx):
            offers.append(ctx.extra.get("followup_cue_id"))
            if change == "withdraw":
                memory.store.execute("UPDATE evidence SET hidden=1 WHERE message_id='plan'")
            if change == "no_learning":
                ctx.extra["no_learning"] = True
            return ctx

        async def observe(event):
            events.append(event)

        scheduler.handle.use("finalize_reply_context", finalize)
        scheduler.handle.on("after_reply_sent", observe)
        try:
            await hub.bus.emit("on_turn_ingested", TurnEvent(
                ROOM, "101", "user", "雨", PLAN, timestamp=time.time() - 86400, message_id="plan", persona_id="p",
            ))
            await scheduler.ingest_message(umo=ROOM, group_id="101", user_id="user", sender_name="雨",
                                           text="@安安(987654) " + UPDATE, msg_id="update", bot_id="987654",
                                           mentioned_users=["987654"],
                                           persona_id="p", immediate=True)
            cue = memory.store.fetchone("SELECT * FROM followup_cues WHERE category='continuation'")
            assert offers == [cue["id"]]
            valid = change in {"none", "failed_send"}
            assert len(prompts) == 1 and prompts[0].count(PLAN) == int(valid)
            assert bool(cue["consumed_at"]) == (change == "none")
            if change == "failed_send":
                assert not events and not cue["injected_at"]
            else:
                assert len(events) == 1 and events[0].metadata["platform_msg_ids"] == ["actual-id"]
                assert bool(events[0].metadata["followup_cue_id"]) == valid
        finally:
            await scheduler.close()
            memory.dispose()
            store.close()

    asyncio.run(run())


def test_prefetch_guard_sees_final_recipient(tmp_path):
    async def run():
        hub, scheduler, store = _make_scheduler(tmp_path)
        try:
            sess = scheduler._get_or_create_session(ROOM, group_id="101", persona_id="p")
            early = ReplyContext(ROOM, "101", "p", UPDATE, "user", extra={"routing": {"bot_is_addressee": True}})
            early.add_block("followup_cue", PLAN)
            early.extra["followup_cue_id"] = 1
            early.prefetch_valid = lambda: early.extra["routing"]["bot_is_addressee"]
            task = asyncio.create_task(asyncio.sleep(0, result=early))
            trace = TurnLatencyTrace(umo=ROOM)
            cancelled, ctx = await resolve_reply_context(
                bus=hub.bus, prefetch=PrefetchJob("minimal", task, time.monotonic()), cancel_ev=None,
                final_tier="minimal", decision=ParticipationDecision(True, "reply"),
                routing=RoutingResult(addressee_ids=("third",)), umo=ROOM, group_id="101", persona_id="p",
                target_text=UPDATE, target_uid="user", sender_name="雨", msg_id="msg", history=[], vibe_mode_value="",
                image_attachments=[], trigger_event=None, is_private=False, multi_speaker_ambient=False,
                reply_meta={}, dag=sess.dag, image_store=None, runtime_tuning={}, goal_block="", timeout=1, trace=trace,
            )
            assert not cancelled and not trace.prefetch_hit and ctx is not early
            assert PLAN not in build_reply_inputs(ctx)[1] and not ctx.extra.get("followup_cue_id")
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_attachment_receipt_cannot_consume_unsent_text(tmp_path):
    async def run():
        hub, scheduler, store = _make_scheduler(tmp_path)
        memory = DynamicsMemoryRuntime(tmp_path / "memory.db", hub=hub)
        try:
            sess = scheduler._get_or_create_session(ROOM, group_id="101", persona_id="p")
            cue = memory.followup_queue.enqueue_cue(umo=ROOM, member_id="user", summary="明天要考试",
                                                     persona_id="p", group_id="101", now=time.time() - 86400)
            assert cue
            ctx = ReplyContext(ROOM, "101", "p", "刚交卷啦", "user", extra={"followup_cue_id": cue})
            event = await finalize_sent_reply(
                scheduler, sess=sess, umo=ROOM, group_id="101", msg_id="q", persona_id="p",
                vibe_mode=GroupChatMode.CHILL_FADE, routing=RoutingResult(), is_direct=True, is_ongoing=False,
                draft_text="考试怎么样了？", sent_segments=[], sent_att_records=[{"type": "image"}],
                first_sent_ts=time.time(), reply_ctx=ctx, platform_msg_ids=["image-receipt"],
            )
            assert not event.reply_text and event.metadata["attachments"]
            assert not memory.store.fetchone("SELECT injected_at FROM followup_cues WHERE id=?", (cue,))["injected_at"]
            assert not memory.store.fetchone("SELECT 1 FROM evidence WHERE role='assistant'")
        finally:
            await scheduler.close()
            memory.dispose()
            store.close()

    asyncio.run(run())


@pytest.mark.parametrize("rewrite", ["draft", "pacer"])
def test_autonomous_followup_rejects_rewritten_commitment(tmp_path, rewrite):
    async def run():
        scene = Scene(tmp_path)
        try:
            cue = scene.cue()
            scene.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            scene.draft = "上次那台电脑后来修好了没"
            extension = scene.hub.register_extension("rewrite", "1")

            async def alter(draft):
                draft.text = "我今晚一定陪你去修电脑"
                return draft

            if rewrite == "draft":
                extension.use("after_reply_draft", alter)
            else:
                extension.register_slot("chat.pacer", "changed", lambda **kw: ["今晚我去修电脑"])
                scene.hub.slots.set_active("chat.pacer", "changed")
            result = await scene.run()
            assert not scene.captured and result["reason"] == "send_blocked:followup_changed"
            assert scene.mem.store.fetchone("SELECT status FROM followup_cues WHERE id=?", (cue,))["status"] == "pending"
        finally:
            await scene.close()

    asyncio.run(run())


def test_paired_history_does_not_duplicate_a_shared_event_or_remove_creative_context():
    ctx = ReplyContext(ROOM, "101", "p", UPDATE, "user", extra={"context_tier": "minimal"})
    ctx.add_block("past_exchange", "旧的本人交流")
    ctx.add_block("autonomy_experience", "创作偏好")
    assert "旧的本人交流" in build_reply_inputs(ctx)[1]
    ctx.add_block("shared_moment", "两人都提到蓝色钟楼")
    system, prompt = build_reply_inputs(ctx)
    assert "旧的本人交流" not in prompt and "创作偏好" in prompt
    assert prompt.count("蓝色钟楼") == 1 and "蓝色钟楼" not in system
