"""Focused tests for Chat Dynamics v2 core latency optimizations (W0, W1 wiring, W2, W3, W4)."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chat_dynamics.defaults import (
    DEFAULT_BG_IDLE_GRACE_SECONDS,
    DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
    DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS,
)
from chat_dynamics.models import CoreConfig, DebounceResult, GroupChatMode, ParticipationDecision
from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler, DebounceBuffer
from chat_dynamics.services.decider import _should_check_direct_completion
from chat_dynamics.services.host_adapter import build_reply_inputs, generate_host_reply
from chat_dynamics.services.latency_trace import LatencyTracker, TurnLatencyTrace
from chat_dynamics.services.pacer import BuiltinPacer
from chat_dynamics.services.tool_profiles import (
    has_tool_intent,
    predict_prefetch_tier,
    select_context_tier,
    select_tool_profile,
)
from chat_dynamics.services.tuning_sync import sync_runtime_tuning
from chat_dynamics.store import CoreSessionStore


class _FakeTool:
    def __init__(self, name: str, *, active: bool = True) -> None:
        self.name = name
        self.active = active


class _FakeToolSet:
    def __init__(self, tools: list[_FakeTool]) -> None:
        self.tools = list(tools)

    def get_tool(self, name: str) -> _FakeTool | None:
        return next((t for t in self.tools if t.name == name), None)


def _make_scheduler(
    tmp_path: Path,
    *,
    reply_text: str = "收到啦，没问题。",
    reply_delay: float = 0.0,
    max_concurrent_agents: int = 2,
    sent_out: list[tuple[str, str, str, dict[str, Any]]] | None = None,
) -> tuple[Any, CoreDialogueScheduler, CoreSessionStore]:
    hub = reset_hub()
    store = CoreSessionStore(tmp_path / "latency_core.db")
    store.init()
    handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
    sent = sent_out if sent_out is not None else []

    async def _gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
        if reply_delay > 0:
            await asyncio.sleep(reply_delay)
        ctx.extra["_tool_count"] = 0 if ctx.extra.get("tool_profile") == "lean" else 5
        ctx.extra["_prompt_chars"] = 512
        return reply_text

    async def _send(umo: str, gid: str, text: str, meta: dict[str, Any]) -> None:
        sent.append((umo, gid, text, dict(meta)))

    cfg = CoreConfig(
        enable=True,
        takeover_all=True,
        private_chat_enabled=True,
        presence_knob="sensible",
        debounce_seconds=0.08,
        max_concurrent_agents=max_concurrent_agents,
    )
    sched = CoreDialogueScheduler(
        handle=handle, config=cfg, store=store, reply_generator=_gen, segment_sender=_send, sleep_fn=lambda _s: asyncio.sleep(0)
    )
    sched.pacer.configure(base_thinking_delay=0.0, min_typing_delay=0.0, inter_burst_interval=0.0, min_opening_floor=0.0)
    return hub, sched, store


# ---------------------------------------------------------------------------
# W0: LatencyTracker ring buffer, percentiles, INFO log, overview exposure
# ---------------------------------------------------------------------------
def test_w0_latency_tracker_ring_buffer_percentiles_and_no_chat_leak(caplog) -> None:
    tracker = LatencyTracker(maxlen=200)
    with caplog.at_level(logging.INFO, logger="chat_dynamics.latency"):
        for i in range(250):
            tracker.record(
                TurnLatencyTrace(
                    umo=f"group:g{i % 3}",
                    ingest_ms=float(i % 10),
                    debounce_wait_ms=350.0,
                    routing_ms=5.0,
                    decision_ms=20.0,
                    prefetch_hit=(i % 2 == 0),
                    reply_ctx_ms=40.0,
                    reply_ctx_timeouts=["slow_ext"] if i % 50 == 0 else [],
                    budget_wait_ms=1.0,
                    llm_gen_ms=float(100 + i),
                    tool_profile="lean" if i % 2 == 0 else "full",
                    tool_count=0 if i % 2 == 0 else 27,
                    context_tier="standard" if i % 2 == 0 else "full",
                    opening_sleep_ms=0.0,
                    first_send_ms=12.0,
                    ttfr_from_flush_ms=float(180 + i),
                    ttfr_from_last_msg_ms=float(530 + i),
                )
            )
    snap = tracker.summary()
    assert snap["count"] == 200
    assert snap["total_recorded"] == 250
    assert snap["window"] == 200
    assert snap["prefetch_hit_rate"] == 0.5
    assert snap["tool_profiles"] == {"lean": 100, "full": 100}
    assert snap["timeout_plugins"]["slow_ext"] == 4
    # Window holds i=50..249 -> llm_gen_ms 150..349 -> P50 ~ 249.5, P95 ~ 339.1
    assert 248.0 <= snap["stages"]["llm_gen_ms"]["p50"] <= 251.0
    assert 338.0 <= snap["stages"]["llm_gen_ms"]["p95"] <= 341.0
    assert snap["last"]["tool_profile"] == "full"
    assert any("turn_latency umo=group:" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# W1 wiring: bg_idle_grace_seconds=15.0 at capacity=2 + foreground marking
# ---------------------------------------------------------------------------
def test_w1_scheduler_budget_wiring_and_tuning_sync(tmp_path: Path) -> None:
    async def _run() -> None:
        _hub, sched, store = _make_scheduler(tmp_path, max_concurrent_agents=2)
        try:
            assert sched.budget.bg_idle_grace_seconds == DEFAULT_BG_IDLE_GRACE_SECONDS == 15.0
            # Re-applying config with capacity=2 keeps grace enabled (no longer zeroed!)
            sched.apply_config(sched.config, persist=False)
            assert sched.budget.bg_idle_grace_seconds == 15.0

            # Tuning sync updates bg_idle_grace_seconds & latency knobs
            sync_runtime_tuning(
                sched,
                {
                    "bg_idle_grace_seconds": 9.5,
                    "bg_preempt_local_same_origin": False,
                    "direct_complete_tail_seconds": 0.42,
                    "opening_floor_waive_on_slow_gen": False,
                    "reply_context_timeout_seconds": 1.8,
                    "speculative_prefetch_enabled": False,
                    "tiered_tool_routing_enabled": False,
                    "tiered_context_budget_enabled": False,
                },
            )
            assert sched.budget.bg_idle_grace_seconds == 9.5
            assert sched.debounce.direct_complete_tail_seconds == 0.42
            assert sched.pacer.waive_floor_on_slow_gen is False
            assert sched.runtime_tuning["reply_context_timeout_seconds"] == 1.8
            assert sched.runtime_tuning["speculative_prefetch_enabled"] is False
            assert sched.runtime_tuning["tiered_tool_routing_enabled"] is False
            assert sched.runtime_tuning["tiered_context_budget_enabled"] is False
        finally:
            await sched.close()
            store.close()

    asyncio.run(_run())


def test_w1_bind_host_llm_gateway_registers_resolved_bg_provider() -> None:
    from chat_dynamics.sdk import LLMGateway
    from chat_dynamics.services.host_adapter import bind_host_llm_gateway

    async def _run() -> None:
        registered: list[str] = []

        class _FakeBudget:
            def bind_locality_resolver(self, _fn: Any) -> None:
                pass

            def register_bg_provider(self, pid: str) -> None:
                registered.append(pid)

        class _FakeRerankProv:
            async def rerank(self, *, query: str, documents: list[str], top_n: int) -> list[Any]:
                return [SimpleNamespace(index=0, relevance_score=0.9)]

        class _FakeHostCtx:
            async def get_current_chat_provider_id(self, _umo: str) -> str:
                return "local_qwen_resolved"

            async def llm_generate(self, **_kw: Any) -> Any:
                return SimpleNamespace(completion_text="ok")

            def get_provider_by_id(self, pid: str) -> Any:
                return _FakeRerankProv() if pid == "local_rerank_cfg" else None

        gw = LLMGateway()
        cfg = CoreConfig(reply_provider="", rerank_provider="local_rerank_cfg")
        bind_host_llm_gateway(_FakeHostCtx(), gw, lambda: cfg, budget=_FakeBudget())

        assert await gw.chat("hi", provider_id="") == "ok"
        assert await gw.rerank("q", ["d1"], provider_id="") == [{"index": 0, "relevance_score": 0.9}]
        assert registered == ["local_qwen_resolved", "local_rerank_cfg"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# W2: 2-profile tool router, deterministic tool sorting, context tiering
# ---------------------------------------------------------------------------
def test_w2_tool_profiles_context_tiers_and_host_adapter_routing() -> None:
    assert select_tool_profile(action="close", state="disengaging", length="brief", is_private=False) == "lean"
    assert select_tool_profile(action="acknowledge", state="casual", length="brief", is_private=False, trigger_text="好的收到") == "lean"
    assert select_tool_profile(action="reply", state="playful", length="normal", is_private=False, trigger_text="哈哈今天真离谱") == "lean"
    # Multi-speaker ambient stays lean even with keywords unless unattached images exist
    assert select_tool_profile(
        action="reply", state="casual", length="normal", is_private=False,
        multi_speaker_ambient=True, trigger_text="帮我查记忆和Steam", has_unattached_images=False,
    ) == "lean"
    assert select_tool_profile(
        action="reply", state="casual", length="normal", is_private=False,
        multi_speaker_ambient=True, trigger_text="看看图", has_unattached_images=True,
    ) == "full"
    # Full escalations: private, focused, detailed, clarify, unattached images, keywords, disabled toggle
    assert select_tool_profile(action="reply", state="casual", length="brief", is_private=True, trigger_text="嗨") == "lean"
    assert select_tool_profile(action="reply", state="focused", length="normal", is_private=False, trigger_text="这咋办") == "full"
    assert select_tool_profile(action="reply", state="casual", length="detailed", is_private=False, trigger_text="展开讲讲") == "full"
    assert select_tool_profile(action="clarify", state="casual", length="brief", is_private=False, trigger_text="哪个") == "full"
    assert select_tool_profile(action="reply", state="casual", length="normal", is_private=False, trigger_text="画一张小猫") == "full"
    assert select_tool_profile(action="reply", state="casual", length="normal", is_private=False, trigger_text="看看谁在玩steam") == "full"
    assert select_tool_profile(action="reply", state="casual", length="normal", is_private=False, trigger_text="帮我记住明天开会") == "full"
    assert select_tool_profile(action="reply", state="casual", length="normal", is_private=False, trigger_text="哈哈", has_unattached_images=True) == "lean"
    assert select_tool_profile(action="reply", state="casual", length="normal", is_private=False, trigger_text="哈哈", tiered_enabled=False) == "full"
    assert has_tool_intent("查一下百科图鉴") is True
    assert has_tool_intent("今天晚饭吃啥") is False

    # Context tier selection
    assert select_context_tier(action="close", state="disengaging", length="brief", is_private=False, trigger_text="晚安") == "minimal"
    assert select_context_tier(action="acknowledge", state="casual", length="brief", is_private=False, trigger_text="收到") == "minimal"
    assert select_context_tier(action="acknowledge", state="casual", length="brief", is_private=False, trigger_text="真的吗？") == "standard"
    assert select_context_tier(action="reply", state="playful", length="normal", is_private=False, trigger_text="哈哈笑死") == "minimal"
    assert select_context_tier(action="reply", state="focused", length="normal", is_private=False, trigger_text="怎么配环境？") == "full"
    assert select_context_tier(action="close", state="disengaging", length="brief", is_private=True, trigger_text="晚安") == "full"
    assert predict_prefetch_tier(is_private=False, is_direct=True, trigger_text="今天怎么样？") == "minimal"
    assert predict_prefetch_tier(is_private=False, is_direct=True, trigger_text="哈哈太乐了") == "minimal"

    # build_reply_inputs trims history according to context_tier (8 / 16 / 30)
    hist = [{"id": f"m{i}", "user_id": "u1", "sender_name": "A", "text": f"msg_{i}"} for i in range(30)]
    _, p_min = build_reply_inputs(ReplyContext("g", "g", "p", "晚安", history=hist, extra={"context_tier": "minimal"}), history_messages=30)
    _, p_std = build_reply_inputs(ReplyContext("g", "g", "p", "哈哈", history=hist, extra={"context_tier": "standard"}), history_messages=30)
    _, p_full = build_reply_inputs(ReplyContext("g", "g", "p", "详细说", history=hist, extra={"context_tier": "full"}), history_messages=30)
    assert "msg_22" in p_min and "msg_21" not in p_min
    assert "msg_14" in p_std and "msg_13" not in p_std
    assert "msg_0" in p_full and "msg_29" in p_full

    # generate_host_reply: lean bypasses tool_loop_agent; full sorts active tools deterministically
    async def _run_host() -> None:
        calls: dict[str, list[Any]] = {"agent": [], "chat": []}

        async def _agent(**kw: Any) -> Any:
            calls["agent"].append([t.name for t in kw["tools"].tools])
            return SimpleNamespace(completion_text="agent_reply")

        async def _chat(prompt: str, **_kw: Any) -> str:
            calls["chat"].append(prompt)
            return "lean_reply"

        tset = _FakeToolSet([_FakeTool("z_tool"), _FakeTool("a_tool"), _FakeTool("m_tool"), _FakeTool("off_tool", active=False)])
        host_ctx = SimpleNamespace(
            tool_loop_agent=_agent,
            get_llm_tool_manager=lambda: SimpleNamespace(get_full_tool_set=lambda: tset),
            get_current_chat_provider_id=lambda _u: "p1",
        )
        llm = SimpleNamespace(chat=_chat, record_usage=lambda **_kw: None)

        rc_lean = ReplyContext("g:1", "1", "p", "哈哈", extra={"event": SimpleNamespace(), "tool_profile": "lean"})
        assert await generate_host_reply(host_ctx, llm, rc_lean) == "lean_reply"
        assert rc_lean.extra["_tool_profile"] == "lean" and rc_lean.extra["_tool_count"] == 0
        assert len(calls["agent"]) == 0 and len(calls["chat"]) == 1

        rc_full = ReplyContext("g:1", "1", "p", "画一只猫", extra={"event": SimpleNamespace(), "tool_profile": "full"})
        assert await generate_host_reply(host_ctx, llm, rc_full) == "agent_reply"
        assert rc_full.extra["_tool_profile"] == "full" and rc_full.extra["_tool_count"] == 3
        assert calls["agent"] == [["a_tool", "m_tool", "z_tool"]]

    asyncio.run(_run_host())


# ---------------------------------------------------------------------------
# W3: Adaptive debounce, tighter completion gate, pacer waive, persona cache,
#     router skip on @bot, ingress/egress decoupling
# ---------------------------------------------------------------------------
def test_w3_adaptive_debounce_completion_gate_and_pacer_waive() -> None:
    # Tighter _should_check_direct_completion
    assert _should_check_direct_completion("[图片]") is True
    assert _should_check_direct_completion("但是") is True
    assert _should_check_direct_completion("我跟你说个事") is True  # len 6, no terminal punct
    assert _should_check_direct_completion("帮我看下今天天气怎样") is False  # len 10 > 8
    assert _should_check_direct_completion("在吗？") is False  # terminal punct
    assert _should_check_direct_completion("好的") is False  # trivial chatter

    # Pacer opening delay waives floor on slow gen, keeps inter_burst_delay
    pacer = BuiltinPacer()
    assert pacer.opening_delay(first_fragment="收到啦", input_text="你好", mode=GroupChatMode.CHILL_FADE, elapsed_gen_seconds=8.0) == 0.0
    assert pacer.inter_burst_delay(fragment_text="第二句补充细节", mode=GroupChatMode.CHILL_FADE) > 0.5
    pacer.configure(waive_floor_on_slow_gen=False)
    assert pacer.opening_delay(first_fragment="收到啦", input_text="你好", mode=GroupChatMode.CHILL_FADE, elapsed_gen_seconds=8.0) >= 0.6

    # Adaptive debounce: complete direct uses short tail (0.04s), short ambiguous / [图片] keeps direct_tail (0.14s)
    async def _run_debounce() -> None:
        flushed: list[DebounceResult] = []

        async def _on_flush(res: DebounceResult) -> None:
            flushed.append(res)

        buf = DebounceBuffer(
            base_cooldown=0.30, extended_cooldown=0.45, max_cap=1.0,
            direct_tail_seconds=0.14, direct_complete_tail_seconds=0.04,
        )
        try:
            assert DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS == 0.35
            await buf.ingest("g:1", "u1", "帮我看看今天天气怎么样？", None, _on_flush, msg_id="m1", direct_tail=True)
            await asyncio.sleep(0.08)  # > 0.04s, < 0.14s -> already flushed!
            assert len(flushed) == 1

            await buf.ingest("g:1", "u1", "[图片]", None, _on_flush, msg_id="m2", direct_tail=True)
            await asyncio.sleep(0.08)  # > 0.04s, < 0.14s -> must NOT cut off bare [图片]!
            assert len(flushed) == 1
            await asyncio.sleep(0.10)
            assert len(flushed) == 2

            await buf.ingest("g:1", "u1", "我刚才想说因为", None, _on_flush, msg_id="m3", direct_tail=True)
            await asyncio.sleep(0.20)  # Incomplete still stretches to extended_cooldown (0.45s)
            assert len(flushed) == 2
        finally:
            await buf.close()

    asyncio.run(_run_debounce())


def test_w3_persona_cache_skips_redundant_host_lookup() -> None:
    async def _run() -> None:
        lookups = {"n": 0}

        class _FakePersonaMgr:
            async def get_default_persona_v3(self, *, umo: str = "") -> dict[str, str]:
                lookups["n"] += 1
                return {"name": "kiki", "prompt": "Fresh host persona"}

        host_ctx = SimpleNamespace(persona_manager=_FakePersonaMgr())
        llm = SimpleNamespace(chat=lambda *_a, **_kw: asyncio.sleep(0, result="ok"), record_usage=lambda **_kw: None)

        # Fresh cached persona -> 0 host lookups
        rc_fresh = ReplyContext(
            "g:1", "1", "kiki", "你好",
            extra={"tool_profile": "lean", "_cached_persona_prompt": "Cached persona", "_cached_persona_at": time.monotonic()},
        )
        assert await generate_host_reply(host_ctx, llm, rc_fresh) == "ok"
        assert lookups["n"] == 0
        assert rc_fresh.extra["_rl_rollout"]["persona_prompt"] == "Cached persona"

        # Expired cached persona (>30s) -> refreshes from host
        rc_stale = ReplyContext(
            "g:1", "1", "kiki", "你好",
            extra={"tool_profile": "lean", "_cached_persona_prompt": "Old persona", "_cached_persona_at": time.monotonic() - 60.0},
        )
        assert await generate_host_reply(host_ctx, llm, rc_stale) == "ok"
        assert lookups["n"] == 1
        assert rc_stale.extra["_rl_rollout"]["persona_prompt"] == "Fresh host persona"

    asyncio.run(_run())


def test_w3_ingress_egress_decoupling_and_at_bot_router_skip(tmp_path: Path) -> None:
    async def _run() -> None:
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        hub, sched, store = _make_scheduler(tmp_path, sent_out=sent)
        ext = register_extension("slow_hooks_ext", "2.0.0", title="Slow Hooks")

        ingest_started = asyncio.Event()
        ingest_release = asyncio.Event()
        after_sent_lock_states: list[tuple[bool, bool]] = []
        router_calls: list[str] = []

        async def _slow_ingest(_ev: Any) -> None:
            ingest_started.set()
            await ingest_release.wait()

        async def _after_sent(ev: Any) -> None:
            sess = sched._sessions[ev.umo]
            after_sent_lock_states.append((sess.turn_lock.locked(), ev.umo in sched.debounce._busy_umos))

        ext.on("on_turn_ingested", _slow_ingest)
        ext.on("after_reply_sent", _after_sent)

        orig_attr = sched.router.attribute_out_of_lock

        async def _spy_attr(*args: Any, **kwargs: Any) -> Any:
            router_calls.append(str(kwargs.get("umo") or ""))
            return await orig_attr(*args, **kwargs)

        sched.router.attribute_out_of_lock = _spy_attr  # type: ignore[method-assign]
        try:
            # 1. dispatch_async=True: ingest_message returns immediately while slow on_turn_ingested is still blocked!
            t0 = time.monotonic()
            ok = await sched.ingest_message(
                umo="qq:group:g1", group_id="g1", user_id="u1", sender_name="Alice",
                text="帮我看下这个问题？", msg_id="m1", mentioned_users=["bot"], bot_id="bot",
                dispatch_async=True,
            )
            assert ok is True
            assert (time.monotonic() - t0) < 0.2
            await asyncio.wait_for(ingest_started.wait(), timeout=0.5)
            ingest_release.set()

            # Wait for debounce + reply delivery + background after_reply_sent
            for _ in range(40):
                if sent and after_sent_lock_states:
                    break
                await asyncio.sleep(0.03)
            assert len(sent) == 1
            # 2. @bot skipped router.attribute_out_of_lock!
            assert router_calls == []
            # 3. after_reply_sent ran OUTSIDE turn_lock and OUTSIDE _busy_umos!
            assert after_sent_lock_states == [(False, False)]
            # 4. Overview snapshot exposes latency summary!
            ov = sched.overview_snapshot()
            assert ov["latency"]["count"] >= 1
            assert ov["latency"]["last"]["tool_profile"] == "full"
            assert ov["latency"]["last"]["context_tier"] == "full"
        finally:
            await sched.close()
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# W4: Concurrent before_reply_context + targeted speculative prefetch
# ---------------------------------------------------------------------------
def test_w4_speculative_prefetch_hit_cancel_and_ambient_skip(tmp_path: Path) -> None:
    async def _run() -> None:
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        _hub, sched, store = _make_scheduler(tmp_path, sent_out=sent)
        ext = register_extension("prefetch_probe", "2.0.0", title="Prefetch Probe")
        mw_calls: list[tuple[str, str, bool]] = []

        async def _probe_ctx(ctx: ReplyContext) -> ReplyContext:
            mw_calls.append((ctx.trigger_text, str(ctx.extra.get("context_tier") or ""), bool(ctx.extra.get("speculative_prefetch"))))
            await asyncio.sleep(0.01)
            ctx.add_block("memory", "用户喜欢红茶。")
            return ctx

        ext.use("before_reply_context", _probe_ctx, priority=10)
        assert sched.runtime_tuning["reply_context_timeout_seconds"] == DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS
        try:
            # 1. Direct @bot question -> speculative prefetch predicts "full", decider returns "focused" ("full") -> HIT (1 call only!)
            await sched.ingest_message(
                umo="qq:group:g_pf", group_id="g_pf", user_id="u1", sender_name="Alice",
                text="帮我查一下这个报错原因？", msg_id="pf1", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert len(sent) == 1
            assert len(mw_calls) == 1
            assert mw_calls[0][1] == "full" and mw_calls[0][2] is True
            assert sched.latency_tracker.summary()["last"]["prefetch_hit"] is True

            # 2. Pure ambient message (not direct, not ongoing) -> NO speculative prefetch!
            mw_calls.clear()
            await sched.ingest_message(
                umo="qq:group:g_amb", group_id="g_amb", user_id="u2", sender_name="Bob",
                text="路过冒泡", msg_id="amb1", bot_id="bot", immediate=True,
            )
            assert mw_calls == []

            # 3. Direct group closure -> speculative prefetch predicts "standard", decider returns "close" ("minimal") -> tier mismatch cancels prefetch and runs minimal!
            mw_calls.clear()
            await sched.ingest_message(
                umo="qq:group:g_pf", group_id="g_pf", user_id="u1", sender_name="Alice",
                text="好的，我先去睡了，晚安", msg_id="pf2", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert any(tier == "minimal" and not is_spec for _, tier, is_spec in mw_calls)
            assert sched.latency_tracker.summary()["last"]["context_tier"] in {"full", "minimal"}
        finally:
            await sched.close()
            store.close()

    asyncio.run(_run())
