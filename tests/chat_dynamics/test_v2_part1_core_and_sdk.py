"""Comprehensive unit & integration tests for Dynamics v2 Part 1 Core & SDK upgrades."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.models import CoreConfig, DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import (
    DynamicsHub,
    ReplyContext,
    ReplySentEvent,
    TurnEvent,
    is_in_active_turn,
    register_extension,
    reset_hub,
    stage_turn_attachment,
    try_send_qq_sticker_for_event,
)
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.services.budget import AgentBudgetScheduler
from chat_dynamics.services.commands import build_commands_catalog
from chat_dynamics.services.console_ops import run_peek_context, run_turn_replay, save_full_core_config
from chat_dynamics.services.decision_codec import build_decision_state
from chat_dynamics.services.host_adapter import build_reply_inputs, generate_host_reply
from chat_dynamics.services.qq_sticker import try_send_qq_sticker_for_event as svc_try_send_qq_sticker_for_event
from chat_dynamics.services.room_rhythm import RoomBudgetTracker
from chat_dynamics.store import CoreSessionStore, TokenUsageStore
from chat_dynamics.store.image_store import validate_remote_image_url


def test_gateway_passes_provider_id_to_budget_circuit_breaker() -> None:
    """Milestone 1.1: LLMGateway._run passes actual provider_id to budget.run (no circuit bypass)."""
    hub = DynamicsHub()
    budget = AgentBudgetScheduler(capacity=2, circuit_threshold=2, circuit_base_cooldown=30.0)
    hub.llm.bind_budget(budget)

    async def failing_chat(_prompt: str, **_kw: Any) -> str:
        raise RuntimeError("upstream 502")

    hub.llm.bind_chat(failing_chat)

    async def _run() -> None:
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await hub.llm.chat("hi", provider_id="prov_x")
        assert budget.is_circuit_open("prov_x") is True
        assert budget.is_circuit_open("") is False
        await hub.llm.shutdown()

    asyncio.run(_run())


def test_io_runner_decoupled_from_llm_gateway_and_cancels_on_dispose() -> None:
    """Milestone 1.1: handle.submit_io runs on dedicated IORunner independent of LLMGateway."""
    hub = DynamicsHub()
    ext = hub.register_extension("world_ext", "2.0.0")
    completed: list[str] = []
    dropped: list[str] = []

    async def _run() -> None:
        ev = asyncio.Event()

        async def fast_io() -> None:
            completed.append("weather")
            ev.set()

        assert ext.submit_io(fast_io, name="world:weather") is True
        await asyncio.wait_for(ev.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        assert completed == ["weather"]
        assert hub.io.stats()["completed"] >= 1
        assert hub.llm.stats()["bg_queued"] == 0

        # Dispose cancels in-flight I/O jobs owned by the plugin and calls on_drop
        started = asyncio.Event()

        async def slow_io() -> None:
            started.set()
            await asyncio.sleep(10.0)

        assert ext.submit_io(slow_io, name="world:slow", on_drop=lambda: dropped.append("slow")) is True
        await asyncio.wait_for(started.wait(), timeout=2.0)
        ext.dispose()
        await asyncio.sleep(0.05)
        assert "slow" in dropped
        await hub.io.shutdown()

    asyncio.run(_run())


def test_sdk_shared_qq_sticker_helper_handles_self_id_and_send_oper(tmp_path: Path) -> None:
    """Milestone 1.2: Shared SDK QQ sticker helper sends sub_type=1, forwards self_id, sets _has_send_oper."""
    assert svc_try_send_qq_sticker_for_event is try_send_qq_sticker_for_event
    img = tmp_path / "stk.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeBot:
        async def call_action(self, action: str, **kwargs: Any) -> dict[str, Any]:
            calls.append((action, kwargs))
            return {"message_id": 7788}

    class FakeEvent:
        unified_msg_origin = "qq1:GroupMessage:123456"
        bot = FakeBot()
        message_obj = type("MsgObj", (), {"raw_message": {"self_id": 999888}})()
        _has_send_oper = False

        def get_platform_name(self) -> str:
            return "aiocqhttp"

        def get_group_id(self) -> str:
            return "123456"

    ev = FakeEvent()
    ok = asyncio.run(try_send_qq_sticker_for_event(ev, str(img), reply_to_msg_id="m42"))
    assert ok is True
    assert ev._has_send_oper is True
    assert len(calls) == 1
    action, kwargs = calls[0]
    assert action == "send_group_msg"
    assert kwargs["group_id"] == 123456
    assert kwargs["self_id"] == 999888
    assert kwargs["message"][0] == {"type": "reply", "data": {"id": "m42"}}
    assert kwargs["message"][1]["data"]["sub_type"] == 1
    assert kwargs["message"][1]["data"]["file"].startswith("base64://")


def test_turn_staging_and_reply_sent_metadata_propagation(tmp_path: Path) -> None:
    """Milestone 1.3 & 1.4: Tool-staged sticker flows through Core Pacer; metadata propagates IDs."""
    reset_hub()
    store = CoreSessionStore(tmp_path / "core.db")
    store.init()
    core_handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
    mem_handle = register_extension("dynamics_memory", "2.0.0", title="Memory", official=True)
    vis_handle = register_extension("visual_media", "2.0.0", title="Visual", official=True)

    seen_turn_events: list[TurnEvent] = []
    seen_sent_events: list[ReplySentEvent] = []
    delivered_calls: list[tuple[str, list[dict[str, Any]]]] = []

    mem_handle.on("on_turn_ingested", lambda ev: seen_turn_events.append(ev))
    mem_handle.on("after_reply_sent", lambda ev: seen_sent_events.append(ev))

    def _inject_memory_ids(ctx: ReplyContext) -> ReplyContext:
        ctx.extra["memory_injected_ids"] = [101, 202]
        return ctx

    mem_handle.use("before_reply_context", _inject_memory_ids)

    stk_path = tmp_path / "happy.png"
    stk_path.write_bytes(b"\x89PNG\r\n\x1a\n1234")

    # Outside a Core reply turn, staging returns False
    assert is_in_active_turn("qq:GroupMessage:100") is False
    assert vis_handle.stage_turn_attachment("qq:GroupMessage:100", {"type": "sticker", "file_path": str(stk_path)}) is False

    async def fake_reply_gen(ctx: ReplyContext, _dec: Any) -> str:
        assert is_in_active_turn(ctx.umo) is True
        staged = stage_turn_attachment(
            ctx.umo,
            {"type": "sticker", "sticker_id": "stk_smile", "file_path": str(stk_path)},
        )
        assert staged is True
        # Even with empty text, staged attachment MUST still deliver via Core Pacer!
        return ""

    async def fake_sender(_umo: str, _gid: str, text: str, meta: dict[str, Any]) -> list[str]:
        delivered_calls.append((text, list(meta.get("attachments") or ())))
        return ["plat_9001"]

    cfg = CoreConfig(enable=True, takeover_all=True, bot_names=["小安"])
    scheduler = CoreDialogueScheduler(
        handle=core_handle, config=cfg, store=store, reply_generator=fake_reply_gen,
        segment_sender=fake_sender, sleep_fn=lambda _s: asyncio.sleep(0),
    )

    async def _run() -> None:
        try:
            await scheduler.ingest_message(
                umo="qq:GroupMessage:100", group_id="100", user_id="u_alice", sender_name="Alice",
                text="先发一条基础消息", msg_id="m1", bot_id="bot1", immediate=True,
            )
            await scheduler.ingest_message(
                umo="qq:GroupMessage:100", group_id="100", user_id="u_bob", sender_name="Bob",
                text="@bot1 来个表情包", msg_id="m2", reply_to_id="m1", mentioned_users=["bot1", "u_alice"],
                bot_id="bot1", immediate=True,
            )
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(_run())

    # Canonical TurnEvent.metadata populated (including DAG backfill & bot_id/reply_to_bot/mentions_bot)
    ev2 = next(e for e in seen_turn_events if e.message_id == "m2")
    assert ev2.metadata["reply_to_sender_id"] == "u_alice"
    assert ev2.metadata["reply_sender_id"] == "u_alice"
    assert ev2.metadata["reply_to_sender_name"] == "Alice"
    assert ev2.metadata["reply_to_text"] == "先发一条基础消息"
    assert ev2.metadata["mentioned_ids"] == ["bot1", "u_alice"]
    assert ev2.metadata["bot_id"] == "bot1"
    assert ev2.metadata["mentions_bot"] is True
    assert ev2.metadata["reply_to_bot"] is False

    # Staged sticker delivered through Core Pacer with receipt + metadata propagation
    assert len(delivered_calls) == 1
    assert delivered_calls[0][1][0]["sticker_id"] == "stk_smile"
    assert len(seen_sent_events) == 1
    md = seen_sent_events[0].metadata
    assert md["platform_msg_ids"] == ["plat_9001"]
    assert md["staged_sticker_ids"] == ["stk_smile"]
    assert md["injected_memory_ids"] == [101, 202]


def test_turn_event_bot_quote_metadata_and_ambient_rate_limit_snapshot(tmp_path: Path) -> None:
    """Verifier regression: numeric QQ bot_id sets reply_to_bot/mentions_bot; ambient_rate_limit captured."""
    from chat_dynamics.models import ParticipationDecision
    from chat_dynamics.services.decision_replay import should_capture_snapshot

    reset_hub()
    store = CoreSessionStore(tmp_path / "bot_meta.db")
    store.init()
    handle = register_extension("chat_dynamics", "2.0.0", official=True)
    seen: list[TurnEvent] = []
    handle.on("on_turn_ingested", lambda ev: seen.append(ev))
    sched = CoreDialogueScheduler(
        handle=handle, config=CoreConfig(enable=True, takeover_all=True), store=store,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    async def _run() -> None:
        try:
            await sched.ingest_message(
                umo="qq:GroupMessage:555", group_id="555", user_id="u_user", sender_name="User",
                text="我说的是二代", msg_id="m_corr", reply_to_id="999001",
                mentioned_users=[], bot_id="2854196310", immediate=True,
                metadata={"reply_to_sender_id": "2854196310", "reply_to_text": "你上次玩的是尖塔一"},
            )
        finally:
            await sched.close()
            store.close()

    asyncio.run(_run())
    assert len(seen) == 1
    meta = seen[0].metadata
    assert meta["bot_id"] == "2854196310"
    assert meta["reply_to_bot"] is True
    assert meta["mentions_bot"] is False

    # ambient_rate_limit boundary reason MUST trigger snapshot capture even on plain text
    inp = DecisionInput(
        umo="qq:GroupMessage:555", group_id="555", user_id="u_user", sender_name="User",
        text="普通闲聊一句", msg_id="m_rl", persona_id="", vibe_mode=GroupChatMode.CHILL_FADE,
        telemetrics=RoomTelemetrics(), routing=RoutingResult(),
    )
    dec = ParticipationDecision(False, "ignore", "observing", "brief", "ambient_rate_limit", 0.8, 0.2, "m_rl", "builtin:jev")
    assert should_capture_snapshot(inp, dec) is True


def test_decision_snapshots_counterfactual_replay_and_labeling_api(tmp_path: Path) -> None:
    """Milestone 2.5: Decision snapshots persist, hydrate out-of-DAG replay, support counterfactuals & labels."""
    reset_hub()
    store = CoreSessionStore(tmp_path / "snap.db")
    store.init()
    handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
    cfg = CoreConfig(enable=True, takeover_all=True, bot_names=["小安"])
    scheduler = CoreDialogueScheduler(
        handle=handle, config=cfg, store=store,
        reply_generator=lambda _ctx, _dec: asyncio.sleep(0, result="[SKIP]"),
        segment_sender=lambda *_a: asyncio.sleep(0, result=[]),
        sleep_fn=lambda _s: asyncio.sleep(0),
    )
    web_host = CoreWebHost(handle=handle, scheduler=scheduler, store=store)

    async def mock_jev(state: dict[str, Any], _qs: dict[str, Any]) -> dict[str, Any]:
        # Reply only when explicitly replying to bot or direct; otherwise ignore
        to_bot = bool(state.get("routing", {}).get("reply_bot") or state.get("routing", {}).get("to_bot"))
        if to_bot:
            return {
                "join": {"type": "noul", "noul": 0.90},
                "action": {"type": "choice", "choice": "reply", "confidence": 0.90, "probabilities": {"ignore": 0.02, "acknowledge": 0.02, "clarify": 0.02, "reply": 0.90, "close": 0.04}},
                "state": {"type": "choice", "choice": "casual", "confidence": 0.90, "probabilities": {"observing": 0.02, "casual": 0.90, "focused": 0.02, "supportive": 0.02, "playful": 0.02, "disengaging": 0.02}},
                "length": {"type": "choice", "choice": "brief", "confidence": 0.90, "probabilities": {"brief": 0.90, "normal": 0.05, "detailed": 0.05}},
                "reason": {"type": "choice", "choice": "ongoing_thread", "confidence": 0.90, "probabilities": {"addressed_request": 0.02, "addressed_question": 0.02, "ongoing_thread": 0.90, "open_group_topic": 0.01, "social_signal": 0.01, "other_recipient": 0.02, "boundary_or_sensitive": 0.01, "low_value_chatter": 0.01}},
            }
        return {
            "join": {"type": "noul", "noul": 0.45},
            "action": {"type": "choice", "choice": "ignore", "confidence": 0.85, "probabilities": {"ignore": 0.85, "acknowledge": 0.04, "clarify": 0.03, "reply": 0.05, "close": 0.03}},
            "state": {"type": "choice", "choice": "observing", "confidence": 0.85, "probabilities": {"observing": 0.85, "casual": 0.03, "focused": 0.03, "supportive": 0.03, "playful": 0.03, "disengaging": 0.03}},
            "length": {"type": "choice", "choice": "brief", "confidence": 0.85, "probabilities": {"brief": 0.85, "normal": 0.10, "detailed": 0.05}},
            "reason": {"type": "choice", "choice": "other_recipient", "confidence": 0.85, "probabilities": {"addressed_request": 0.02, "addressed_question": 0.02, "ongoing_thread": 0.02, "open_group_topic": 0.02, "social_signal": 0.02, "other_recipient": 0.85, "boundary_or_sensitive": 0.02, "low_value_chatter": 0.03}},
        }

    scheduler.decider.bind_jev_evaluator(mock_jev)

    async def _run() -> None:
        try:
            save_full_core_config(scheduler, {"console_show_message_content": True})
            # 1. Bob posts message; Alice quotes Bob -> ignored (boundary quote turn, MUST be captured!)
            await scheduler.ingest_message(
                umo="qq:GroupMessage:200", group_id="200", user_id="u_bob", sender_name="Bob",
                text="尖塔二代挺好玩", msg_id="m_bob", bot_id="bot1", immediate=True,
            )
            await scheduler.ingest_message(
                umo="qq:GroupMessage:200", group_id="200", user_id="u_alice", sender_name="Alice",
                text="你玩的哪个角色？", msg_id="m_alice", reply_to_id="m_bob", bot_id="bot1", immediate=True,
            )

            # Evict live session completely from memory -> replay MUST STILL hydrate from SQLite snapshot!
            scheduler._sessions.pop("qq:GroupMessage:200", None)

            st_list, listed = await web_host.dispatch_http("GET", "/api/dynamics/core/decision-snapshots", query={"umo": "qq:GroupMessage:200"})
            assert st_list == 200 and listed["total"] >= 1
            snap = next(it for it in listed["items"] if it["msg_id"] == "m_alice")
            did = snap["decision_id"]
            assert snap["trigger_text"] == "你玩的哪个角色？"
            assert snap["reply_to_sender_id"] == "u_bob"
            assert snap["reply_to_text"] == "尖塔二代挺好玩"
            assert len(snap["history_window"]) >= 1

            # Single-snapshot GET
            st_one, one = await web_host.dispatch_http("GET", "/api/dynamics/core/decision-snapshot", query={"decision_id": did})
            assert st_one == 200 and one["snapshot"]["decision_id"] == did

            # Counterfactual replay: baseline ignores (quoting Bob), draft overrides explicit_reply_to_bot=True -> replies!
            rep = await run_turn_replay(
                scheduler,
                {"decision_id": did, "override_explicit_reply_to_bot": True},
            )
            assert rep["snapshot"]["decision_id"] == did
            assert rep["input"]["text"] == "你玩的哪个角色？"
            assert rep["current"]["decision"]["should_reply"] is False
            assert rep["draft"]["decision"]["should_reply"] is True
            assert rep["changed"] is True
            assert rep["counterfactual_overrides"]["override_explicit_reply_to_bot"] is True

            # Label endpoint + Export endpoint
            st_lbl, lbl_res = await web_host.dispatch_http(
                "POST",
                "/api/dynamics/core/decision-snapshots/label",
                body={"decision_id": did, "label": "good_silence", "label_note": "确实在问Bob"},
            )
            assert st_lbl == 200 and lbl_res["ok"] is True
            assert lbl_res["snapshot"]["label"] == "good_silence"
            assert lbl_res["snapshot"]["labeled_at"] is not None

            st_exp, exp_res = await web_host.dispatch_http(
                "GET", "/api/dynamics/core/decision-snapshots/export", query={"labeled_only": "true"}
            )
            assert st_exp == 200 and exp_res["total"] == 1
            assert exp_res["items"][0]["label"] == "good_silence"
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(_run())


def test_feedback_loop_rhythm_and_decision_slimming_and_call_type(tmp_path: Path) -> None:
    """Milestone 2.6: RoomBudgetTracker consumes timing_miss_rate/[SKIP]/barge-ins; LLM decider records call_type='decision'."""
    tracker = RoomBudgetTracker()
    now = time.time()
    j0, _, ctx0 = tracker.compute_homeostatic_adjustment("u:1", now=now)
    assert j0 == 0.0 and ctx0["ambient_skips_recent"] == 0

    tracker.record_ambient_skip("u:1", now=now)
    tracker.record_ambient_skip("u:1", now=now)
    tracker.record_barge_in("u:1", now=now)
    tracker.record_barge_in("u:1", now=now)
    j1, c1, ctx1 = tracker.compute_homeostatic_adjustment("u:1", timing_miss_rate=0.55, now=now + 1.0)
    assert 0.05 < j1 <= 0.20
    assert 0.0 < c1 <= 0.10
    assert ctx1["timing_miss_rate"] == 0.55
    assert ctx1["ambient_skips_recent"] == 2
    assert ctx1["barge_ins_recent"] == 2

    # Reversible after rolling window expires
    j2, _, ctx2 = tracker.compute_homeostatic_adjustment("u:1", timing_miss_rate=0.05, now=now + 2000.0)
    assert j2 <= 0.0 and ctx2["ambient_skips_recent"] == 0 and ctx2["barge_ins_recent"] == 0

    # Slimmed decision state includes quote & mentions & extra signals cleanly
    inp = DecisionInput(
        umo="u:1", group_id="1", user_id="u_a", sender_name="Alice", text="这局怎么打", msg_id="m1",
        persona_id="mika", vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(mpm=4.2),
        routing=RoutingResult(open_group := "open", 0.5),
        recent_history=[{"id": "h1", "user_id": "u_b", "sender_name": "Bob", "text": "刚才那把惜败", "timestamp": 12345.0}],
        metadata={"reply_to_sender_id": "u_b", "reply_to_sender_name": "Bob", "reply_to_text": "刚才那把惜败", "mentioned_ids": ["u_b"]},
        extra={"timing_miss_rate": 0.4, "steam_playing": {"games": ["CS2"]}},
    )
    assert open_group == "open"
    state = build_decision_state(inp)
    assert state["conversation"]["quote"]["to_id"] == "u_b"
    assert state["conversation"]["mentions"] == ["u_b"]
    assert "steam_playing" in state["persona_context"]
    assert len(json.dumps(state, ensure_ascii=False)) < 1500

    # LLM decider records call_type="decision"
    reset_hub()
    store = CoreSessionStore(tmp_path / "tok.db")
    store.init()
    token_store = TokenUsageStore(store)
    handle = register_extension("chat_dynamics", "2.0.0", official=True)
    handle.hub.llm.set_usage_listener(token_store.record)

    async def fake_llm(_prompt: str, **_kw: Any) -> str:
        return json.dumps({
            "answers": {
                "join": {"type": "noul", "noul": 0.2},
                "action": {"type": "choice", "choice": "ignore", "confidence": 0.9, "probabilities": {"ignore": 0.9, "acknowledge": 0.02, "clarify": 0.02, "reply": 0.04, "close": 0.02}},
                "state": {"type": "choice", "choice": "observing", "confidence": 0.9, "probabilities": {"observing": 0.9, "casual": 0.02, "focused": 0.02, "supportive": 0.02, "playful": 0.02, "disengaging": 0.02}},
                "length": {"type": "choice", "choice": "brief", "confidence": 0.9, "probabilities": {"brief": 0.9, "normal": 0.05, "detailed": 0.05}},
                "reason": {"type": "choice", "choice": "low_value_chatter", "confidence": 0.9, "probabilities": {"addressed_request": 0.02, "addressed_question": 0.02, "ongoing_thread": 0.02, "open_group_topic": 0.01, "social_signal": 0.01, "other_recipient": 0.01, "boundary_or_sensitive": 0.01, "low_value_chatter": 0.9}},
            }
        })

    handle.hub.llm.bind_chat(fake_llm)
    sched = CoreDialogueScheduler(handle=handle, config=CoreConfig(participation_backend="llm"), store=store)
    sched.decider.configure(backend="llm", semantic_completion_enabled=False)

    observed_call_types: list[str] = []

    async def _run_dec() -> None:
        try:
            peer = await sched.decider.decide(inp)
            assert peer.reason == "other_recipient" and not token_store.query_stats(range_key="24h")["by_model"]
            inp.metadata.clear()  # Remove the peer anchors to exercise the ordinary LLM accounting path.
            dec = await sched.decider.decide(inp)
            assert dec.action == "ignore"
            stats = token_store.query_stats(range_key="24h")
            observed_call_types.extend(str(item["call_type"]) for item in stats.get("by_model", []))
        finally:
            await sched.close()
            store.close()

    asyncio.run(_run_dec())
    assert "decision" in observed_call_types and "chat" not in observed_call_types


def test_host_adapter_placements_private_provider_failure_usage_and_ssrf(tmp_path: Path) -> None:
    """Milestone 2.7: placement hints, private_reply_provider_id, failed tool_loop_agent telemetry, SSRF guard."""
    # 1. Placement hints
    ctx_sys = ReplyContext(
        umo="g:1", group_id="1", persona_id="p1", trigger_text="hi",
        system_blocks=["[world_card]\nCard body", "[worldbook]\nLore body"],
        extra={"world_card_placement": "extra", "worldbook_placement": "system"},
    )
    sys_p, usr_p = build_reply_inputs(ctx_sys)
    assert "[worldbook]" in sys_p and "[world_card]" not in sys_p
    assert "[world_card]" in usr_p and "[worldbook]" not in usr_p

    # 2. Failed non-timeout tool_loop_agent records ok=False usage before fallback
    hub = DynamicsHub()
    recorded: list[Any] = []
    hub.llm.set_usage_listener(lambda rec: recorded.append(rec))

    async def fake_llm_chat(_prompt: str, **_kw: Any) -> str:
        return "fallback ok"

    hub.llm.bind_chat(fake_llm_chat)

    class FailingAgentCtx:
        async def tool_loop_agent(self, **_kw: Any) -> Any:
            raise RuntimeError("tool schema invalid")

    ctx_fail = ReplyContext(umo="g:1", group_id="1", persona_id="p1", trigger_text="test")
    out = asyncio.run(generate_host_reply(FailingAgentCtx(), hub.llm, ctx_fail, configured_provider_id="p_main"))
    assert out == "fallback ok"
    assert any((not r.ok) and "tool_loop_agent" in r.error for r in recorded)

    # 3. private_reply_provider_id resolution
    reset_hub()
    store = CoreSessionStore(tmp_path / "priv.db")
    store.init()
    handle = register_extension("chat_dynamics", "2.0.0", official=True)
    sched = CoreDialogueScheduler(handle=handle, config=CoreConfig(reply_provider="group_p"), store=store)
    save_full_core_config(sched, {"private_reply_provider_id": "priv_p"})
    assert sched.resolve_reply_provider_id(is_private=True) == "priv_p"
    assert sched.resolve_reply_provider_id(is_private=False) == "group_p"
    save_full_core_config(sched, {"private_reply_provider_id": ""})
    assert sched.resolve_reply_provider_id(is_private=True) == "group_p"
    asyncio.run(sched.close())
    store.close()

    # 4. SSRF URL validation in image_store
    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1/img.png",
        "http://localhost:8080/a.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/secret.jpg",
        "http://[::1]/a.png",
        "https://user:pass@example.com/a.png",
    ):
        with pytest.raises(ValueError):
            validate_remote_image_url(bad, resolve_dns=False)
    assert validate_remote_image_url("https://cdn.example.com/cat.png", resolve_dns=False) == "https://cdn.example.com/cat.png"


def test_commands_catalog_and_prompt_xray_tag_meta(tmp_path: Path) -> None:
    """Milestone 2.8: Commands/tools include game_wiki, inspect_recent_images, 5 steam_* tools; X-ray recognizes new tags."""
    reset_hub()
    store = CoreSessionStore(tmp_path / "xray.db")
    store.init()
    core_h = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
    register_extension("steam_monitor", "2.1.0", title="Steam", official=True)
    register_extension("game_wiki", "2.0.0", title="Game Wiki", official=True)

    cat = build_commands_catalog(core_h.hub)
    cmd_names = {c["command"] for c in cat["commands"]}
    tool_names = {t["name"] for t in cat["llm_tools"]}
    assert "/wiki" in cmd_names
    for expected in (
        "inspect_recent_images",
        "wiki_list_sources", "wiki_search", "wiki_get_page",
        "steam_search_games", "steam_get_game_details", "steam_get_game_news",
        "steam_get_player_library", "steam_find_common_games",
    ):
        assert expected in tool_names

    # Prompt X-Ray recognizes all 10 newly added tags without falling back to "extension"
    new_tags = (
        "member_impression", "expression_feedback", "world_now", "world_cues", "world_card",
        "world_horizons", "visual_stickers", "steam_playing", "dynamics_style", "followup_cue",
    )

    def _inject_all(ctx: ReplyContext) -> ReplyContext:
        for t in new_tags:
            ctx.add_block(t, f"sample content for {t}")
        return ctx

    core_h.use("before_reply_context", _inject_all)
    sched = CoreDialogueScheduler(handle=core_h, config=CoreConfig(), store=store)
    res = asyncio.run(run_peek_context(sched, {"umo": "qq:GroupMessage:999"}))
    asyncio.run(sched.close())
    store.close()
    by_tag = {b["tag"]: b for b in res["blocks"]}
    for t in new_tags:
        assert t in by_tag
        assert by_tag[t]["source"] != "extension"
        assert by_tag[t]["title"] != t
