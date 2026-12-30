"""Unit & integration tests for rhythm pacing, room batch debounce, ambient budgets, ongoing threads, and homeostatic smoothing."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from chat_dynamics.defaults import (
    AMBIENT_BUDGET_PER_MINUTE,
    DEFAULT_AMBIENT_COOLDOWN_SECONDS,
    DEFAULT_BASE_THINKING_DELAY,
    DEFAULT_CHARS_PER_SECOND,
    DEFAULT_DIRECT_TAIL_SECONDS,
    DEFAULT_INTER_BURST_INTERVAL,
    DEFAULT_MAX_FRAGMENT_CHARS,
    DEFAULT_MAX_REPLY_FRAGMENTS,
    DEFAULT_NAME_REPLY_THRESHOLD,
    DEFAULT_ONGOING_THREAD_WINDOW_SECONDS,
    DEFAULT_PRIVATE_DELAY_SCALE,
    DEFAULT_QUOTE_REPLY_THRESHOLD,
    LENGTH_GOALS_ZH,
    LENGTH_MAX_FRAGMENTS,
)
from chat_dynamics.models import (
    CoreConfig,
    DebounceItem,
    DebounceResult,
    DecisionInput,
    GroupChatMode,
    ParticipationDecision,
    RoomTelemetrics,
    RoutingResult,
)
from chat_dynamics.sdk import LLMGateway, ReplyContext, ReplyDraft, register_extension, reset_hub
from chat_dynamics.services import (
    BuiltinPacer,
    BuiltinParticipationDecider,
    ConversationDAG,
    ConversationRouter,
    CoreDialogueScheduler,
    DebounceBuffer,
)
from chat_dynamics.services.console_ops import run_turn_replay, save_full_core_config
from chat_dynamics.services.room_rhythm import (
    SINGLE_POINT_BATCH_PROMPT_ZH,
    RoomBudgetTracker,
    plan_batch_turn,
)
from chat_dynamics.store import CoreSessionStore


def _jev_answers(
    *,
    join: float = 0.85,
    action: str = "reply",
    confidence: float = 0.85,
    length: str = "normal",
    reason: str = "open_group_topic",
) -> dict[str, Any]:
    action_keys = ("ignore", "acknowledge", "clarify", "reply", "close")
    rem_a = round((1.0 - confidence) / (len(action_keys) - 1), 4)
    action_probs = {k: (confidence if k == action else rem_a) for k in action_keys}
    state = "observing" if action == "ignore" else "casual"
    state_probs = {
        k: (0.85 if k == state else 0.03)
        for k in ("observing", "casual", "focused", "supportive", "playful", "disengaging")
    }
    len_probs = {k: (0.8 if k == length else 0.1) for k in ("brief", "normal", "detailed")}
    reason_probs = {
        k: (0.86 if k == reason else 0.02)
        for k in (
            "addressed_request",
            "addressed_question",
            "ongoing_thread",
            "open_group_topic",
            "social_signal",
            "other_recipient",
            "boundary_or_sensitive",
            "low_value_chatter",
        )
    }
    return {
        "join": {"type": "noul", "noul": join},
        "action": {"type": "choice", "choice": action, "confidence": confidence, "probabilities": action_probs},
        "state": {"type": "choice", "choice": state, "confidence": 0.85, "probabilities": state_probs},
        "length": {"type": "choice", "choice": length, "confidence": 0.80, "probabilities": len_probs},
        "reason": {"type": "choice", "choice": reason, "confidence": 0.86, "probabilities": reason_probs},
    }


def _make_scheduler(
    tmp_path: Path,
    *,
    config: CoreConfig | None = None,
    reply_generator: Any = None,
    sent_records: list[tuple[str, str, str, dict[str, Any]]] | None = None,
    seen_contexts: list[ReplyContext] | None = None,
) -> tuple[Any, CoreDialogueScheduler, CoreSessionStore]:
    hub = reset_hub()
    store = CoreSessionStore(tmp_path / "rhythm.db")
    store.init()
    handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
    cfg = config or CoreConfig(
        enable=True,
        takeover_all=True,
        private_chat_enabled=True,
        bot_names=["安安", "Anan"],
        debounce_seconds=0.06,
        participation_backend="jev",
        routing_backend="rerank",
        presence_knob="sensible",
    )

    async def _default_reply(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
        if seen_contexts is not None:
            seen_contexts.append(ctx)
        return "我刚才也想到这个点，感觉确实挺有意思的。"

    async def _send_seg(umo: str, gid: str, text: str, meta: dict[str, Any]) -> None:
        if sent_records is not None:
            sent_records.append((umo, gid, text, meta))

    async def _no_sleep(_sec: float) -> None:
        return None

    scheduler = CoreDialogueScheduler(
        handle=handle,
        config=cfg,
        store=store,
        reply_generator=reply_generator or _default_reply,
        segment_sender=_send_seg,
        sleep_fn=_no_sleep,
    )
    return hub, scheduler, store


# ---------------------------------------------------------------------------
# 1. Pacer typing rhythm, opening floor, private scale & length caps
# ---------------------------------------------------------------------------


def test_pacer_human_typing_rhythm_private_scale_opening_floor_and_length_caps() -> None:
    assert DEFAULT_CHARS_PER_SECOND == 10.0
    assert DEFAULT_BASE_THINKING_DELAY == 0.8
    assert DEFAULT_INTER_BURST_INTERVAL == 2.0
    assert DEFAULT_MAX_REPLY_FRAGMENTS == 3
    assert DEFAULT_MAX_FRAGMENT_CHARS == 70
    assert DEFAULT_PRIVATE_DELAY_SCALE == 0.65
    assert DEFAULT_DIRECT_TAIL_SECONDS == 1.2
    assert LENGTH_MAX_FRAGMENTS == {"brief": 1, "normal": 3, "detailed": 4}

    pacer = BuiltinPacer()

    # Group inter-burst delays scale naturally into ~2.0-4.5s across typical bubble lengths.
    medium_frag = "其实这个办法试下来挺顺手的，你可以先从小范围开始试试看。"
    short_frag = "那咱们明天下午再看下吧"
    d_group_short = pacer.inter_burst_delay(
        fragment_text=short_frag, mode=GroupChatMode.SERIOUS_INQUIRY, jitter_seed="s1"
    )
    d_group_med = pacer.inter_burst_delay(
        fragment_text=medium_frag, mode=GroupChatMode.SERIOUS_INQUIRY, jitter_seed="s2"
    )
    d_group_banter = pacer.inter_burst_delay(
        fragment_text=medium_frag, mode=GroupChatMode.FAST_BANTER, mpm=14.0, jitter_seed="s2"
    )
    d_group_chill = pacer.inter_burst_delay(
        fragment_text=medium_frag, mode=GroupChatMode.CHILL_FADE, mpm=2.0, jitter_seed="s2"
    )
    assert 2.0 <= d_group_short <= 3.0
    assert 3.0 <= d_group_med <= 4.8
    assert d_group_banter < d_group_med < d_group_chill

    # Private chat is noticeably lighter (~1.2-2.8s) via private_delay_scale=0.65.
    d_priv_short = pacer.inter_burst_delay(
        fragment_text=short_frag, mode=GroupChatMode.SERIOUS_INQUIRY, jitter_seed="s1", is_private=True
    )
    d_priv_med = pacer.inter_burst_delay(
        fragment_text=medium_frag, mode=GroupChatMode.SERIOUS_INQUIRY, jitter_seed="s2", is_private=True
    )
    assert 1.2 <= d_priv_short <= 2.2
    assert 1.8 <= d_priv_med <= 3.1
    assert d_priv_short < d_group_short
    assert d_priv_med < d_group_med

    # Default waive_floor_on_slow_gen=True returns 0.0s after slow LLM generation; waive=False preserves floor.
    fast_open = pacer.opening_delay(
        first_fragment=medium_frag, input_text="帮我看下这个怎么处理", mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=0.0, jitter_seed="o1", is_private=False,
    )
    assert pacer.opening_delay(
        first_fragment=medium_frag, input_text="帮我看下这个怎么处理", mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=15.0, jitter_seed="o1", is_private=False,
    ) == 0.0
    assert pacer.opening_delay(
        first_fragment=medium_frag, input_text="帮我看下这个怎么处理", mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=15.0, jitter_seed="o1", is_private=True,
    ) == 0.0
    legacy_pacer = BuiltinPacer(waive_floor_on_slow_gen=False)
    slow_open_group = legacy_pacer.opening_delay(
        first_fragment=medium_frag, input_text="帮我看下这个怎么处理", mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=15.0, jitter_seed="o1", is_private=False,
    )
    slow_open_priv = legacy_pacer.opening_delay(
        first_fragment=medium_frag, input_text="帮我看下这个怎么处理", mode=GroupChatMode.CHILL_FADE,
        elapsed_gen_seconds=15.0, jitter_seed="o1", is_private=True,
    )
    assert 0.6 <= slow_open_group <= 1.0
    assert 0.4 <= slow_open_priv <= 0.7
    assert fast_open > slow_open_group > slow_open_priv

    # Explicit zero-delay configuration still yields 0.0 cleanly.
    zero_pacer = BuiltinPacer(base_thinking_delay=0.0, min_typing_delay=0.0, inter_burst_interval=0.0)
    assert zero_pacer.opening_delay(
        first_fragment="你好", input_text="你好", mode=GroupChatMode.CHILL_FADE, elapsed_gen_seconds=5.0
    ) == 0.0
    assert zero_pacer.inter_burst_delay(fragment_text="测试", mode=GroupChatMode.CHILL_FADE) == 0.0

    # Length-based fragment caps: brief=1, normal<=3, detailed<=4.
    long_multi_para = "\n\n".join(
        [
            "第一段先说一下整体思路，把最核心的约束条件梳理清楚。",
            "第二段补充具体操作步骤，这样大家照着做不容易出错。",
            "第三段提醒一下边界情况，特别是并发和超时场景要注意。",
            "第四段给一个简短的排查清单，方便后续快速定位问题。",
            "第五段做个简短收尾，有问题咱们再一起看。",
        ]
    )
    plan_brief = pacer(text=long_multi_para, mode=GroupChatMode.CHILL_FADE, target_length="brief")
    plan_normal = pacer(text=long_multi_para, mode=GroupChatMode.CHILL_FADE, target_length="normal")
    plan_detailed = pacer(text=long_multi_para, mode=GroupChatMode.CHILL_FADE, target_length="detailed")
    assert len(plan_brief.segments) == 1
    assert 1 <= len(plan_normal.segments) <= 3
    assert len(plan_normal.segments) == 3
    assert len(plan_detailed.segments) == 4


# ---------------------------------------------------------------------------
# 2. Room-level batch debounce, direct short tail, busy-pause, discard_user
# ---------------------------------------------------------------------------


def test_room_batch_debounce_direct_tail_busy_pause_and_discard_user() -> None:
    async def run() -> None:
        flushed: list[DebounceResult] = []

        async def on_flush(res: DebounceResult) -> None:
            flushed.append(res)

        buf = DebounceBuffer(
            base_cooldown=0.14,
            extended_cooldown=0.28,
            max_cap=0.6,
            room_batch_enabled=True,
            direct_tail_seconds=0.05,
        )
        try:
            # 1. Multiple speakers merge into ONE room slot with speaker labels.
            await buf.ingest(
                "qq:g1", "u_a", "今晚去吃火锅吗", None, on_flush,
                sender_name="Alice", msg_id="m1", room_batch=True,
            )
            await buf.ingest(
                "qq:g1", "u_b", "我觉得烤肉也不错", None, on_flush,
                sender_name="Bob", msg_id="m2", room_batch=True,
            )
            assert buf.active_slot_count("qq:g1") == 1
            await asyncio.sleep(0.20)
            assert len(flushed) == 1
            assert flushed[0].is_multi_speaker is True
            assert flushed[0].speaker_ids == ["u_a", "u_b"]
            assert "[Alice]: 今晚去吃火锅吗" in flushed[0].consolidated_text
            assert "[Bob]: 我觉得烤肉也不错" in flushed[0].consolidated_text

            # 2. Direct tail (@bot / quote / private) uses short tail merging a follow-up image.
            flushed.clear()
            await buf.ingest(
                "qq:g1", "u_a", "@bot 帮我看这张图", None, on_flush,
                sender_name="Alice", msg_id="m3", mentioned_users=["bot"],
                room_batch=True, direct_tail=True,
            )
            await asyncio.sleep(0.02)
            assert len(flushed) == 0  # Still inside direct_tail window!
            await buf.ingest(
                "qq:g1", "u_a", "[图片]", None, on_flush,
                sender_name="Alice", msg_id="m4",
                image_attachments=[{"url": "https://img.example/1.png"}],
                room_batch=True, direct_tail=False,
            )
            await asyncio.sleep(0.09)
            assert len(flushed) == 1
            assert flushed[0].message_count == 2
            assert flushed[0].metadata["has_direct_tail"] is True
            assert len(flushed[0].image_attachments) == 1

            # 3. Busy-pause accumulates messages while generating/sending and flushes serially after busy=False.
            flushed.clear()
            await buf.set_umo_busy("qq:g1", True)
            await buf.ingest(
                "qq:g1", "u_a", "发送中到达的第一条", None, on_flush,
                sender_name="Alice", msg_id="m5", room_batch=True, direct_tail=True,
            )
            await asyncio.sleep(0.08)
            assert len(flushed) == 0  # Held while busy!
            await buf.ingest(
                "qq:g1", "u_b", "发送中到达的第二条", None, on_flush,
                sender_name="Bob", msg_id="m6", room_batch=True,
            )
            assert len(flushed) == 0
            await buf.set_umo_busy("qq:g1", False)
            await asyncio.sleep(0.10)
            assert len(flushed) == 1
            assert flushed[0].speaker_ids == ["u_a", "u_b"]

            # 4. discard_user removes ONLY that user from room slot; removing sole user cancels flush.
            flushed.clear()
            await buf.ingest(
                "qq:g1", "u_a", "Alice 的待发", None, on_flush,
                sender_name="Alice", msg_id="m7", room_batch=True,
            )
            await buf.ingest(
                "qq:g1", "u_b", "Bob 的待发", None, on_flush,
                sender_name="Bob", msg_id="m8", room_batch=True,
            )
            assert await buf.discard_user("qq:g1", "u_a") is True
            await asyncio.sleep(0.20)
            assert len(flushed) == 1
            assert flushed[0].speaker_ids == ["u_b"]
            assert "Alice" not in flushed[0].consolidated_text

            flushed.clear()
            await buf.ingest(
                "qq:g1", "u_c", "只有 Carol 一条", None, on_flush,
                sender_name="Carol", msg_id="m9", room_batch=True,
            )
            assert await buf.discard_user("qq:g1", "u_c") is True
            assert buf.pending_fragment_count("qq:g1") == 0
            await asyncio.sleep(0.20)
            assert len(flushed) == 0
        finally:
            await buf.close()

    asyncio.run(run())


def test_scheduler_serial_busy_pause_prevents_interleaving(tmp_path: Path) -> None:
    async def run() -> None:
        gate = asyncio.Event()
        trace: list[str] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def slow_reply(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            trace.append(f"start:{ctx.trigger_text}")
            if "第一轮" in ctx.trigger_text:
                await gate.wait()
            trace.append(f"end:{ctx.trigger_text}")
            return f"回复:{ctx.trigger_text}"

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=slow_reply, sent_records=sent)
        scheduler.debounce.configure(base_cooldown=0.06, extended_cooldown=0.12, direct_tail_seconds=0.04)
        try:
            task1 = asyncio.create_task(
                scheduler.ingest_message(
                    umo="qq:g_ser", group_id="g_ser", user_id="u1", sender_name="Alice",
                    text="第一轮问题", mentioned_users=["bot"], bot_id="bot", immediate=True,
                )
            )
            await asyncio.sleep(0.03)
            assert trace == ["start:第一轮问题"]

            # While Turn 1 is actively generating, Turn 2 arrives and MUST buffer until Turn 1 finishes!
            await scheduler.ingest_message(
                umo="qq:g_ser", group_id="g_ser", user_id="u2", sender_name="Bob",
                text="第二轮问题", mentioned_users=["bot"], bot_id="bot",
            )
            await asyncio.sleep(0.08)
            assert trace == ["start:第一轮问题"]  # No interleaving!

            gate.set()
            await task1
            await asyncio.sleep(0.12)
            assert trace == ["start:第一轮问题", "end:第一轮问题", "start:第二轮问题", "end:第二轮问题"]
            assert len(sent) == 2
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Batch planner (direct anchor vs background; multi-speaker ambient prompt)
# ---------------------------------------------------------------------------


def test_batch_planner_direct_anchor_and_multi_speaker_ambient_prompt(tmp_path: Path) -> None:
    dag = ConversationDAG("qq:g_plan")
    dag.add_message(msg_id="bot_0", user_id="bot", sender_name="安安", text="我刚泡了杯茶", timestamp=90.0, is_bot=True)
    dag.add_message(msg_id="m1", user_id="u_a", sender_name="Alice", text="明天要不要去爬山", timestamp=100.0)
    dag.add_message(
        msg_id="m2", user_id="u_b", sender_name="Bob", text="看看这张照片",
        timestamp=101.0, reply_to_id="bot_0",
    )
    dag.add_message(msg_id="m3", user_id="u_b", sender_name="Bob", text="[图片]", timestamp=101.5)
    dag.add_message(msg_id="m4", user_id="u_c", sender_name="Carol", text="周末天气好像不错", timestamp=102.0)

    # Case 1: Quote-bot anchors Bob (+ Bob's follow-up image); Alice & Carol stay background.
    turn_quote = DebounceResult(
        umo="qq:g_plan",
        user_id="__room__",
        consolidated_text="",
        items=[
            DebounceItem(text="明天要不要去爬山", event=None, timestamp=100.0, msg_id="m1", user_id="u_a", sender_name="Alice"),
            DebounceItem(
                text="看看这张照片", event=None, timestamp=101.0, msg_id="m2",
                reply_to_id="bot_0", user_id="u_b", sender_name="Bob",
            ),
            DebounceItem(
                text="[图片]", event=None, timestamp=101.5, msg_id="m3",
                image_attachments=[{"url": "https://img.example/tea.png"}], user_id="u_b", sender_name="Bob",
            ),
            DebounceItem(text="周末天气好像不错", event=None, timestamp=102.0, msg_id="m4", user_id="u_c", sender_name="Carol"),
        ],
    )
    plan_q = plan_batch_turn(turn_quote, bot_id="bot", bot_names=("安安",), dag=dag)
    assert plan_q.has_direct_anchor is True
    assert plan_q.multi_speaker_ambient is False
    assert plan_q.primary_item.msg_id == "m2"
    assert [it.msg_id for it in plan_q.target_items] == ["m2", "m3"]
    assert [it.msg_id for it in plan_q.background_items] == ["m1", "m4"]
    assert plan_q.image_attachments == [{"url": "https://img.example/tea.png"}]
    assert "Alice" not in plan_q.consolidated_text and "Carol" not in plan_q.consolidated_text

    # Case 2: Multi-speaker ambient batch keeps speaker labels & triggers single-point prompt in scheduler.
    async def run_e2e() -> None:
        seen_ctx: list[ReplyContext] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        _hub, scheduler, store = _make_scheduler(tmp_path, sent_records=sent, seen_contexts=seen_ctx)
        scheduler.debounce.configure(base_cooldown=0.06, extended_cooldown=0.12)

        async def approve_brief(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.88, action="reply", confidence=0.88, length="brief")

        scheduler.decider.bind_jev_evaluator(approve_brief)
        try:
            await scheduler.ingest_message(
                umo="qq:g_amb", group_id="g_amb", user_id="u_a", sender_name="Alice",
                text="今晚吃火锅还是烤肉好呀", msg_id="a1", bot_id="bot",
            )
            await scheduler.ingest_message(
                umo="qq:g_amb", group_id="g_amb", user_id="u_b", sender_name="Bob",
                text="顺便问下新款显卡发布了吗", msg_id="a2", bot_id="bot",
            )
            await asyncio.sleep(0.14)
            assert len(seen_ctx) == 1
            assert "[Alice]: 今晚吃火锅还是烤肉好呀" in seen_ctx[0].trigger_text
            assert "[Bob]: 顺便问下新款显卡发布了吗" in seen_ctx[0].trigger_text
            goal_blocks = [b for b in seen_ctx[0].system_blocks if b.startswith("[dynamics_goal]")]
            assert len(goal_blocks) == 1
            assert SINGLE_POINT_BATCH_PROMPT_ZH in goal_blocks[0]
            assert LENGTH_GOALS_ZH["brief"] in goal_blocks[0]
            assert len(sent) == 1  # brief enforces 1 fragment!
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run_e2e())


# ---------------------------------------------------------------------------
# 4. Ambient cooldown (18s) & per-minute ambient budget (sensible=2, lively=4)
# ---------------------------------------------------------------------------


def test_ambient_cooldown_and_per_minute_budget_exempt_direct_and_ongoing(tmp_path: Path) -> None:
    assert DEFAULT_AMBIENT_COOLDOWN_SECONDS == 45.0
    assert AMBIENT_BUDGET_PER_MINUTE == {"ghost": 0, "sensible": 2, "lively": 4}

    t0 = 1000.0
    # Default 45s cooldown blocks at +30s and allows at +46s.
    default_tracker = RoomBudgetTracker()
    default_tracker.record_bot_reply("qq:g0", now=t0, is_ambient=True)
    assert default_tracker.check_ambient_allowed("qq:g0", presence_knob="sensible", now=t0 + 30.0) == (False, "ambient_cooldown")
    assert default_tracker.check_ambient_allowed("qq:g0", presence_knob="sensible", now=t0 + 46.0) == (True, "")

    tracker = RoomBudgetTracker(ambient_cooldown_seconds=18.0)
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", now=t0) == (True, "")

    # 1st ambient reply recorded -> within 18s blocked by ambient_cooldown.
    tracker.record_bot_reply("qq:g1", now=t0, is_ambient=True)
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", now=t0 + 10.0) == (False, "ambient_cooldown")
    # Direct & ongoing threads are completely exempt from cooldown!
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", is_direct=True, now=t0 + 2.0) == (True, "")
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", is_ongoing=True, now=t0 + 2.0) == (True, "")

    # After 18s -> 2nd ambient reply allowed; 3rd within 60s blocked by sensible budget (2/min).
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", now=t0 + 19.0) == (True, "")
    tracker.record_bot_reply("qq:g1", now=t0 + 19.0, is_ambient=True)
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", now=t0 + 40.0) == (False, "ambient_rate_limit")
    # Direct & ongoing still exempt even when ambient budget is exhausted!
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", is_direct=True, now=t0 + 40.0) == (True, "")
    assert tracker.check_ambient_allowed("qq:g1", presence_knob="sensible", is_ongoing=True, now=t0 + 40.0) == (True, "")

    # Lively allows up to 4 ambient replies per minute (with cooldown disabled or spaced >=18s -> test budget=4).
    tracker_lively = RoomBudgetTracker(ambient_cooldown_seconds=5.0, budget_lively=4)
    for idx in range(4):
        ts = t0 + idx * 10.0
        assert tracker_lively.check_ambient_allowed("qq:g2", presence_knob="lively", now=ts) == (True, "")
        tracker_lively.record_bot_reply("qq:g2", now=ts, is_ambient=True)
    assert tracker_lively.check_ambient_allowed("qq:g2", presence_knob="lively", now=t0 + 45.0) == (False, "ambient_rate_limit")
    # Once oldest reply ages out (>60s), budget opens up again.
    assert tracker_lively.check_ambient_allowed("qq:g2", presence_knob="lively", now=t0 + 61.0) == (True, "")

    # Direct replies do NOT consume ambient budget.
    tracker_dir = RoomBudgetTracker(ambient_cooldown_seconds=18.0, budget_sensible=2)
    tracker_dir.record_bot_reply("qq:g3", now=t0, is_ambient=False)
    tracker_dir.record_bot_reply("qq:g3", now=t0 + 1.0, is_ambient=False)
    assert tracker_dir.check_ambient_allowed("qq:g3", presence_knob="sensible", now=t0 + 2.0) == (True, "")

    # End-to-end scheduler logs ambient_cooldown while still letting @bot, quote-bot, private & ongoing thread reply.
    async def run_e2e() -> None:
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        _hub, scheduler, store = _make_scheduler(tmp_path, sent_records=sent)

        async def always_reply(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.92, action="reply", confidence=0.90)

        scheduler.decider.bind_jev_evaluator(always_reply)
        try:
            # 1st ambient reply succeeds.
            await scheduler.ingest_message(
                umo="qq:g_bud", group_id="g_bud", user_id="u1", sender_name="Alice",
                text="今天午饭大家吃什么呀？", msg_id="b1", bot_id="bot", immediate=True,
            )
            assert len(sent) == 1

            # 2nd rapid ambient reply from another user -> blocked by ambient_cooldown & logged!
            await scheduler.ingest_message(
                umo="qq:g_bud", group_id="g_bud", user_id="u2", sender_name="Bob",
                text="听说楼下新开了家拉面馆。", msg_id="b2", bot_id="bot", immediate=True,
            )
            assert len(sent) == 1
            decs = store.recent_decisions(umo="qq:g_bud", limit=1)
            assert decs[0]["should_reply"] is False and decs[0]["reason"] == "ambient_cooldown"

            # Ongoing bot thread from Alice (even after Bob intervened!) bypasses ambient_cooldown!
            await scheduler.ingest_message(
                umo="qq:g_bud", group_id="g_bud", user_id="u1", sender_name="Alice",
                text="那我也去试试看吧", msg_id="b3", bot_id="bot", immediate=True,
            )
            assert len(sent) == 2

            # @bot & quote-bot & private all bypass ambient_cooldown!
            await scheduler.ingest_message(
                umo="qq:g_bud", group_id="g_bud", user_id="u3", sender_name="Carol",
                text="帮我选个口味", msg_id="b4", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 3

            last_bot = scheduler._sessions["qq:g_bud"].dag.last_bot_node()
            assert last_bot is not None
            await scheduler.ingest_message(
                umo="qq:g_bud", group_id="g_bud", user_id="u4", sender_name="Dave",
                text="我也想吃这个", msg_id="b5", reply_to_id=last_bot.msg_id, bot_id="bot", immediate=True,
            )
            assert len(sent) == 4

            await scheduler.ingest_message(
                umo="qq:FriendMessage:u5", group_id="", user_id="u5", sender_name="Eve",
                text="私聊问个事", msg_id="b6", bot_id="bot", is_private=True, immediate=True,
            )
            assert len(sent) == 5
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run_e2e())


# ---------------------------------------------------------------------------
# 5. Graph cross-interruption ongoing thread tracking
# ---------------------------------------------------------------------------


def test_graph_cross_interruption_ongoing_thread_and_explicit_other_cancellation() -> None:
    assert DEFAULT_ONGOING_THREAD_WINDOW_SECONDS == 120.0
    router = ConversationRouter(ongoing_thread_window=120.0)

    # Scenario A: Bot replies to A -> bystander B speaks -> A replies without quoting within 120s -> ongoing_bot_thread!
    dag = ConversationDAG("qq:g_thread")
    dag.add_message(msg_id="m1", user_id="u_a", sender_name="Alice", text="安安帮我推荐本书", timestamp=100.0)
    dag.add_message(
        msg_id="b1", user_id="bot", sender_name="安安", text="可以看看《三体》或《银河帝国》",
        timestamp=105.0, reply_to_id="m1", is_bot=True,
    )
    m2 = dag.add_message(msg_id="m2", user_id="u_b", sender_name="Bob", text="哈哈哈今天真热", timestamp=115.0)
    # Bystander B speaking immediately after bot replied to A MUST NOT be treated as ongoing_bot_thread!
    r2, _, _ = router.route_deterministic(dag, m2, bot_id="bot")
    assert r2.ongoing_bot_thread is False
    assert r2.bot_is_addressee is False

    m3 = dag.add_message(msg_id="m3", user_id="u_a", sender_name="Alice", text="有轻松一点的日常向吗？", timestamp=160.0)

    r3, _, _ = router.route_deterministic(dag, m3, bot_id="bot")
    assert r3.ongoing_bot_thread is True
    assert r3.bot_is_addressee is True
    assert r3.reason == "rule_recent_bot_exchange"
    assert r3.to_dict()["ongoing_bot_thread"] is True

    # Scenario B: Explicit @other on current message cancels ongoing_bot_thread.
    m4 = dag.add_message(
        msg_id="m4", user_id="u_a", sender_name="Alice", text="Bob 你晚上上线吗",
        timestamp=170.0, mentioned_users=["u_b"],
    )
    r4, _, _ = router.route_deterministic(dag, m4, bot_id="bot")
    assert r4.ongoing_bot_thread is False
    assert r4.bot_is_addressee is False
    assert r4.addressee_ids == ("u_b",)

    forwarded = dag.add_message(
        msg_id="m4_forwarded", user_id="u_a", sender_name="Alice", text="@Bob 安安这条你看下",
        timestamp=171.0, reply_to_id="b1", mentioned_users=["u_b"],
    )
    forwarded_route, _, _ = router.route_deterministic(dag, forwarded, bot_id="bot", bot_names=("安安",))
    assert forwarded_route.bot_is_addressee is False
    assert forwarded_route.explicit_reply_to_bot is False
    assert forwarded_route.addressee_ids == ("u_b",)

    # Scenario C: After A explicitly @-mentioned Bob in between (m4), a subsequent plain message by A does NOT revive bot thread!
    m5 = dag.add_message(msg_id="m5", user_id="u_a", sender_name="Alice", text="我大概八点到", timestamp=175.0)
    r5, _, _ = router.route_deterministic(dag, m5, bot_id="bot")
    assert r5.ongoing_bot_thread is False

    # Scenario D: Exceeding ongoing_thread_window (120s) expires ongoing_bot_thread.
    dag_old = ConversationDAG("qq:g_old")
    dag_old.add_message(msg_id="o1", user_id="u_a", sender_name="Alice", text="你好", timestamp=100.0)
    dag_old.add_message(
        msg_id="ob1", user_id="bot", sender_name="安安", text="你好呀", timestamp=102.0, reply_to_id="o1", is_bot=True
    )
    dag_old.add_message(msg_id="o2", user_id="u_b", sender_name="Bob", text="路过一下", timestamp=150.0)
    o3 = dag_old.add_message(msg_id="o3", user_id="u_a", sender_name="Alice", text="对了刚才说到哪了", timestamp=250.0)
    r_old, _, _ = router.route_deterministic(dag_old, o3, bot_id="bot")
    assert r_old.ongoing_bot_thread is False


# ---------------------------------------------------------------------------
# 6. Decider thresholds (quote_reply_threshold & name_reply_threshold)
# ---------------------------------------------------------------------------


def test_decider_quote_and_name_thresholds_with_relaxed_confidence_floors() -> None:
    assert DEFAULT_QUOTE_REPLY_THRESHOLD == 40.0
    assert DEFAULT_NAME_REPLY_THRESHOLD == 45.0

    async def run() -> None:
        gw = LLMGateway()
        decider = BuiltinParticipationDecider(
            gw,
            backend="jev",
            reply_probability_threshold=70.0,
            min_confidence=0.60,
            quote_reply_threshold=40.0,
            name_reply_threshold=45.0,
        )

        # 1. Vocative call with join=0.50 & conf=0.39 PASSES (previously killed by below_threshold!).
        async def jev_voc_pass(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.50, action="reply", confidence=0.39, reason="addressed_request")

        decider.bind_jev_evaluator(jev_voc_pass)
        inp_voc = DecisionInput(
            umo="qq:g1", group_id="g1", user_id="u1", sender_name="Alice",
            text="安安语速还是太快了", msg_id="v1", persona_id="p1",
            vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(),
            routing=RoutingResult(vocative_mention=True, bot_is_addressee=True, addressee_confidence=0.72),
            vocative_mention=True, presence_knob="sensible",
        )
        res_voc = await decider.decide(inp_voc)
        assert res_voc.should_reply is True
        assert res_voc.action == "reply"

        # Third-person mention where Jev chooses "ignore" stays silent (not forced to reply).
        async def jev_ignore(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.25, action="ignore", confidence=0.80, reason="other_recipient")

        decider.bind_jev_evaluator(jev_ignore)
        res_third = await decider.decide(inp_voc)
        assert res_third.should_reply is False

        # 2. Quote-bot uses quote_reply_threshold=40% and relaxed confidence floor (>=0.34).
        async def jev_quote(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.43, action="reply", confidence=0.35, reason="ongoing_thread")

        decider.bind_jev_evaluator(jev_quote)
        inp_quote = DecisionInput(
            umo="qq:g1", group_id="g1", user_id="u1", sender_name="Alice",
            text="真的假的", msg_id="q1", persona_id="p1",
            vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(),
            routing=RoutingResult(explicit_reply_to_bot=True, bot_is_addressee=True, addressee_confidence=0.95),
            explicit_reply_to_bot=True, presence_knob="sensible",
        )
        res_q_pass = await decider.decide(inp_quote)
        assert res_q_pass.should_reply is True

        # Raising quote_reply_threshold above 43% rejects cleanly with below_threshold.
        decider.configure(quote_reply_threshold=65.0)
        res_q_block = await decider.decide(inp_quote)
        assert res_q_block.should_reply is False
        assert res_q_block.reason == "below_threshold"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Homeostatic smoothing (recent tighten, silence relax, sleep/busy guard)
# ---------------------------------------------------------------------------


def test_homeostatic_smoothing_tightens_recent_relaxes_silence_and_guards_sleep_busy() -> None:
    tracker = RoomBudgetTracker()
    t0 = 2000.0
    tracker.record_bot_reply("qq:g_homeo", now=t0, is_ambient=True)

    # 1. Right after bot reply (<45s): tightens (+0.08 join, +0.04 conf).
    j_tight, c_tight, ctx_tight = tracker.compute_homeostatic_adjustment(
        "qq:g_homeo", presence_knob="sensible", world_state={"state": "awake"}, now=t0 + 20.0
    )
    assert j_tight == 0.08 and c_tight == 0.04
    assert ctx_tight["seconds_since_bot_reply"] == 20.0

    # 2. Long silence (>=360s & >=12 turns) in active awake group: relaxes up to (-0.12, -0.08).
    tracker.record_human_turn("qq:g_homeo", now=t0 + 400.0, count=15)
    j_relax, c_relax, ctx_relax = tracker.compute_homeostatic_adjustment(
        "qq:g_homeo", presence_knob="sensible", world_state={"state": "awake", "sleeping": False, "busy": False}, now=t0 + 500.0
    )
    assert -0.12 <= j_relax < 0.0
    assert -0.08 <= c_relax < 0.0
    assert ctx_relax["turns_since_bot_reply"] == 15

    # 3. NEVER relaxes when world_state indicates sleeping or do-not-disturb, while walking/busy no longer deadlocks relax!
    for ws in (
        {"state": "sleep", "busy_hint": "深夜熟睡中"},
        {"is_sleeping": True},
        {"dnd": True},
        {"activity": "勿扰模式"},
        "sleeping",
    ):
        j_ws, c_ws, _ = tracker.compute_homeostatic_adjustment(
            "qq:g_homeo", presence_knob="sensible", world_state=ws, now=t0 + 900.0
        )
        assert (j_ws, c_ws) == (0.0, 0.0), f"world_state={ws!r} must suppress silence relaxation"
    for ws_ok in ({"activity": "正在忙碌赶路"}, {"busy": True}):
        j_ok, c_ok, _ = tracker.compute_homeostatic_adjustment(
            "qq:g_homeo", presence_knob="sensible", world_state=ws_ok, now=t0 + 900.0
        )
        assert j_ok < 0.0 and c_ok < 0.0, f"world_state={ws_ok!r} should allow silence relaxation"

    # 4. Verify homeostatic deltas actually move BuiltinParticipationDecider floors (both strict & calibrated)!
    async def run_decider() -> None:
        gw = LLMGateway()

        async def borderline_jev(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.63, action="reply", confidence=0.56, reason="open_group_topic")

        decider = BuiltinParticipationDecider(
            gw, backend="jev", jev_evaluator=borderline_jev, calibrated_ambient_enabled=False
        )
        base_inp = DecisionInput(
            umo="qq:g_homeo", group_id="g_homeo", user_id="u1", sender_name="Alice",
            text="大家周末打算去看电影吗？", msg_id="h1", persona_id="p1",
            vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(mpm=5.0),
            routing=RoutingResult(), presence_knob="sensible",
        )
        # Without relaxation: 0.63 < 0.70 -> blocked.
        assert (await decider.decide(base_inp)).should_reply is False
        # With long-silence relaxation (-0.10, -0.06): 0.63 >= 0.60 & 0.56 >= 0.54 -> replies!
        base_inp.homeostatic_join_delta = -0.10
        base_inp.homeostatic_conf_delta = -0.06
        assert (await decider.decide(base_inp)).should_reply is True

        # With calibrated ambient enabled (default): 0.33 < 0.36 blocked without relaxation, passes with -0.10!
        async def cal_jev(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.33, action="ignore", confidence=0.80, reason="open_group_topic")

        cal_decider = BuiltinParticipationDecider(gw, backend="jev", jev_evaluator=cal_jev)
        cal_inp = DecisionInput(
            umo="qq:g_homeo", group_id="g_homeo", user_id="u1", sender_name="Alice",
            text="大家周末打算去看电影吗？", msg_id="h2", persona_id="p1",
            vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(mpm=5.0),
            routing=RoutingResult(), presence_knob="sensible",
        )
        assert (await cal_decider.decide(cal_inp)).should_reply is False
        cal_inp.homeostatic_join_delta = -0.10
        assert (await cal_decider.decide(cal_inp)).should_reply is True

    asyncio.run(run_decider())


# ---------------------------------------------------------------------------
# 8. Error fallback notice: direct / private / quote-bot vs silent ambient
# ---------------------------------------------------------------------------


def test_error_fallback_notice_direct_private_quote_vs_silent_ambient(tmp_path: Path) -> None:
    async def run() -> None:
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def failing_reply(_ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            raise TimeoutError("upstream provider timed out")

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=failing_reply, sent_records=sent)

        async def approve_all(_s: dict[str, Any], _q: dict[str, Any]) -> dict[str, Any]:
            return _jev_answers(join=0.92, action="reply", confidence=0.90)

        scheduler.decider.bind_jev_evaluator(approve_all)
        try:
            # 1. @bot failure -> sends friendly fallback notice.
            await scheduler.ingest_message(
                umo="qq:g_err", group_id="g_err", user_id="u1", sender_name="Alice",
                text="帮我查一下", msg_id="e1", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 1
            assert "走神" in sent[-1][2] and sent[-1][3].get("fallback_notice") is True

            # 2. Private chat failure -> sends friendly fallback notice.
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u2", group_id="", user_id="u2", sender_name="Bob",
                text="在吗", msg_id="e2", bot_id="bot", is_private=True, immediate=True,
            )
            assert len(sent) == 2
            assert "走神" in sent[-1][2] and sent[-1][3].get("fallback_notice") is True

            # 3. Quote-bot failure -> sends friendly fallback notice.
            sess = scheduler._sessions["qq:g_err"]
            sess.dag.add_message(
                msg_id="bot_prev", user_id="bot", sender_name="安安", text="上一句回复", timestamp=100.0, is_bot=True
            )
            await scheduler.ingest_message(
                umo="qq:g_err", group_id="g_err", user_id="u3", sender_name="Carol",
                text="展开说说", msg_id="e3", reply_to_id="bot_prev", bot_id="bot", immediate=True,
            )
            assert len(sent) == 3
            assert "走神" in sent[-1][2] and sent[-1][3].get("fallback_notice") is True

            # 4. Pure ambient failure -> stays SILENT (no fallback notice!).
            await scheduler.ingest_message(
                umo="qq:g_err", group_id="g_err", user_id="u4", sender_name="Dave",
                text="今天晚霞超级好看呀，大家快看窗外！", msg_id="e4", bot_id="bot", immediate=True,
            )
            assert len(sent) == 3  # Unchanged!
            decs = store.recent_decisions(umo="qq:g_err", limit=1)
            assert decs[0]["reason"] == "reply_error:TimeoutError"
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 9. Schema & runtime tuning sync + turn replay wiring
# ---------------------------------------------------------------------------


def test_runtime_tuning_sync_and_replay_wire_all_new_knobs(tmp_path: Path) -> None:
    async def run() -> None:
        _hub, scheduler, store = _make_scheduler(tmp_path)
        try:
            save_full_core_config(
                scheduler,
                {
                    "room_batch_debounce_enabled": False,
                    "debounce_seconds": 2.0,  # Allow both tail windows instead of capping them at the fixture's 60 ms.
                    "direct_tail_seconds": 0.9,
                    "ambient_cooldown_seconds": 25.0,
                    "ambient_budget_per_minute_sensible": 1,
                    "ambient_budget_per_minute_lively": 5,
                    "homeostatic_pacing_enabled": False,
                    "ongoing_thread_window_seconds": 90.0,
                    "private_delay_scale": 0.55,
                    "quote_reply_threshold": 35.0,
                    "name_reply_threshold": 42.0,
                },
            )
            assert scheduler.debounce.room_batch_enabled is False
            assert scheduler.debounce.direct_tail_seconds == 0.9
            assert scheduler.room_budget.ambient_cooldown_seconds == 25.0
            assert scheduler.room_budget.budget_sensible == 1
            assert scheduler.room_budget.budget_lively == 5
            assert scheduler.room_budget.homeostatic_enabled is False
            assert scheduler.router.ongoing_thread_window == 90.0
            assert scheduler.pacer.private_delay_scale == 0.55
            assert scheduler.decider.quote_reply_threshold == 35.0
            assert scheduler.decider.name_reply_threshold == 42.0

            rep = await run_turn_replay(
                scheduler,
                {
                    "text": "帮我看下这个问题",
                    "explicit_mention": True,
                    "draft_config": {"direct_tail_seconds": 2.0},
                },
            )
            assert rep["current"]["debounce_ms"] == 900
            assert rep["draft"]["debounce_ms"] == 2000
            assert rep["changed"] is True
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 10. Separate text & sticker/image bubble delivery
# ---------------------------------------------------------------------------


def test_text_and_sticker_attachments_are_delivered_as_separate_bubbles(tmp_path: Path, monkeypatch) -> None:
    from chat_dynamics.services.host_adapter import send_segment_with_attachments

    async def run() -> None:
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        sleeps: list[float] = []

        async def record_sleep(sec: float) -> None:
            sleeps.append(sec)

        async def reply_gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            if ctx.trigger_text == "只发表情":
                return "[MEME_ONLY]"
            if ctx.trigger_text == "多段加表情":
                return "第一句先吐槽一下。\n\n第二句补个刀。"
            return "咬了"

        hub, scheduler, store = _make_scheduler(
            tmp_path, reply_generator=reply_gen, sent_records=sent
        )
        scheduler._sleep = record_sleep  # type: ignore[assignment]
        sticker = {"type": "sticker", "sticker_id": "stk_bite", "file_path": "/tmp/bite.png"}
        ext = hub.register_extension("vis_test", "1.0.0")

        def attach_sticker(draft: ReplyDraft) -> ReplyDraft:
            draft.attachments.append(dict(sticker))
            if draft.text == "[MEME_ONLY]":
                draft.text = ""
            return draft

        ext.use("after_reply_draft", attach_sticker, priority=20)
        try:
            # 1. Group chat: single text bubble + separate standalone sticker bubble after a short pause.
            await scheduler.ingest_message(
                umo="qq:g_stk", group_id="g_stk", user_id="u1", sender_name="Alice",
                text="来一口", msg_id="s1", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 2
            assert sent[0][2] == "咬了" and sent[0][3]["attachments"] == []
            assert sent[0][3]["segment_index"] == 0 and sent[0][3]["segment_total"] == 2
            assert sent[1][2] == "" and sent[1][3]["attachments"] == [sticker]
            assert sent[1][3]["attachment_only"] is True
            assert sent[1][3]["segment_index"] == 1 and sent[1][3]["segment_total"] == 2
            assert 0.4 <= sleeps[-1] <= 1.5
            # Bot DAG node records clean text without blank attachment line.
            bot_node = scheduler._sessions["qq:g_stk"].dag.last_bot_node()
            assert bot_node is not None and bot_node.text == "咬了"

            # 2. Private chat uses lighter attachment pause.
            group_att_pause = sleeps[-1]
            sent.clear()
            sleeps.clear()
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u2", group_id="", user_id="u2", sender_name="Bob",
                text="来一口", msg_id="s2", bot_id="bot", is_private=True, immediate=True,
            )
            assert len(sent) == 2
            assert sent[0][2] == "咬了" and sent[0][3]["attachments"] == []
            assert sent[1][2] == "" and sent[1][3]["attachments"] == [sticker]
            assert 0.2 <= sleeps[-1] < group_att_pause

            # 3. Multi-segment text + sticker -> text bubbles first, sticker last as its own bubble.
            sent.clear()
            await scheduler.ingest_message(
                umo="qq:g_stk", group_id="g_stk", user_id="u1", sender_name="Alice",
                text="多段加表情", msg_id="s3", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 3
            assert sent[0][2] == "第一句先吐槽一下。" and sent[0][3]["attachments"] == []
            assert sent[1][2] == "第二句补个刀。" and sent[1][3]["attachments"] == []
            assert sent[2][2] == "" and sent[2][3]["attachments"] == [sticker]

            # 4. Attachment-only reply -> sends only the sticker bubble (no empty text bubble).
            sent.clear()
            await scheduler.ingest_message(
                umo="qq:g_stk", group_id="g_stk", user_id="u1", sender_name="Alice",
                text="只发表情", msg_id="s4", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 1
            assert sent[0][2] == "" and sent[0][3]["attachments"] == [sticker]
            assert sent[0][3]["attachment_only"] is True

            # 5. Defensive split inside send_segment_with_attachments (even if caller passes text + attachments together).
            host_sent: list[tuple[str, Any]] = []

            class FakeHostCtx:
                async def send_message(self, umo: str, payload: Any) -> None:
                    host_sent.append((umo, payload))

            # The bare sender accepts str/dict payloads, without AstrBot MessageChain.
            with monkeypatch.context() as bare:
                bare.setitem(sys.modules, "astrbot.api.event", None)
                await send_segment_with_attachments(FakeHostCtx(), "qq:g_stk", "咬了", [sticker])
            assert host_sent == [
                ("qq:g_stk", "咬了"),
                ("qq:g_stk", {"text": "", "attachments": [sticker]}),
            ]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 11. Semantic completion (Jev judges complete vs wait -> extend & merge)
# ---------------------------------------------------------------------------


def test_semantic_completion_wait_merges_private_image_plus_followup_and_soft_timeout(tmp_path: Path) -> None:
    async def run() -> None:
        llm_inputs: list[tuple[str, list[dict[str, Any]]]] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        jev_calls: list[tuple[str, list[str]]] = []

        async def reply_gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            llm_inputs.append((ctx.trigger_text, list(ctx.extra.get("image_attachments") or ())))
            return f"收到:{ctx.trigger_text}"

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=reply_gen, sent_records=sent)
        scheduler.debounce.configure(
            base_cooldown=0.05,
            extended_cooldown=0.1,
            max_cap=0.5,
            direct_tail_seconds=0.05,
            pending_input_timeout=10.0,
            pending_input_soft_timeout=0.15,
        )

        async def completion_jev(state: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
            txt = str(state.get("conversation", {}).get("text") or "")
            jev_calls.append((txt, sorted(questions)))
            if txt.strip() == "[图片]" or txt.strip() == "等一下":
                return {
                    "completion": {
                        "type": "choice",
                        "choice": "wait",
                        "confidence": 0.88,
                        "probabilities": {"complete": 0.12, "wait": 0.88},
                    }
                }
            return {
                "completion": {
                    "type": "choice",
                    "choice": "complete",
                    "confidence": 0.92,
                    "probabilities": {"complete": 0.92, "wait": 0.08},
                }
            }

        scheduler.decider.bind_jev_evaluator(completion_jev)
        try:
            # 1. Bare [图片] in private chat -> Jev says wait (no LLM call yet!).
            img_att = [{"file_path": "/tmp/cat.png"}]
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u1", group_id="", user_id="u1", sender_name="Alice",
                text="", msg_id="p1", bot_id="bot", is_private=True,
                metadata={"image_attachments": img_att}, immediate=True,
            )
            assert len(llm_inputs) == 0
            assert scheduler.debounce.pending.active_count("qq:FriendMessage:u1") == 1
            assert store.recent_decisions(umo="qq:FriendMessage:u1", limit=1)[0]["reason"] == "waiting_for_completion"

            # 2. Follow-up "抱抱我吧" arrives -> merges [图片] + image_attachments + 抱抱我吧 -> Jev says complete -> ONE LLM reply!
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u1", group_id="", user_id="u1", sender_name="Alice",
                text="抱抱我吧", msg_id="p2", bot_id="bot", is_private=True, immediate=True,
            )
            assert len(llm_inputs) == 1
            assert "[图片]" in llm_inputs[0][0] and "抱抱我吧" in llm_inputs[0][0]
            assert llm_inputs[0][1] == img_att
            assert scheduler.debounce.pending.active_count("qq:FriendMessage:u1") == 0

            # 3. Complete sentence goes directly to LLM without extra waiting.
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u1", group_id="", user_id="u1", sender_name="Alice",
                text="今天吃啥", msg_id="p3", bot_id="bot", is_private=True, immediate=True,
            )
            assert len(llm_inputs) == 2 and llm_inputs[1][0] == "今天吃啥"

            # 4. Soft-timeout auto-completes when user sends "等一下" and stops typing (never silently dropped!).
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u1", group_id="", user_id="u1", sender_name="Alice",
                text="等一下", msg_id="p4", bot_id="bot", is_private=True, immediate=True,
            )
            assert len(llm_inputs) == 2  # Waiting...
            await asyncio.sleep(0.25)
            while scheduler.debounce._background_tasks:
                await asyncio.gather(*list(scheduler.debounce._background_tasks), return_exceptions=True)
            assert len(llm_inputs) == 3 and llm_inputs[2][0] == "等一下"
            # Direct completion check asks ONLY the single "completion" question for low latency.
            assert jev_calls[0][1] == ["completion"]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_group_semantic_wait_isolates_speakers_and_syncs_pending_timeouts(tmp_path: Path) -> None:
    async def run() -> None:
        llm_texts: list[str] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def reply_gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            llm_texts.append(ctx.trigger_text)
            return "明白啦"

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=reply_gen, sent_records=sent)
        save_full_core_config(scheduler, {"pending_input_timeout": 45.0, "pending_input_soft_timeout": 9.0})
        assert scheduler.debounce.pending.pending_input_timeout == 45.0
        assert scheduler.debounce.pending.pending_input_soft_timeout == 9.0

        async def group_jev(state: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
            assert "completion" in questions
            txt = str(state.get("conversation", {}).get("text") or "")
            if txt.strip() == "我刚才想说":
                return {
                    **_jev_answers(join=0.80, action="reply", confidence=0.80, reason="open_group_topic"),
                    "completion": {
                        "type": "choice", "choice": "wait", "confidence": 0.90,
                        "probabilities": {"complete": 0.10, "wait": 0.90},
                    },
                }
            if "路人飘过" in txt:
                return {
                    **_jev_answers(join=0.10, action="ignore", confidence=0.90, reason="low_value_chatter"),
                    "completion": {
                        "type": "choice", "choice": "complete", "confidence": 0.95,
                        "probabilities": {"complete": 0.95, "wait": 0.05},
                    },
                }
            return {
                **_jev_answers(join=0.90, action="reply", confidence=0.88, reason="open_group_topic"),
                "completion": {
                    "type": "choice", "choice": "complete", "confidence": 0.95,
                    "probabilities": {"complete": 0.95, "wait": 0.05},
                },
            }

        scheduler.decider.bind_jev_evaluator(group_jev)
        try:
            # 1. User A sends unfinished lead-in -> Jev returns wait -> parked for User A only.
            await scheduler.ingest_message(
                umo="qq:g_sem", group_id="g_sem", user_id="u_a", sender_name="Alice",
                text="我刚才想说", msg_id="gm1", bot_id="bot", immediate=True,
            )
            assert llm_texts == []
            assert scheduler.debounce.pending.active_count("qq:g_sem") == 1

            # 2. Bystander B speaks -> does NOT steal User A's pending fragments!
            await scheduler.ingest_message(
                umo="qq:g_sem", group_id="g_sem", user_id="u_b", sender_name="Bob",
                text="路人飘过顺便吃瓜", msg_id="gm2", bot_id="bot", immediate=True,
            )
            assert llm_texts == []
            assert scheduler.debounce.pending.active_count("qq:g_sem") == 1

            # 3. User A finishes the thought -> merges User A's parked fragment + continuation -> complete -> LLM replies!
            await scheduler.ingest_message(
                umo="qq:g_sem", group_id="g_sem", user_id="u_a", sender_name="Alice",
                text="明天聚餐改到七点了", msg_id="gm3", bot_id="bot", immediate=True,
            )
            assert len(llm_texts) == 1
            assert "我刚才想说" in llm_texts[0] and "明天聚餐改到七点了" in llm_texts[0]
            assert "路人飘过" not in llm_texts[0]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 12. QQ OneBot v11 sticker delivery (sub_type=1, base64://, fallback & E2E)
# ---------------------------------------------------------------------------


def _make_fake_astrbot_modules(monkeypatch: Any) -> dict[str, Any]:
    import sys
    import types

    class FakeReply:
        def __init__(self, id: str) -> None:
            self.id = id

    class FakeImage:
        def __init__(self, kind: str, value: str) -> None:
            self.kind = kind
            self.value = value

        @classmethod
        def fromFileSystem(cls, path: str) -> FakeImage:
            return cls("fs", path)

        @classmethod
        def fromURL(cls, url: str) -> FakeImage:
            return cls("url", url)

    class FakeMessageChain:
        def __init__(self, chain: list[Any] | None = None) -> None:
            self.chain: list[Any] = list(chain or [])

        def message(self, text: str) -> FakeMessageChain:
            self.chain.append(("plain", text))
            return self

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    comp_mod = types.ModuleType("astrbot.api.message_components")
    event_mod.MessageChain = FakeMessageChain  # type: ignore[attr-defined]
    comp_mod.Image = FakeImage  # type: ignore[attr-defined]
    comp_mod.Reply = FakeReply  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "astrbot", astrbot_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api", api_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api.event", event_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api.message_components", comp_mod)
    return {"MessageChain": FakeMessageChain, "Image": FakeImage, "Reply": FakeReply}


def test_qq_sticker_umo_parsing_group_private_base64_and_url(tmp_path: Path, monkeypatch) -> None:
    import base64
    from types import SimpleNamespace

    from chat_dynamics.services.host_adapter import send_segment_with_attachments
    from chat_dynamics.services.qq_sticker import STICKER_SUMMARY, parse_aiocqhttp_umo

    # 1. UMO parsing: standard group, unique_session <uid>_<gid>, private, Unicode platform_id, invalid cases.
    assert parse_aiocqhttp_umo("夏目安安:GroupMessage:123456") == ("夏目安安", True, 123456)
    assert parse_aiocqhttp_umo("夏目安安:GroupMessage:999888_654321") == ("夏目安安", True, 654321)
    assert parse_aiocqhttp_umo("夏目安安:FriendMessage:777888") == ("夏目安安", False, 777888)
    assert parse_aiocqhttp_umo("qq:group:g1") is None
    assert parse_aiocqhttp_umo("夏目安安:GroupMessage:0") is None
    assert parse_aiocqhttp_umo("夏目安安:GroupMessage:abc") is None
    assert parse_aiocqhttp_umo("夏目安安:GroupMessage:١٢٣") is None  # non-ASCII digits rejected
    assert parse_aiocqhttp_umo("夏目安安:OtherMessage:123456") is None
    assert parse_aiocqhttp_umo("malformed") is None

    png_bytes = b"\x89PNG\r\n\x1a\nFAKE_STICKER_PAYLOAD"
    expected_b64 = f"base64://{base64.b64encode(png_bytes).decode('ascii')}"
    sticker_file = tmp_path / "bite.png"
    sticker_file.write_bytes(png_bytes)

    async def run() -> None:
        onebot_calls: list[tuple[str, dict[str, Any]]] = []
        fallback_calls: list[tuple[str, Any]] = []

        class FakeBot:
            async def call_action(self, action: str, **params: Any) -> dict[str, Any]:
                onebot_calls.append((action, params))
                return {"message_id": 1001}

        class FakePlatform:
            def __init__(self, pid: str, name: str, bot: Any) -> None:
                self._meta = SimpleNamespace(id=pid, name=name)
                self._bot = bot

            def meta(self) -> Any:
                return self._meta

            def get_client(self) -> Any:
                return self._bot

        class FakeContext:
            def __init__(self, *, use_manager_fallback: bool = False) -> None:
                self._plat = FakePlatform("夏目安安", "aiocqhttp", FakeBot())
                self._use_manager_fallback = use_manager_fallback
                self.platform_manager = SimpleNamespace(platform_insts=[self._plat])

            def get_platform_inst(self, pid: str) -> Any:
                if self._use_manager_fallback:
                    return None
                return self._plat if pid == "夏目安安" else None

            async def send_message(self, umo: str, payload: Any) -> None:
                fallback_calls.append((umo, payload))

        ctx = FakeContext()

        # 2. GroupMessage (unique_session) with local file -> send_group_msg + base64:// + sub_type=1 + summary.
        await send_segment_with_attachments(
            ctx,
            "夏目安安:GroupMessage:111222_987654",
            "",
            [{"type": "sticker", "file_path": str(sticker_file)}],
        )
        assert len(onebot_calls) == 1
        assert fallback_calls == []
        action, params = onebot_calls[0]
        assert action == "send_group_msg"
        assert params["group_id"] == 987654
        assert len(params["message"]) == 1
        seg = params["message"][0]
        assert seg["type"] == "image"
        assert seg["data"]["file"] == expected_b64
        assert seg["data"]["sub_type"] == 1
        assert "subType" not in seg["data"]
        assert seg["data"]["summary"] == STICKER_SUMMARY

        # 3. FriendMessage with file:// URI + quote reply -> send_private_msg + reply segment + base64://.
        onebot_calls.clear()
        await send_segment_with_attachments(
            ctx,
            "夏目安安:FriendMessage:555666",
            "",
            [{"type": "sticker", "file_path": sticker_file.as_uri()}],
            reply_to_msg_id="424242",
        )
        assert len(onebot_calls) == 1
        action, params = onebot_calls[0]
        assert action == "send_private_msg"
        assert params["user_id"] == 555666
        assert params["message"][0] == {"type": "reply", "data": {"id": "424242"}}
        assert params["message"][1] == {
            "type": "image",
            "data": {"file": expected_b64, "sub_type": 1, "summary": "[动画表情]"},
        }

        # 4. Remote HTTPS URL & platform_manager.platform_insts fallback lookup.
        onebot_calls.clear()
        ctx_pm = FakeContext(use_manager_fallback=True)
        await send_segment_with_attachments(
            ctx_pm,
            "夏目安安:GroupMessage:333444",
            "",
            [{"type": "sticker", "url": "https://cdn.example.test/meme.gif"}],
        )
        assert len(onebot_calls) == 1
        assert onebot_calls[0][0] == "send_group_msg"
        assert onebot_calls[0][1]["group_id"] == 333444
        assert onebot_calls[0][1]["message"][0]["data"]["file"] == "https://cdn.example.test/meme.gif"
        assert onebot_calls[0][1]["message"][0]["data"]["sub_type"] == 1

        # 5. Text + sticker arrives as TWO separate bubbles: text first (with quote), QQ sticker second (no dup quote).
        onebot_calls.clear()
        fallback_calls.clear()
        order: list[str] = []

        class OrderedContext(FakeContext):
            async def send_message(self, umo: str, payload: Any) -> None:
                order.append("text")
                await super().send_message(umo, payload)

        class OrderedBot(FakeBot):
            async def call_action(self, action: str, **params: Any) -> dict[str, Any]:
                order.append("sticker")
                return await super().call_action(action, **params)

        ord_ctx = OrderedContext()
        ord_ctx._plat._bot = OrderedBot()
        # Exercise the text fallback while retaining the real OneBot sticker path.
        monkeypatch.setitem(sys.modules, "astrbot.api.event", None)
        await send_segment_with_attachments(
            ord_ctx,
            "夏目安安:GroupMessage:987654",
            "咬了",
            [{"type": "sticker", "file_path": str(sticker_file)}],
            reply_to_msg_id="777",
        )
        assert order == ["text", "sticker"]
        assert fallback_calls == [("夏目安安:GroupMessage:987654", "咬了")]
        assert len(onebot_calls) == 1
        # Quote was already consumed by text bubble, so sticker segment has NO duplicate reply segment!
        assert len(onebot_calls[0][1]["message"]) == 1
        assert onebot_calls[0][1]["message"][0]["data"]["sub_type"] == 1

    asyncio.run(run())


def test_qq_sticker_e2e_separate_bubbles_regular_image_and_astrbot_fallbacks(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import base64
    from types import SimpleNamespace

    import pytest

    from chat_dynamics.services.host_adapter import send_segment_with_attachments

    fakes = _make_fake_astrbot_modules(monkeypatch)
    FakeMessageChain = fakes["MessageChain"]
    FakeImage = fakes["Image"]
    FakeReply = fakes["Reply"]

    sticker_bytes = b"\x89PNG\r\n\x1a\nE2E_STICKER"
    sticker_file = tmp_path / "meme.png"
    sticker_file.write_bytes(sticker_bytes)
    photo_file = tmp_path / "snapshot.png"
    photo_file.write_bytes(b"\x89PNG\r\n\x1a\nPHOTO_BYTES")

    async def run() -> None:
        events_log: list[tuple[str, Any]] = []

        class FakeBot:
            def __init__(self, *, fail_exc: BaseException | None = None) -> None:
                self.fail_exc = fail_exc

            async def call_action(self, action: str, **params: Any) -> dict[str, Any]:
                if self.fail_exc is not None:
                    raise self.fail_exc
                events_log.append(("onebot", (action, params)))
                return {"message_id": 2002}

        def make_ctx(plat_name: str = "aiocqhttp", bot: Any = None, pid: str = "夏目安安") -> Any:
            plat = SimpleNamespace(meta=lambda: SimpleNamespace(id=pid, name=plat_name), get_client=lambda: bot)

            class _Ctx:
                def get_platform_inst(self, req_pid: str) -> Any:
                    return plat if (bot is not None and req_pid == pid) else None

                async def send_message(self, umo: str, payload: Any) -> None:
                    events_log.append(("chain", (umo, payload)))

            return _Ctx()

        # 1. Full scheduler E2E: text bubble via MessageChain first, QQ sticker via send_group_msg second!
        ctx = make_ctx("aiocqhttp", FakeBot())

        async def _host_sender(umo: str, _gid: str, text: str, meta: dict[str, Any]) -> None:
            await send_segment_with_attachments(
                ctx, umo, text, meta.get("attachments"), reply_to_msg_id=str(meta.get("reply_to_msg_id") or "")
            )

        hub, scheduler, store = _make_scheduler(tmp_path)
        scheduler._segment_sender = _host_sender
        ext = hub.register_extension("vis_qq_e2e", "1.0.0")
        ext.use(
            "after_reply_draft",
            lambda draft: (
                draft.attachments.append({"type": "sticker", "sticker_id": "s1", "file_path": str(sticker_file)})
                or draft
            ),
            priority=20,
        )
        try:
            await scheduler.ingest_message(
                umo="夏目安安:GroupMessage:246810",
                group_id="246810",
                user_id="u1",
                sender_name="Alice",
                text="来张表情",
                msg_id="5001",
                mentioned_users=["bot"],
                bot_id="bot",
                immediate=True,
            )
            assert [ev[0] for ev in events_log] == ["chain", "onebot"]
            umo_text, chain_text = events_log[0][1]
            assert umo_text == "夏目安安:GroupMessage:246810"
            assert isinstance(chain_text, FakeMessageChain)
            assert any(isinstance(c, tuple) and c[0] == "plain" for c in chain_text.chain)

            action, params = events_log[1][1]
            assert action == "send_group_msg"
            assert params["group_id"] == 246810
            assert params["message"][0]["data"]["sub_type"] == 1
            assert params["message"][0]["data"]["summary"] == "[动画表情]"
            assert params["message"][0]["data"]["file"] == f"base64://{base64.b64encode(sticker_bytes).decode('ascii')}"
        finally:
            await scheduler.close()
            store.close()

        # 2. type="image" (regular photo) MUST stay normal MessageChain([Image]), NEVER OneBot sticker!
        events_log.clear()
        await send_segment_with_attachments(
            ctx,
            "夏目安安:GroupMessage:246810",
            "",
            [{"type": "image", "file_path": str(photo_file)}],
            reply_to_msg_id="6001",
        )
        assert len(events_log) == 1 and events_log[0][0] == "chain"
        _, chain_img = events_log[0][1]
        assert isinstance(chain_img, FakeMessageChain)
        assert isinstance(chain_img.chain[0], FakeReply) and chain_img.chain[0].id == "6001"
        assert isinstance(chain_img.chain[1], FakeImage) and chain_img.chain[1].value == str(photo_file)

        # 3. Non-aiocqhttp platform (telegram) -> falls back to normal MessageChain([Image]).
        events_log.clear()
        ctx_tg = make_ctx("telegram", FakeBot())
        await send_segment_with_attachments(
            ctx_tg, "夏目安安:GroupMessage:246810", "", [{"type": "sticker", "file_path": str(sticker_file)}]
        )
        assert len(events_log) == 1 and events_log[0][0] == "chain"
        assert isinstance(events_log[0][1][1].chain[0], FakeImage)

        # 4. Missing OneBot client -> falls back to normal MessageChain([Image]).
        events_log.clear()
        ctx_none = make_ctx("aiocqhttp", None)
        await send_segment_with_attachments(
            ctx_none, "夏目安安:GroupMessage:246810", "", [{"type": "sticker", "file_path": str(sticker_file)}]
        )
        assert len(events_log) == 1 and events_log[0][0] == "chain"
        assert isinstance(events_log[0][1][1].chain[0], FakeImage)

        # 5. OneBot call_action raises RuntimeError -> logs & falls back cleanly to MessageChain([Image]).
        events_log.clear()
        ctx_err = make_ctx("aiocqhttp", FakeBot(fail_exc=RuntimeError("napcat offline")))
        await send_segment_with_attachments(
            ctx_err,
            "夏目安安:FriendMessage:888999",
            "",
            [{"type": "sticker", "file_path": str(sticker_file)}],
            reply_to_msg_id="7001",
        )
        assert len(events_log) == 1 and events_log[0][0] == "chain"
        _, fb_chain = events_log[0][1]
        assert isinstance(fb_chain.chain[0], FakeReply) and fb_chain.chain[0].id == "7001"
        assert isinstance(fb_chain.chain[1], FakeImage) and fb_chain.chain[1].value == str(sticker_file)

        # 6. asyncio.CancelledError MUST propagate (never swallowed into fallback).
        events_log.clear()
        ctx_cancel = make_ctx("aiocqhttp", FakeBot(fail_exc=asyncio.CancelledError()))
        with pytest.raises(asyncio.CancelledError):
            await send_segment_with_attachments(
                ctx_cancel, "夏目安安:GroupMessage:246810", "", [{"type": "sticker", "file_path": str(sticker_file)}]
            )
        assert events_log == []

    asyncio.run(run())

