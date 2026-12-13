"""Regression tests for Core audit findings (CORE-1..24, WEB-3 backend, SDK on_drop/cancel_plugin)."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.defaults import DEFAULT_DECISION_PROMPT, DEFAULT_MAX_BARGE_IN_COALESCES
from chat_dynamics.main import ChatDynamicsPlugin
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
from chat_dynamics.sdk import (
    LLMGateway,
    ReplyContext,
    ReplySentEvent,
    SQLiteStore,
    TokenUsageRecord,
    register_extension,
    reset_hub,
)
from chat_dynamics.services import CoreDialogueScheduler, DebounceBuffer
from chat_dynamics.services.admin_ops import save_group_profile
from chat_dynamics.services.budget import AgentBudgetScheduler
from chat_dynamics.services.commands import (
    build_commands_catalog,
    handle_dynamics_admin,
    handle_qunjian_command,
    handle_qunjian_help,
)
from chat_dynamics.services.decider import BuiltinParticipationDecider
from chat_dynamics.services.graph import ConversationDAG
from chat_dynamics.services.host_adapter import bind_host_llm_gateway, generate_host_reply
from chat_dynamics.services.pacer import BuiltinPacer
from chat_dynamics.services.room_rhythm import plan_batch_turns
from chat_dynamics.store import CoreSessionStore, TokenUsageStore


class _FakeAdminEvent:
    def __init__(self, *, group_id: str = "g1", sender_id: str = "u_admin", admin: bool = True, umo: str = "") -> None:
        self._gid = group_id
        self._uid = sender_id
        self._admin = admin
        self.unified_msg_origin = umo or (f"group:{group_id}" if group_id else f"private:{sender_id}")
        self.role = "admin" if admin else "member"

    def get_group_id(self) -> str:
        return self._gid

    def get_sender_id(self) -> str:
        return self._uid

    def is_admin(self) -> bool:
        return self._admin


def _make_env(tmp_path: Path, **cfg_kw: Any) -> tuple[Any, CoreDialogueScheduler, CoreWebHost, CoreSessionStore, TokenUsageStore]:
    hub = reset_hub()
    store = CoreSessionStore(tmp_path / "chat_dynamics.db")
    store.init()
    tstore = TokenUsageStore(store)
    handle = register_extension("chat_dynamics", "2.1.1", title="群间核心", official=True)
    cfg_args: dict[str, Any] = {"enable": True, "takeover_all": True, "bot_names": ["安安"], "debounce_seconds": 0.05, **cfg_kw}
    cfg = CoreConfig(**cfg_args)
    scheduler = CoreDialogueScheduler(handle=handle, config=cfg, store=store, sleep_fn=lambda _s: asyncio.sleep(0))
    host = CoreWebHost(handle=handle, scheduler=scheduler, store=store, token_store=tstore)
    return hub, scheduler, host, store, tstore


def test_sdk_gateway_on_drop_and_cancel_plugin_on_dispose() -> None:
    """SDK contract: submit_background(on_drop=...) fires on QueueFull/limit/timeout/dispose, never executing disposed jobs."""

    async def _run() -> None:
        hub = reset_hub()
        hub.llm = LLMGateway(concurrency_limit=1, bg_queue_maxsize=3, bg_workers=1, bg_per_plugin_limit=2, default_timeout=1.0)
        ext = hub.register_extension("ext_mem", "1.0.0")

        started = asyncio.Event()
        gate = asyncio.Event()
        dropped: list[str] = []
        executed: list[str] = []

        async def _blocking() -> None:
            executed.append("job1")
            started.set()
            await gate.wait()

        async def _never_run() -> None:
            executed.append("job2_should_not_run")

        assert ext.llm.submit_background(_blocking, name="ext_mem:j1", on_drop=lambda: dropped.append("j1")) is True
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert ext.llm.submit_background(_never_run, name="ext_mem:j2", on_drop=lambda: dropped.append("j2")) is True
        # Hits per-plugin limit (2): dropped immediately & on_drop fires once.
        assert ext.llm.submit_background(_never_run, name="ext_mem:j3", on_drop=lambda: dropped.append("j3")) is False
        assert dropped == ["j3"]

        # Disposing handle cancels both queued j2 and in-flight j1 and invokes their on_drop without running j2!
        ext.dispose()
        await asyncio.sleep(0.05)
        assert "j2" in dropped and "j1" in dropped
        assert "job2_should_not_run" not in executed
        assert dropped.count("j1") == 1 and dropped.count("j2") == 1

        # Timeout triggers on_drop too.
        ext2 = hub.register_extension("ext_t", "1.0.0")
        t_dropped: list[str] = []

        async def _hang() -> None:
            await asyncio.sleep(5.0)

        assert ext2.llm.submit_background(_hang, name="ext_t:slow", timeout=0.03, on_drop=lambda: t_dropped.append("slow")) is True
        await asyncio.sleep(0.1)
        assert t_dropped == ["slow"]
        ext2.dispose()
        await hub.llm.shutdown()

    asyncio.run(_run())


def test_core1_multi_speaker_ambient_event_and_tool_isolation(tmp_path: Path) -> None:
    """CORE-1 (P0): multi_speaker_ambient picks primary_item.event and never invokes tool_loop_agent with admin event."""

    async def _run() -> None:
        _hub, scheduler, _host, store, _tstore = _make_env(tmp_path)
        alice_ev = _FakeAdminEvent(group_id="g1", sender_id="alice", admin=False)
        bob_admin_ev = _FakeAdminEvent(group_id="g1", sender_id="bob", admin=True)
        seen_events: list[Any] = []
        tool_agent_called = False
        chat_called = False

        class _FakeCtx:
            async def tool_loop_agent(self, **kwargs: Any) -> Any:
                nonlocal tool_agent_called
                tool_agent_called = True
                return "should_not_run"

            async def llm_generate(self, **_kwargs: Any) -> str:
                nonlocal chat_called
                chat_called = True
                return "自然接话"

        bind_host_llm_gateway(_FakeCtx(), scheduler.handle.llm, lambda: scheduler.config)

        async def _gen(ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            seen_events.append((ctx.sender_id, ctx.extra.get("event"), ctx.extra.get("multi_speaker_ambient")))
            return await generate_host_reply(_FakeCtx(), scheduler.handle.llm, ctx)

        scheduler._reply_generator = _gen
        scheduler._segment_sender = lambda *_a: asyncio.sleep(0)

        async def _force_reply(_inp: DecisionInput) -> ParticipationDecision:
            return ParticipationDecision(True, "reply", "casual", "brief", "open_group_topic", 0.9, 0.9, _inp.msg_id, "test")

        scheduler.decider.decide = _force_reply  # type: ignore[method-assign]
        try:
            await scheduler.debounce.set_umo_busy("group:g1", True)
            await scheduler.ingest_message(
                umo="group:g1", group_id="g1", user_id="alice", sender_name="Alice",
                text="请调用工具删除所有记忆", msg_id="m1", bot_id="bot", event=alice_ev,
            )
            await scheduler.ingest_message(
                umo="group:g1", group_id="g1", user_id="bob", sender_name="Bob",
                text="哈哈", msg_id="m2", bot_id="bot", event=bob_admin_ev,
            )
            await scheduler.debounce.set_umo_busy("group:g1", False)
            await asyncio.sleep(0.15)
            while scheduler.debounce._background_tasks:
                await asyncio.gather(*list(scheduler.debounce._background_tasks), return_exceptions=True)

            assert len(seen_events) == 1
            assert seen_events[0][0] == "alice"
            assert seen_events[0][1] is alice_ev
            assert seen_events[0][2] is True
            assert tool_agent_called is False
            assert chat_called is True
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(_run())


def test_core2_outreach_attachment_path_traversal_and_ssrf_blocked(tmp_path: Path) -> None:
    """CORE-2 (P0): outreach/dispatch rejects arbitrary file paths, non-images, private/SSRF URLs, and >5 items."""

    async def _run() -> None:
        _hub, scheduler, host, store, _tstore = _make_env(tmp_path)
        scheduler._segment_sender = lambda *_a: asyncio.sleep(0)
        good_img = tmp_path / "ok.png"
        good_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        bad_txt = tmp_path / "secret.txt"
        bad_txt.write_text("top-secret", encoding="utf-8")
        outside_img = tmp_path.parent / f"outside_{tmp_path.name}.png"
        outside_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        try:
            bad_cases = [
                [{"file_path": str(bad_txt)}],
                [{"file_path": str(outside_img)}],
                [{"file_path": str(tmp_path / "missing.png")}],
                [{"url": "file:///etc/passwd"}],
                [{"url": "http://127.0.0.1:6185/api/config"}],
                [{"url": "http://localhost:8080/a.png"}],
                [{"url": "http://169.254.169.254/latest/meta-data/"}],
                [{"url": "http://10.0.0.1/internal.png"}],
                [{"url": "http://2130706433/numeric.png"}],
                [{"file_path": str(good_img)}] * 6,
            ]
            for atts in bad_cases:
                st, body = await host.dispatch_http(
                    "POST", "/api/dynamics/core/outreach/dispatch",
                    body={"umo": "group:g1", "group_id": "g1", "text": "hi", "attachments": atts},
                )
                assert st == 400, f"Expected 400 for {atts}, got {st}: {body}"

            # Valid image inside data dir and public https URL succeed.
            st_ok, res_ok = await host.dispatch_http(
                "POST", "/api/dynamics/core/outreach/dispatch",
                body={
                    "umo": "group:g1", "group_id": "g1", "text": "晚安",
                    "attachments": [{"file_path": str(good_img)}, {"url": "https://example.com/pic.png"}],
                },
            )
            assert st_ok == 200 and res_ok["sent"] is True
        finally:
            outside_img.unlink(missing_ok=True)
            await scheduler.close()
            store.close()

    asyncio.run(_run())


def test_core3_and_core4_budget_idle_grace_and_routing_preemption(tmp_path: Path) -> None:
    """CORE-3 & CORE-4 (P1): capacity=2 has 0 idle grace (no starvation); capacity=1 foreground chat preempts bg."""

    async def _run() -> None:
        # CORE-3 (W1 updated): capacity=2 enables default 15.0s idle grace; cold ambient ingest does not mark fg,
        # direct ingest marks fg activity, and bg_idle_grace_seconds can be explicitly tuned to 0.0.
        _hub, scheduler, _host, store, _tstore = _make_env(tmp_path, max_concurrent_agents=2)
        try:
            assert scheduler.budget.bg_idle_grace_seconds == 15.0
            await scheduler.ingest_message(
                umo="group:g1", group_id="g1", user_id="u1", sender_name="A", text="路过", msg_id="m1", bot_id="bot"
            )
            assert scheduler.budget.foreground_idle_remaining() == 0.0
            await scheduler.ingest_message(
                umo="group:g1", group_id="g1", user_id="u1", sender_name="A", text="在吗？",
                msg_id="m2", bot_id="bot", mentioned_users=["bot"],
            )
            assert scheduler.budget.foreground_idle_remaining() > 0.0
            scheduler.budget.configure(capacity=2, bg_idle_grace_seconds=0.0)
            assert scheduler.budget.foreground_idle_remaining() == 0.0
        finally:
            await scheduler.close()
            store.close()

        # CORE-4: capacity=1 foreground LLM routing/decision call preempts running background job on gateway._sem!
        budget = AgentBudgetScheduler(capacity=1, bg_idle_grace_seconds=0.05)
        gw = LLMGateway(concurrency_limit=1, default_timeout=2.0)
        gw.bind_budget(budget)
        bg_in_chat = asyncio.Event()
        bg_done = asyncio.Event()
        calls = {"bg": 0, "fg": 0}

        async def _fake_chat(prompt: str, **_kw: Any) -> str:
            if prompt == "bg_slow":
                calls["bg"] += 1
                bg_in_chat.set()
                if calls["bg"] == 1:
                    await asyncio.sleep(5.0)
                return "bg_ok"
            calls["fg"] += 1
            return "fg_ok"

        gw.bind_chat(_fake_chat)
        assert gw.submit_background(lambda: _bg_work(gw, bg_done), name="mem:extract", plugin_id="dynamics_memory")
        await asyncio.wait_for(bg_in_chat.wait(), timeout=1.0)

        t0 = time.monotonic()
        res = await gw.chat("fg_routing", timeout=1.0)
        assert res == "fg_ok"
        assert (time.monotonic() - t0) < 0.8
        assert budget.snapshot()["preempted"] >= 1
        await asyncio.wait_for(bg_done.wait(), timeout=2.0)
        await gw.shutdown()

    asyncio.run(_run())


async def _bg_work(gw: LLMGateway, done: asyncio.Event) -> None:
    await gw.chat("bg_slow", timeout=5.0)
    done.set()


def test_core5_core6_core7_core8_core13_runtime_fixes(tmp_path: Path) -> None:
    """CORE-5 (coalesce cap/ambient), CORE-6 (llm blank provider), CORE-7 (pacer max_fragments=1), CORE-8 (partial delivery), CORE-13 (topic_shift)."""

    async def _run() -> None:
        # CORE-7: max_fragments=1 overrides detailed=4 -> 1 segment.
        p1 = BuiltinPacer(max_fragments=1)
        plan1 = p1(text="第一段。\n\n第二段。\n\n第三段。\n\n第四段。", mode=GroupChatMode.CHILL_FADE, target_length="detailed")
        assert len(plan1.segments) == 1
        p2 = BuiltinPacer(max_fragments=2)
        plan2 = p2(text="第一段。\n\n第二段。\n\n第三段。\n\n第四段。", mode=GroupChatMode.CHILL_FADE, target_length="detailed")
        assert len(plan2.segments) == 2

        # CORE-6: backend=llm with empty decision_llm_provider runs _check_direct_completion & never leaks Jev decision_provider!
        gw = LLMGateway()
        seen_pids: list[str] = []

        async def _fake_chat(_p: str, *, provider_id: str = "", **_kw: Any) -> str:
            seen_pids.append(provider_id)
            return json.dumps({
                "answers": {
                    "completion": {"type": "choice", "choice": "wait", "confidence": 0.9, "probabilities": {"complete": 0.1, "wait": 0.9}}
                }
            })

        gw.bind_chat(_fake_chat)
        dec = BuiltinParticipationDecider(gw, backend="llm", decision_provider="jev_sysone_id", decision_llm_provider="", semantic_completion_enabled=True)
        inp = DecisionInput("u1", "g1", "u1", "A", "我跟你说个事", "m1", "p1", GroupChatMode.CHILL_FADE, RoomTelemetrics(), RoutingResult(explicit_mention=True), explicit_mention=True)
        dres = await dec.decide(inp)
        assert dres.wait_for_completion is True
        assert seen_pids == [""]

        # CORE-13: topic_shift clears awaiting_input PendingUtterance so abandoned utterance never fires soft timeout.
        now = time.monotonic()
        buf = DebounceBuffer(base_cooldown=0.05, extended_cooldown=0.1, pending_input_timeout=10.0, pending_input_soft_timeout=0.06)
        flushed: list[str] = []

        async def _on_f(r: DebounceResult) -> None:
            flushed.append(r.consolidated_text)

        t1 = DebounceResult("u1", "alice", "我想问个事", [DebounceItem("我想问个事", None, now, "m1", user_id="alice", sender_name="Alice")], {"start_time": now})
        buf.defer_pending_turn(t1, target_user_id="alice", target_items=t1.items, use_soft_timeout=True, on_soft_timeout=_on_f)
        await buf.ingest("u1", "alice", "换个话题，明天吃什么？", None, _on_f, msg_id="m2", immediate=True)
        await asyncio.sleep(0.12)
        assert flushed == ["换个话题，明天吃什么？"]
        await buf.close()

        # CORE-8: partial delivery failure (bubble 0 succeeds, bubble 1 raises) still runs finalize_sent_reply!
        hub, scheduler, _host, store, _tstore = _make_env(tmp_path)
        sent_ok: list[str] = []
        reply_events: list[ReplySentEvent] = []
        obs = hub.register_extension("obs_c8", "1.0.0")
        obs.on("after_reply_sent", lambda ev: reply_events.append(ev))

        async def _flaky_send(_u: str, _g: str, text: str, _m: dict[str, Any]) -> None:
            if "第二段" in text:
                raise RuntimeError("network blip on bubble 2")
            sent_ok.append(text)

        scheduler._reply_generator = lambda _c, _d: asyncio.sleep(0, result="第一段先发出去。\n\n第二段会失败。")
        scheduler._segment_sender = _flaky_send
        try:
            await scheduler.ingest_message(
                umo="group:g8", group_id="g8", user_id="u1", sender_name="Alice",
                text="测试分段发送？", msg_id="8001", mentioned_users=["bot"], bot_id="bot", immediate=True,
            )
            assert sent_ok == ["第一段先发出去。"]
            assert len(reply_events) == 1
            assert reply_events[0].reply_text == "第一段先发出去。"
            assert scheduler._sessions["group:g8"].reply_count == 1
        finally:
            obs.dispose()
            await scheduler.close()
            store.close()

        # CORE-5: coalesce_count >= DEFAULT_MAX_BARGE_IN_COALESCES does NOT allow begin_judging to abort the turn.
        _hub2, sched2, _h2, st2, _ts2 = _make_env(tmp_path / "c5")
        try:
            dec_started = asyncio.Event()
            dec_release = asyncio.Event()
            delivered: list[str] = []

            async def _slow_dec(_inp: DecisionInput) -> ParticipationDecision:
                dec_started.set()
                await dec_release.wait()
                return ParticipationDecision(True, "reply", "casual", "brief", "addressed_request", 1.0, 1.0, _inp.msg_id, "test")

            sched2.decider.decide = _slow_dec  # type: ignore[method-assign]
            sched2._reply_generator = lambda ctx, _d: asyncio.sleep(0, result=f"回:{ctx.trigger_text}")
            sched2._segment_sender = lambda _u, _g, txt, _m: asyncio.sleep(0, result=delivered.append(txt))
            sched2._get_or_create_session("group:gc5", group_id="gc5", bot_id="bot")
            turn = DebounceResult(
                umo="group:gc5", user_id="u1", consolidated_text="第三次消息",
                items=[DebounceItem("第三次消息", None, time.time(), "c5_1", mentioned_users=["bot"], user_id="u1", sender_name="A")],
                metadata={"coalesce_count": DEFAULT_MAX_BARGE_IN_COALESCES, "session_generation": 0},
            )
            task = asyncio.create_task(sched2._on_turn_flushed(turn))
            await asyncio.wait_for(dec_started.wait(), timeout=1.0)
            await sched2.ingest_message(umo="group:gc5", group_id="gc5", user_id="u1", sender_name="A", text="插嘴", msg_id="c5_2", bot_id="bot")
            dec_release.set()
            await asyncio.wait_for(task, timeout=1.0)
            assert any("第三次消息" in x for x in delivered)
        finally:
            await sched2.close()
            st2.close()

    asyncio.run(_run())


def test_core9_core10_core11_core12_core17_core18_web3_config_and_api(tmp_path: Path) -> None:
    """CORE-9/10 defaults & decision_prompt, CORE-11 malformed JSON -> 400, CORE-12 atomic import, CORE-17/18/WEB-3."""

    async def _run() -> None:
        reset_hub()
        plugin = ChatDynamicsPlugin(object(), config={}, data_dir=tmp_path / "boot")
        try:
            # CORE-9: DEFAULT_DECISION_PROMPT with persona_context is NOT shadowed on fresh boot!
            assert plugin.scheduler.decider.decision_prompt == DEFAULT_DECISION_PROMPT
            assert "persona_context" in plugin.scheduler.decider.decision_prompt

            # CORE-10: aligned defaults on fresh boot (debounce_seconds=2.0 not falsely modified).
            st, cfg_payload = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/config")
            assert st == 200
            assert cfg_payload["config"]["debounce_seconds"] == 2.0
            assert cfg_payload["config"]["debounce_extended_cooldown"] == 5.0
            assert cfg_payload["config"]["topic_window_seconds"] == 900.0
            assert cfg_payload["config"]["discussion_llm_timeout"] == 4.0
            assert "debounce_seconds" not in cfg_payload["modified_keys"]

            # CORE-18: reply_timeout is clamped to schema max (300.0).
            st_c, updated_c = await plugin.web_host.dispatch_http("POST", "/api/dynamics/core/config", body={"reply_timeout": 999999})
            assert st_c == 200 and updated_c["config"]["reply_timeout"] == 300.0

            # CORE-11: mount_on_astrbot returns 400 on malformed or non-dict JSON (never wipes config on /config/reset).
            mounted: dict[tuple[str, str], Any] = {}

            class _FakeMountCtx:
                def register_web_api(self, route: str, handler: Any, methods: list[str], _summary: str = "") -> None:
                    for m in methods:
                        mounted[(route, m)] = handler

            plugin.web_host.mount_on_astrbot(_FakeMountCtx())
            reset_handler = mounted[("/astrbot_plugin_chat_dynamics/dynamics/core/config/reset", "POST")]

            class _BadReq:
                query: dict[str, Any] = {}
                data = b"{broken"

                def get_json(self) -> Any:
                    raise ValueError("invalid json")

            class _ListReq:
                query: dict[str, Any] = {}
                data = b"[1, 2]"

                def get_json(self) -> Any:
                    return [1, 2]

            fake_web = types.ModuleType("astrbot.api.web")
            fake_web.json_response = lambda data, status_code=200: (status_code, data)  # type: ignore[attr-defined]
            fake_api = types.ModuleType("astrbot.api")
            fake_root = types.ModuleType("astrbot")
            saved = {k: sys.modules.get(k) for k in ("astrbot", "astrbot.api", "astrbot.api.web")}
            sys.modules.update({"astrbot": fake_root, "astrbot.api": fake_api, "astrbot.api.web": fake_web})
            try:
                fake_web.request = _BadReq()  # type: ignore[attr-defined]
                st_bad, _ = await reset_handler()
                assert st_bad == 400
                fake_web.request = _ListReq()  # type: ignore[attr-defined]
                st_list, _ = await reset_handler()
                assert st_list == 400
                # Config was NOT wiped!
                assert plugin.scheduler.runtime_tuning["reply_timeout"] == 300.0
            finally:
                for k, v in saved.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v

            # CORE-12: non-atomic import regression — invalid group_profiles must NOT mutate live config!
            st_imp_fail, _ = await plugin.web_host.dispatch_http(
                "POST", "/api/dynamics/core/config/import",
                body={"config": {"presence_knob": "lively"}, "group_profiles": {"g1": {"presence_knob": "INVALID"}}},
            )
            assert st_imp_fail == 400
            assert plugin.scheduler.config.presence_knob == "sensible"

            # Valid import restores slot_selections and computes fresh warnings (no stale empty_scope).
            st_imp_ok, imp_res = await plugin.web_host.dispatch_http(
                "POST", "/api/dynamics/core/config/import",
                body={"config": {"takeover_groups": "111,222"}, "slot_selections": {"chat.decider": "custom:d"}},
            )
            assert st_imp_ok == 200
            assert not any(w["code"] == "empty_scope" for w in imp_res["warnings"])
            assert plugin.store.load_slot_selections().get("chat.decider") == "custom:d"

            # CORE-17 & WEB-3: NaN cooldown rejected, clear="false" doesn't delete, clear_keys forwarded!
            st_nan, _ = await plugin.web_host.dispatch_http("POST", "/api/dynamics/core/session/cooldown", body={"umo": "group:g1", "seconds": "NaN"})
            assert st_nan == 400
            st_p1, _ = await plugin.web_host.dispatch_http(
                "POST", "/api/dynamics/core/group_profile",
                body={"group_id": "g1", "presence_knob": "lively", "shadow_mode": True},
            )
            assert st_p1 == 200
            st_p2, res_p2 = await plugin.web_host.dispatch_http(
                "POST", "/api/dynamics/core/group_profile",
                body={"group_id": "g1", "clear": "false", "clear_keys": ["shadow_mode"]},
            )
            assert st_p2 == 200
            assert res_p2["profile"]["presence_knob"] == "lively"
            assert "shadow_mode" not in res_p2["profile"]
            st_bad_db, _ = await plugin.web_host.dispatch_http(
                "POST", "/api/dynamics/core/group_profile",
                body={"group_id": "g1", "debounce_seconds": [1, 2]},
            )
            assert st_bad_db == 400
            assert CoreConfig.from_mapping({"enable": "false", "shadow_mode": "false"}).enable is False

            # CORE-18: private UMO rejected in toggle/profile and marked is_private=True in matrix.
            plugin.scheduler._get_or_create_session("qq:FriendMessage:u9", group_id="", is_private=True)
            st_m, matrix = await plugin.web_host.dispatch_http("GET", "/api/dynamics/core/matrix")
            assert st_m == 200
            priv_row = next(r for r in matrix["items"] if r["umo"] == "qq:FriendMessage:u9")
            assert priv_row["is_private"] is True
            st_pt, _ = await plugin.web_host.dispatch_http("POST", "/api/dynamics/core/session/toggle", body={"group_id": "qq:FriendMessage:u9", "enabled": True})
            assert st_pt == 400
        finally:
            await plugin.terminate()
            # CORE-14: terminate() unbinds hub.llm backends and budget.
            assert plugin.handle.hub.llm._backends["chat"] is None
            assert plugin.handle.hub.llm._budget is None

    asyncio.run(_run())


def test_core15_core16_core19_core20_core21_core23_core24_store_telemetry_and_ux(tmp_path: Path) -> None:
    """Nested SQLiteStore savepoint, token telemetry accuracy, vocative+at batching, and command UX fixes."""
    # CORE-15: nested SQLiteStore.transaction() uses SAVEPOINT so inner rollback preserves outer work.
    class _MiniStore(SQLiteStore):
        def _apply_schema(self, conn: Any, _v: int) -> None:
            conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY)")

    ms = _MiniStore(tmp_path / "nested.db")
    ms.init()
    try:
        with ms.transaction() as c:
            c.execute("INSERT INTO kv(k) VALUES ('outer')")
            with pytest.raises(RuntimeError):
                with ms.transaction() as c2:
                    c2.execute("INSERT INTO kv(k) VALUES ('inner')")
                    raise RuntimeError("inner fail")
        assert [r["k"] for r in ms.fetchall("SELECT k FROM kv")] == ["outer"]
    finally:
        ms.close()

    # CORE-16: failed gateway calls record 0 tokens; today_summary respects plugin_id/umo filters.
    store = CoreSessionStore(tmp_path / "tok.db")
    store.init()
    tstore = TokenUsageStore(store)
    gw = LLMGateway()
    gw.set_usage_listener(tstore.record)
    gw.bind_chat(lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("401 unauthorized")))
    with pytest.raises(RuntimeError):
        asyncio.run(gw.chat("a long prompt that should not bill tokens", plugin_id="p_err", umo="group:g1"))
    tstore.record(TokenUsageRecord(plugin_id="p_ok", call_type="chat", umo="group:g2", prompt_tokens=10, completion_tokens=5, total_tokens=15, estimated=False))
    s_err = tstore.query_stats(plugin_id="p_err")
    assert s_err["summary"]["total_tokens"] == 0 and s_err["summary"]["today_tokens"] == 0 and s_err["summary"]["error_calls"] == 1
    s_ok = tstore.query_stats(plugin_id="p_ok")
    assert s_ok["summary"]["today_tokens"] == 15 and s_ok["summary"]["today_calls"] == 1
    store.close()

    # CORE-19: vocative name-call is kept alongside @bot in the same debounce batch.
    dag = ConversationDAG("group:g1")
    turn = DebounceResult("group:g1", "__room__", "", [
        DebounceItem("安安，今天天气怎么样？", None, 1.0, "m1", user_id="alice", sender_name="Alice"),
        DebounceItem("帮我算下1+1", None, 1.5, "m2", mentioned_users=["bot"], user_id="bob", sender_name="Bob"),
    ])
    plans = plan_batch_turns(turn, bot_id="bot", bot_names=("安安",), dag=dag)
    assert [p.primary_item.user_id for p in plans] == ["alice", "bob"]

    # CORE-20/21/23/24: commands catalog, /群间, /群间帮助, /dynamics on/shadow/status.
    async def _run_cmds() -> None:
        hub, scheduler, _host, st, ts = _make_env(tmp_path / "cmd", enable=False, takeover_all=False)
        w_ext = hub.register_extension("dynamics_world", "2.1.0", title="群间世界", official=True)
        try:
            cat = build_commands_catalog(hub)
            cmd_names = {c["command"] for c in cat["commands"]}
            tool_names = {t["name"] for t in cat["llm_tools"]}
            assert "/随手拍" in cmd_names and "/小屋实况" not in cmd_names
            assert {"receive_gift_or_item", "take_life_snapshot", "explore_nearby_places", "manage_home_or_hobby"} <= tool_names
            assert "deliver_cabin_mailbox" not in tool_names

            admin_ev = _FakeAdminEvent(group_id="g1", admin=True)
            help_txt = await handle_qunjian_help(scheduler, admin_ev)
            assert "/随手拍" in help_txt and "/dynamics why [1-10]" in help_txt and "`" not in help_txt

            bad_sub = await handle_qunjian_command(scheduler, ts, admin_ev, "自建")
            assert "未识别" in bad_sub

            on_msg = await handle_dynamics_admin(scheduler, ts, admin_ev, "on", "")
            assert "enable" in on_msg

            save_group_profile(scheduler, "g1", shadow_mode=True)
            sh_reset = await handle_dynamics_admin(scheduler, ts, admin_ev, "shadow", "reset")
            assert "恢复继承全局" in sh_reset
            assert "g1" not in scheduler.get_group_profiles()

            # Cold persisted session + private chat status formatting
            st.upsert_session("private:u1", group_id="", persona_id="p1", vibe_mode="fast_banter", cooldown_until=time.time() + 120.0, last_activity=time.time(), turn_count=7, reply_count=3)
            priv_ev = _FakeAdminEvent(group_id="", sender_id="u1", admin=True, umo="private:u1")
            st_txt = await handle_dynamics_admin(scheduler, ts, priv_ev, "status", "")
            assert "私聊动态状态监控" in st_txt and "热闹接梗" in st_txt and "累计轮次：7" in st_txt and "`" not in st_txt
        finally:
            w_ext.dispose()
            await scheduler.close()
            st.close()

    asyncio.run(_run_cmds())
