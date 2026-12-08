"""Regression & feature tests for private chat, rapid @, two-stage barge-in, auto-quote, and smart completion gate."""

from __future__ import annotations

import asyncio
import sys
import time
import types
from pathlib import Path
from typing import Any

from chat_dynamics.defaults import DEFAULT_DIRECT_TAIL_SECONDS, DEFAULT_PENDING_INPUT_SOFT_TIMEOUT
from chat_dynamics.models import (
    CoreConfig,
    DebounceItem,
    DebounceResult,
    ParticipationDecision,
)
from chat_dynamics.sdk import ReplyContext, ReplyDraft, ReplySentEvent, register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler, DebounceBuffer
from chat_dynamics.services.console_ops import save_full_core_config
from chat_dynamics.services.graph import ConversationDAG
from chat_dynamics.services.host_adapter import build_reply_inputs, send_segment_with_attachments
from chat_dynamics.services.room_rhythm import plan_batch_turns
from chat_dynamics.store import CoreSessionStore


def _make_scheduler(
    tmp_path: Path,
    *,
    reply_generator: Any = None,
    sent_records: list[tuple[str, str, str, dict[str, Any]]] | None = None,
    sleep_fn: Any = None,
    config_overrides: dict[str, Any] | None = None,
) -> tuple[Any, CoreDialogueScheduler, CoreSessionStore]:
    hub = reset_hub()
    store = CoreSessionStore(tmp_path / "barge.db")
    store.init()
    handle = register_extension("chat_dynamics", "2.1.1", title="Core", official=True)
    cfg = CoreConfig(
        enable=True,
        takeover_all=True,
        private_chat_enabled=True,
        bot_names=["安安"],
        debounce_seconds=0.06,
        **(config_overrides or {}),
    )
    sent = sent_records if sent_records is not None else []

    async def _default_gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
        return f"回:{ctx.trigger_text}"

    async def _send(umo: str, group_id: str, text: str, meta: dict[str, Any]) -> None:
        sent.append((umo, group_id, text, dict(meta)))

    async def _fast_sleep(_s: float) -> None:
        await asyncio.sleep(0)

    scheduler = CoreDialogueScheduler(
        handle=handle,
        config=cfg,
        store=store,
        reply_generator=reply_generator or _default_gen,
        segment_sender=_send,
        sleep_fn=sleep_fn or _fast_sleep,
    )
    scheduler.pacer.configure(base_thinking_delay=0.0, min_typing_delay=0.0, inter_burst_interval=0.0, min_opening_floor=0.0)
    return hub, scheduler, store


def test_stage1_barge_in_cancels_pre_send_generation_and_coalesces_private_chat(tmp_path: Path) -> None:
    """Private chat: follow-up during LLM generation cancels Turn 1 cleanly and merges [Msg1, Msg2] into ONE reply."""

    async def run() -> None:
        started_1 = asyncio.Event()
        gen_inputs: list[str] = []
        cancelled_runs: list[str] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def slow_gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            gen_inputs.append(ctx.trigger_text)
            if "补充一下" not in ctx.trigger_text:
                started_1.set()
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cancelled_runs.append(ctx.trigger_text)
                    raise
            return f"合并回复:{ctx.trigger_text}"

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=slow_gen, sent_records=sent)
        scheduler.debounce.configure(base_cooldown=0.06, extended_cooldown=0.14, direct_tail_seconds=0.04)
        try:
            t1 = asyncio.create_task(
                scheduler.ingest_message(
                    umo="qq:FriendMessage:u1", group_id="", user_id="u1", sender_name="Alice",
                    text="帮我查个报错？", msg_id="pm_1", bot_id="bot", is_private=True, immediate=True,
                )
            )
            await asyncio.wait_for(started_1.wait(), timeout=1.0)

            # User sends a follow-up BEFORE bubble 0 is sent -> Stage 1 barge-in!
            t0 = time.monotonic()
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u1", group_id="", user_id="u1", sender_name="Alice",
                text="补充一下是 Python 的 KeyError。", msg_id="pm_2", bot_id="bot", is_private=True,
            )
            await asyncio.wait_for(t1, timeout=1.0)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.5, f"Stage 1 cancellation was too slow ({elapsed:.2f}s)"

            await asyncio.sleep(0.14)
            while scheduler.debounce._background_tasks:
                await asyncio.gather(*list(scheduler.debounce._background_tasks), return_exceptions=True)

            assert cancelled_runs == ["帮我查个报错？"]
            assert len(gen_inputs) == 2
            combined_sent = "\n".join(s[2] for s in sent)
            assert "帮我查个报错？" in combined_sent and "补充一下是 Python 的 KeyError。" in combined_sent
            assert all(s[3].get("trigger_msg_id") == "pm_2" for s in sent)
            assert not any("走神" in s[2] for s in sent)
            # Private chat never adds reply_to_msg_id.
            assert all("reply_to_msg_id" not in s[3] for s in sent)
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_stage2_barge_in_stops_remaining_bubbles_and_records_only_sent_content(tmp_path: Path) -> None:
    """Mid-delivery follow-up stops unsent bubbles & stickers immediately and records only what was actually sent."""

    async def run() -> None:
        first_sent = asyncio.Event()
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        sent_events: list[ReplySentEvent] = []

        async def multi_bubble_gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            if "先停一下" in ctx.trigger_text:
                return "好的听你说"
            return "第一条气泡内容已经发出来了。\n\n第二条气泡不该发出来。\n\n第三条气泡也不该发出来。"

        async def _send(umo: str, group_id: str, text: str, meta: dict[str, Any]) -> None:
            sent.append((umo, group_id, text, dict(meta)))
            if "第一条气泡" in text:
                first_sent.set()

        _hub, scheduler, store = _make_scheduler(
            tmp_path, reply_generator=multi_bubble_gen, sleep_fn=asyncio.sleep,
        )
        scheduler._segment_sender = _send
        scheduler.pacer.configure(
            base_thinking_delay=0.0, min_typing_delay=0.0, max_typing_delay=0.0,
            inter_burst_interval=3.0, chars_per_second=10.0, private_delay_scale=1.0, min_opening_floor=0.0,
        )
        scheduler.debounce.configure(base_cooldown=0.05, extended_cooldown=0.1, direct_tail_seconds=0.04)

        ext = register_extension("ext_spy", "1.0.0", title="Spy")
        ext.on("after_reply_sent", lambda ev: sent_events.append(ev))

        def _attach_sticker(draft: ReplyDraft) -> ReplyDraft:
            if "第一条气泡" in draft.text:
                draft.attachments.append({"file_path": "/tmp/sticker.png"})
            return draft

        ext.use("after_reply_draft", _attach_sticker)
        try:
            t1 = asyncio.create_task(
                scheduler.ingest_message(
                    umo="qq:FriendMessage:u2", group_id="", user_id="u2", sender_name="Bob",
                    text="给我讲个故事？", msg_id="pm_10", bot_id="bot", is_private=True, immediate=True,
                )
            )
            await asyncio.wait_for(first_sent.wait(), timeout=1.0)

            t0 = time.monotonic()
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u2", group_id="", user_id="u2", sender_name="Bob",
                text="先停一下我想换个话题。", msg_id="pm_11", bot_id="bot", is_private=True,
            )
            await asyncio.wait_for(t1, timeout=1.0)
            assert (time.monotonic() - t0) < 0.5, "Stage 2 inter-burst sleep did not wake immediately!"

            await asyncio.sleep(0.14)
            while scheduler.debounce._background_tasks:
                await asyncio.gather(*list(scheduler.debounce._background_tasks), return_exceptions=True)

            # Bubble 2, Bubble 3, and sticker were NOT sent!
            texts = [s[2] for s in sent]
            assert any("第一条气泡" in t for t in texts)
            assert not any("第二条气泡" in t or "第三条气泡" in t for t in texts)
            assert not any(s[3].get("attachment_only") for s in sent)
            assert any("好的听你说" in t for t in texts)

            # after_reply_sent for Turn 1 recorded ONLY Bubble 1 and empty attachments!
            assert len(sent_events) == 2
            assert sent_events[0].reply_text == "第一条气泡内容已经发出来了。"
            assert sent_events[0].metadata["attachments"] == []

            # DAG chronological order: pm_10 -> bot_1 (stamped at first_sent_ts) -> pm_11 -> bot_2!
            sess = scheduler._sessions["qq:FriendMessage:u2"]
            ordered = sess.dag.get_recent_nodes(10)
            idx_bot1 = next(i for i, n in enumerate(ordered) if n.is_bot and "第一条气泡" in n.text)
            idx_pm11 = next(i for i, n in enumerate(ordered) if n.msg_id == "pm_11")
            assert idx_bot1 < idx_pm11
        finally:
            ext.dispose()
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_group_multi_user_rapid_at_splits_per_speaker_and_auto_quotes(tmp_path: Path) -> None:
    """Multiple users @bot in one batch split into per-speaker sequential turns with auto-quote on first bubble."""

    async def run() -> None:
        seen_ctx: list[ReplyContext] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            seen_ctx.append(ctx)
            return f"回{ctx.sender_name}:{ctx.trigger_text}\n\n第二条补充"

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=gen, sent_records=sent)
        scheduler.debounce.configure(base_cooldown=0.12, extended_cooldown=0.25, direct_tail_seconds=0.06)
        try:
            # Put UMO in busy briefly to simulate rapid multi-user @bot arriving while busy
            await scheduler.debounce.set_umo_busy("qq:group:g_multi", True)
            await scheduler.ingest_message(
                umo="qq:group:g_multi", group_id="g_multi", user_id="u_a", sender_name="Alice",
                text="方案A怎么样？", msg_id="1001", mentioned_users=["bot"], bot_id="bot",
            )
            await scheduler.ingest_message(
                umo="qq:group:g_multi", group_id="g_multi", user_id="u_c", sender_name="Carol",
                text="路过吃瓜", msg_id="1002", bot_id="bot",
            )
            await scheduler.ingest_message(
                umo="qq:group:g_multi", group_id="g_multi", user_id="u_b", sender_name="Bob",
                text="帮我看下报错？", msg_id="1003", mentioned_users=["bot"], bot_id="bot",
            )
            await scheduler.debounce.set_umo_busy("qq:group:g_multi", False)
            await asyncio.sleep(0.18)
            while scheduler.debounce._background_tasks:
                await asyncio.gather(*list(scheduler.debounce._background_tasks), return_exceptions=True)

            # Two distinct replies in chronological order: Alice first, then Bob!
            assert [c.sender_id for c in seen_ctx] == ["u_a", "u_b"]
            assert seen_ctx[0].trigger_text == "方案A怎么样？"
            assert seen_ctx[1].trigger_text == "帮我看下报错？"
            assert "Bob" not in seen_ctx[0].trigger_text and "Alice" not in seen_ctx[1].trigger_text

            # First bubble of each split reply carries reply_to_msg_id; second bubble does NOT!
            alice_segs = [s for s in sent if s[3].get("trigger_msg_id") == "1001"]
            bob_segs = [s for s in sent if s[3].get("trigger_msg_id") == "1003"]
            assert len(alice_segs) == 2 and alice_segs[0][3].get("reply_to_msg_id") == "1001"
            assert "reply_to_msg_id" not in alice_segs[1][3]
            assert len(bob_segs) == 2 and bob_segs[0][3].get("reply_to_msg_id") == "1003"
            assert "reply_to_msg_id" not in bob_segs[1][3]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_group_interleaved_auto_quote_vs_bottom_no_quote_and_bystander_no_cancel(tmp_path: Path) -> None:
    """Bystander arriving during generation does NOT cancel User A's reply, and triggers auto-quote on bubble 0."""

    async def run() -> None:
        gen_gate = asyncio.Event()
        gen_started = asyncio.Event()
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            if "需要等一下" in ctx.trigger_text:
                gen_started.set()
                await gen_gate.wait()
            return f"答:{ctx.trigger_text}"

        _hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=gen, sent_records=sent)
        scheduler.debounce.configure(base_cooldown=0.06, extended_cooldown=0.12, direct_tail_seconds=0.04)
        try:
            # 1. Target at bottom (no interleaving) -> NO reply_to_msg_id
            await scheduler.ingest_message(
                umo="qq:group:g_q", group_id="g_q", user_id="u_a", sender_name="Alice",
                text="直接问一句？", msg_id="2001", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 1 and "reply_to_msg_id" not in sent[0][3]

            # 2. Bystander chimes in while User A's reply is generating -> does NOT cancel, DOES auto-quote 2002!
            t1 = asyncio.create_task(
                scheduler.ingest_message(
                    umo="qq:group:g_q", group_id="g_q", user_id="u_a", sender_name="Alice",
                    text="需要等一下的问题？", msg_id="2002", mentioned_users=["bot"], bot_id="bot", immediate=True,
                )
            )
            await asyncio.wait_for(gen_started.wait(), timeout=1.0)
            await scheduler.ingest_message(
                umo="qq:group:g_q", group_id="g_q", user_id="u_b", sender_name="Bob",
                text="哈哈路过插一句", msg_id="2003", bot_id="bot",
            )
            gen_gate.set()
            await asyncio.wait_for(t1, timeout=1.0)

            assert len(sent) == 2
            assert sent[1][3].get("trigger_msg_id") == "2002"
            assert sent[1][3].get("reply_to_msg_id") == "2002"
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_direct_tail_respects_incompleteness_smart_completion_gate_and_private_skips_routing(tmp_path: Path) -> None:
    """Verify defaults, direct_tail not cutting incomplete extension, smart completion gate, and private routing skip."""
    assert DEFAULT_DIRECT_TAIL_SECONDS == 1.2
    assert DEFAULT_PENDING_INPUT_SOFT_TIMEOUT == 6.0

    async def run() -> None:
        # 1. direct_tail must NOT truncate incomplete utterance ("等一下") to direct_tail_seconds!
        flushed: list[DebounceResult] = []
        buf = DebounceBuffer(
            base_cooldown=0.10, extended_cooldown=0.22, max_cap=0.6, direct_tail_seconds=0.04,
        )
        try:
            await buf.ingest(
                "qq:FriendMessage:u1", "u1", "等一下", None, lambda r: _append(flushed, r),
                sender_name="Alice", msg_id="d1", room_batch=False, direct_tail=True,
            )
            await asyncio.sleep(0.08)  # > direct_tail_seconds (0.04), < extended_cooldown (0.22)
            assert len(flushed) == 0, "direct_tail should NOT cut off incomplete utterance!"
            await asyncio.sleep(0.20)
            assert len(flushed) == 1
        finally:
            await buf.close()

        # 2. Smart completion gate + semantic_completion_enabled config sync + private skips router.attribute_out_of_lock
        jev_calls: list[str] = []
        router_calls: list[str] = []
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        _hub, scheduler, store = _make_scheduler(tmp_path, sent_records=sent)

        orig_attr = scheduler.router.attribute_out_of_lock

        async def spy_attr(*args: Any, **kwargs: Any) -> Any:
            router_calls.append(str(kwargs.get("umo") or ""))
            return await orig_attr(*args, **kwargs)

        scheduler.router.attribute_out_of_lock = spy_attr  # type: ignore[method-assign]

        async def spy_jev(state: dict[str, Any], _qs: dict[str, Any]) -> dict[str, Any]:
            jev_calls.append(str(state.get("conversation", {}).get("text") or ""))
            return {
                "completion": {
                    "type": "choice", "choice": "complete", "confidence": 0.95,
                    "probabilities": {"complete": 0.95, "wait": 0.05},
                }
            }

        scheduler.decider.bind_jev_evaluator(spy_jev)
        try:
            # Complete question with '？' -> skips _check_direct_completion (0 Jev calls) AND private skips routing!
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u9", group_id="", user_id="u9", sender_name="Alice",
                text="今天天气怎么样？", msg_id="p_c1", bot_id="bot", is_private=True, immediate=True,
            )
            # Substantive >=24 chars -> skips _check_direct_completion!
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u9", group_id="", user_id="u9", sender_name="Alice",
                text="请帮我把这段代码整理一下并加上完整的边界测试用例谢谢", msg_id="p_c2",
                bot_id="bot", is_private=True, immediate=True,
            )
            assert jev_calls == []
            assert router_calls == []

            # Short ambiguous lead-in without terminal punct -> DOES call _check_direct_completion!
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u9", group_id="", user_id="u9", sender_name="Alice",
                text="我跟你说个事", msg_id="p_c3", bot_id="bot", is_private=True, immediate=True,
            )
            assert jev_calls == ["我跟你说个事"]

            # Disabling semantic_completion_enabled via config stops even short lead-ins from calling Jev!
            save_full_core_config(scheduler, {"semantic_completion_enabled": False})
            assert scheduler.decider.semantic_completion_enabled is False
            await scheduler.ingest_message(
                umo="qq:FriendMessage:u9", group_id="", user_id="u9", sender_name="Alice",
                text="再跟你说个事", msg_id="p_c4", bot_id="bot", is_private=True, immediate=True,
            )
            assert jev_calls == ["我跟你说个事"]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_build_reply_inputs_multispeaker_and_send_segment_reply_component() -> None:
    """Multi-speaker trigger_text formats cleanly without double-prefix, and Reply component attaches on bubble 0."""
    ctx = ReplyContext(
        umo="qq:group:g1", group_id="g1", persona_id="p1",
        trigger_text="[Alice]: 吃火锅吗\n[Bob]: 烤肉不错",
        sender_id="u_b", sender_name="Bob", history=[],
    )
    _, user_prompt = build_reply_inputs(ctx)
    assert "[Current Turn]\n[Alice]: 吃火锅吗\n[Bob]: 烤肉不错" in user_prompt
    assert "[Current Turn] Bob: [Alice]:" not in user_prompt

    # Verify plan_batch_turns splits multi-speaker @bot cleanly
    dag = ConversationDAG("qq:group:g1")
    turn = DebounceResult(
        umo="qq:group:g1", user_id="__room__", consolidated_text="",
        items=[
            DebounceItem(text="问1", event=None, timestamp=1.0, msg_id="1", mentioned_users=["bot"], user_id="u_a", sender_name="Alice"),
            DebounceItem(text="问2", event=None, timestamp=2.0, msg_id="2", mentioned_users=["bot"], user_id="u_b", sender_name="Bob"),
        ],
    )
    plans = plan_batch_turns(turn, bot_id="bot", bot_names=(), dag=dag)
    assert len(plans) == 2 and all(p.split_multi_direct for p in plans)
    assert [p.primary_item.user_id for p in plans] == ["u_a", "u_b"]

    # Verify send_segment_with_attachments prepends Reply component when astrbot components exist
    async def run_send() -> None:
        sent_chains: list[Any] = []

        class _FakeChain:
            def __init__(self) -> None:
                self.chain: list[Any] = []

            def message(self, text: str) -> _FakeChain:
                self.chain.append(("plain", text))
                return self

        class _FakeReply:
            def __init__(self, id: str) -> None:
                self.id = id

        class _FakeImage:
            @staticmethod
            def fromFileSystem(fp: str) -> tuple[str, str]:
                return ("image", fp)

            @staticmethod
            def fromURL(url: str) -> tuple[str, str]:
                return ("image_url", url)

        class _FakeCtx:
            async def send_message(self, umo: str, chain: Any) -> None:
                sent_chains.append((umo, chain))

        fake_ev = types.ModuleType("astrbot.api.event")
        fake_ev.MessageChain = _FakeChain  # type: ignore[attr-defined]
        fake_mc = types.ModuleType("astrbot.api.message_components")
        fake_mc.Image = _FakeImage  # type: ignore[attr-defined]
        fake_mc.Reply = _FakeReply  # type: ignore[attr-defined]
        fake_api = types.ModuleType("astrbot.api")
        fake_root = types.ModuleType("astrbot")

        saved = {k: sys.modules.get(k) for k in ("astrbot", "astrbot.api", "astrbot.api.event", "astrbot.api.message_components")}
        sys.modules.update({
            "astrbot": fake_root, "astrbot.api": fake_api,
            "astrbot.api.event": fake_ev, "astrbot.api.message_components": fake_mc,
        })
        try:
            await send_segment_with_attachments(_FakeCtx(), "qq:group:g1", "收到啦", reply_to_msg_id="998877")
            assert len(sent_chains) == 1
            chain = sent_chains[0][1].chain
            assert isinstance(chain[0], _FakeReply) and chain[0].id == "998877"
            assert chain[1] == ("plain", "收到啦")
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    asyncio.run(run_send())


async def _append(target: list[DebounceResult], res: DebounceResult) -> None:
    target.append(res)
