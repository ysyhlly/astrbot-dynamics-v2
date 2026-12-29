"""Round 2 regression tests for Core runtime, AstrBot v4.30 host integration, SDK, and tools."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import ConfigSchemaManager, ReplyContext, register_extension, reset_hub
from chat_dynamics.services.admin_ops import apply_preset, build_session_detail, build_session_graph
from chat_dynamics.services.budget import AgentBudgetScheduler, BudgetBusyError
from chat_dynamics.services.command_guard import resolve_display_text
from chat_dynamics.services.commands import build_commands_catalog
from chat_dynamics.services.console_ops import (
    build_group_matrix,
    dispatch_proactive_outreach,
    load_full_core_config,
    reset_full_core_config,
    run_turn_replay,
    save_full_core_config,
)
from chat_dynamics.services.decider import BuiltinParticipationDecider
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.host_adapter import (
    build_reply_inputs,
    extract_event_fields,
    generate_host_reply,
)


@dataclass
class _FakeLLMResponse:
    role: str = "assistant"
    completion_text: str = ""
    tools_call_name: list[str] | None = None


class _FakeToolSet:
    def __init__(self, names: tuple[str, ...]) -> None:
        self._names = set(names)

    def get_tool(self, name: str) -> Any:
        return type("T", (), {"name": name, "active": True})() if name in self._names else None


class _FakeFunctionToolManager:
    """Mirrors AstrBot v4.30 FunctionToolManager: has get_full_tool_set(), NO get_tool()."""

    def __init__(self, names: tuple[str, ...] = ("visual_generate_image",)) -> None:
        self._names = names

    def get_full_tool_set(self) -> _FakeToolSet:
        return _FakeToolSet(self._names)


def test_r2_core_01_and_02_tool_loop_agent_toolset_err_and_empty_reply(tmp_path: Path) -> None:
    """R2-CORE-01 & R2-CORE-02: pass ToolSet (not FunctionToolManager), reject role='err', never leak str(resp)."""

    async def run() -> None:
        hub = reset_hub()
        agent_calls: list[dict[str, Any]] = []
        fallback_calls: list[dict[str, Any]] = []

        class _ProvMgr:
            llm_tools = _FakeFunctionToolManager(("visual_generate_image",))

        class _StrictAstrBotCtx:
            provider_manager = _ProvMgr()

            async def tool_loop_agent(
                self,
                *,
                event: Any,
                chat_provider_id: str,
                prompt: str | None = None,
                image_urls: list[str] | None = None,
                tools: Any = None,
                system_prompt: str | None = None,
                tool_call_timeout: int = 120,
                **_kw: Any,
            ) -> _FakeLLMResponse:
                # Mirror real AstrBot context.py:338 calling tools.get_tool(...)
                if tools is not None:
                    _ = tools.get_tool("astrbot_execute_shell")
                agent_calls.append(
                    {
                        "event": event,
                        "pid": chat_provider_id,
                        "tools": tools,
                        "tool_call_timeout": tool_call_timeout,
                        "images": image_urls,
                    }
                )
                if prompt and "RETURN_ERR" in prompt:
                    return _FakeLLMResponse(role="err", completion_text="All chat models failed: BadRequestError")
                if prompt and "RETURN_EMPTY" in prompt:
                    return _FakeLLMResponse(role="assistant", completion_text="")
                return _FakeLLMResponse(role="assistant", completion_text="工具调用成功回复")

            async def llm_generate(self, **kw: Any) -> _FakeLLMResponse:
                fallback_calls.append(kw)
                return _FakeLLMResponse(role="assistant", completion_text="fallback_ok")

        ctx_host = _StrictAstrBotCtx()
        plugin = ChatDynamicsPlugin(ctx_host, config={"enable": True, "takeover_all": True}, data_dir=tmp_path)
        try:
            # 1. Valid event + FunctionToolManager -> converted to ToolSet with get_tool(), succeeds!
            rc1 = ReplyContext("qq:GroupMessage:1", "1", "p1", "画一只猫", extra={"event": object()})
            out1 = await generate_host_reply(ctx_host, hub.llm, rc1, configured_provider_id="p_chat", timeout=45.0)
            assert out1 == "工具调用成功回复"
            assert len(agent_calls) == 1
            assert isinstance(agent_calls[0]["tools"], _FakeToolSet)
            assert agent_calls[0]["tool_call_timeout"] == 45

            # 2. event=None skips tool_loop_agent cleanly without TypeError
            rc_no_ev = ReplyContext("qq:GroupMessage:1", "1", "p1", "无事件调用", extra={})
            out2 = await generate_host_reply(ctx_host, hub.llm, rc_no_ev, configured_provider_id="p_chat")
            assert out2 == "fallback_ok"
            assert len(agent_calls) == 1 and len(fallback_calls) == 1

            # 3. role="err" is NOT returned as group reply; triggers exception -> fallback
            rc_err = ReplyContext("qq:GroupMessage:1", "1", "p1", "RETURN_ERR", extra={"event": object()})
            out3 = await generate_host_reply(ctx_host, hub.llm, rc_err, configured_provider_id="p_chat")
            assert out3 == "fallback_ok"
            assert "All chat models failed" not in out3

            # 4. Empty completion_text returns "" instead of "_FakeLLMResponse(role='assistant', ...)"
            rc_empty = ReplyContext("qq:GroupMessage:1", "1", "p1", "RETURN_EMPTY", extra={"event": object()})
            out4 = await generate_host_reply(ctx_host, hub.llm, rc_empty, configured_provider_id="p_chat")
            assert out4 == ""
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_r2_core_04_image_400_retries_text_only(tmp_path: Path) -> None:
    """R2-CORE-04: GIF/image BadRequestError 400 automatically retries once without image_urls."""

    async def run() -> None:
        hub = reset_hub()
        calls: list[Any] = []

        class _ImgRejectCtx:
            async def llm_generate(self, *, image_urls=None, **_kw: Any) -> _FakeLLMResponse:
                calls.append(image_urls)
                if image_urls:
                    raise RuntimeError(
                        "BadRequestError: Error code: 400 - An image is taken as a public https URL, "
                        "or inline as a base64 data URL of a PNG, JPEG or WebP: data:image/gif;base64,..."
                    )
                return _FakeLLMResponse(role="assistant", completion_text="纯文本降级回复成功")

        ctx_host = _ImgRejectCtx()
        media = {"media_understand_reply_enabled": True, "media_privacy_strict": False}
        plugin = ChatDynamicsPlugin(ctx_host, config={"enable": True, "takeover_all": True, **media}, data_dir=tmp_path)
        try:
            rc = ReplyContext(
                "qq:GroupMessage:1", "1", "p1", "睡前故事",
                extra={"image_attachments": [{"url": "https://example.com/meme.gif"}], "_vision_tuning": media.copy()},
            )
            out = await generate_host_reply(ctx_host, hub.llm, rc, configured_provider_id="p_chat")
            assert out == "纯文本降级回复成功"
            assert calls == [["https://example.com/meme.gif"], None]
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_r2_core_03_lowered_decision_thresholds_take_effect() -> None:
    """R2-CORE-03: lowering reply_probability_threshold=55 and min_confidence=0.4 allows join=0.60, conf=0.50."""

    async def run() -> None:
        hub = reset_hub()

        async def _jev(_s: Any, _q: Any) -> dict[str, Any]:
            return {
                "join": {"type": "noul", "noul": 0.60},
                "action": {
                    "type": "choice",
                    "choice": "reply",
                    "confidence": 0.50,
                    "probabilities": {"ignore": 0.15, "acknowledge": 0.10, "clarify": 0.10, "reply": 0.50, "close": 0.15},
                },
                "state": {
                    "type": "choice",
                    "choice": "casual",
                    "confidence": 0.80,
                    "probabilities": {"observing": 0.04, "casual": 0.80, "focused": 0.04, "supportive": 0.04, "playful": 0.04, "disengaging": 0.04},
                },
                "length": {
                    "type": "choice",
                    "choice": "normal",
                    "confidence": 0.80,
                    "probabilities": {"brief": 0.10, "normal": 0.80, "detailed": 0.10},
                },
                "reason": {
                    "type": "choice",
                    "choice": "open_group_topic",
                    "confidence": 0.80,
                    "probabilities": {
                        k: (0.86 if k == "open_group_topic" else 0.02)
                        for k in (
                            "addressed_request", "addressed_question", "ongoing_thread", "open_group_topic",
                            "social_signal", "other_recipient", "boundary_or_sensitive", "low_value_chatter",
                        )
                    },
                },
            }

        dec = BuiltinParticipationDecider(
            hub.llm, backend="jev", reply_probability_threshold=55.0, min_confidence=0.40,
            jev_evaluator=_jev, calibrated_ambient_enabled=False,
        )
        inp = DecisionInput(
            umo="qq:GroupMessage:1", group_id="1", user_id="u1", sender_name="Alice",
            text="大家觉得这款解谜游戏怎么样？", msg_id="m1", persona_id="p1",
            vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(),
            routing=RoutingResult(), presence_knob="sensible",
        )
        res = await dec.decide(inp)
        assert res.should_reply is True and res.action == "reply"

        # Raising threshold above 60 rejects cleanly with reason='below_threshold'
        dec.configure(reply_probability_threshold=75.0, min_confidence=0.60)
        res_hi = await dec.decide(inp)
        assert res_hi.should_reply is False and res_hi.reason == "below_threshold"

    asyncio.run(run())


def test_r2_core_05_and_11_reply_atall_and_word_wake_prefix() -> None:
    """R2-CORE-05 & R2-CORE-11: AtAll & Reply(bot) do not fake @bot; Reply metadata routes & injects; lone word wake restored."""

    class Reply:
        def __init__(self, msg_id: str, sender_id: str, sender_nickname: str, text: str) -> None:
            self.id = msg_id
            self.sender_id = sender_id
            self.sender_nickname = sender_nickname
            self.message_str = text

    class AtAll:
        pass

    class _Ev:
        def __init__(self, msg_str: str, comps: list[Any], *, raw_str: str = "", consumed: str = "", wake: bool = True) -> None:
            self.message_str = msg_str
            self.is_at_or_wake_command = wake
            self._comps = comps
            self._extras = {"_consumed_wake_prefix": consumed} if consumed else {}
            self.message_obj = type("M", (), {"message_id": "m_99", "message_str": raw_str or msg_str, "message": comps})()

        def get_messages(self) -> list[Any]:
            return self._comps

        def get_extra(self, k: str, d: Any = None) -> Any:
            return self._extras.get(k, d)

    # 1. @全体成员 does NOT fake bot_id in mentioned_users
    ev_all = _Ev("明天停电通知", [AtAll()], wake=True)
    f_all = extract_event_fields(ev_all, bot_id="bot_1", is_private=False)
    assert "bot_1" not in f_all["mentioned_users"]

    # 2. Reply to bot (real QQ msg_id absent from DAG) does NOT fake @bot, DOES set explicit_reply_to_bot & reply_text
    ev_rep = _Ev("确实", [Reply("999888777", "bot_1", "夏目安安", "今天天气不错")], wake=True)
    f_rep = extract_event_fields(ev_rep, bot_id="bot_1", is_private=False)
    assert "bot_1" not in f_rep["mentioned_users"]
    assert f_rep["reply_sender_id"] == "bot_1"
    assert f_rep["reply_text"] == "今天天气不错"

    dag = ConversationDAG("qq:GroupMessage:1")
    node = dag.add_message(
        msg_id="m_99", user_id="u1", sender_name="Alice", text="确实", timestamp=100.0,
        reply_to_id="999888777", mentioned_users=f_rep["mentioned_users"],
        metadata={"reply_sender_id": f_rep["reply_sender_id"], "reply_text": f_rep["reply_text"]},
    )
    routing, _, _ = ConversationRouter().route_deterministic(dag, node, bot_id="bot_1")
    assert routing.explicit_mention is False
    assert routing.explicit_reply_to_bot is True
    assert routing.bot_is_addressee is True

    _, user_prompt = build_reply_inputs(
        ReplyContext("qq:GroupMessage:1", "1", "p1", "确实", sender_name="Alice", extra=f_rep)
    )
    assert "[Quoted 夏目安安] 今天天气不错" in user_prompt

    # 3. R2-CORE-11: lone natural-language wake_prefix "安安" stripped by WakingCheckStage is restored
    ev_word = _Ev("", [], raw_str="安安", consumed="安安", wake=True)
    assert resolve_display_text(ev_word) == "安安"


def test_r2_xmod_01_and_02_secrets_clear_and_base_diff_self_heal(tmp_path: Path) -> None:
    """R2-XMOD-01 & R2-XMOD-02: allow_empty_secrets preserves cleared secret; Core diffs vs base & self-heals legacy dumps."""
    schema = {
        "version": "2.0",
        "groups": [
            {
                "id": "g",
                "title": "G",
                "items": [
                    {"key": "api_key", "type": "string", "default": "", "secret": True},
                    {"key": "mode", "type": "string", "default": "a"},
                ],
            }
        ],
    }
    mgr = ConfigSchemaManager(schema)
    base = {"api_key": "sk-native-secret", "mode": "b"}
    cleared = mgr.merge_patch(base, {"api_key__clear": True})
    assert cleared["api_key"] == ""
    diff = mgr.diff_from_base(cleared, base)
    assert diff == {"api_key": ""}

    # Loading persisted diff with allow_empty_secrets=True keeps "" (does NOT resurrect sk-native-secret!)
    reloaded = mgr.normalize({**base, **diff}, existing=base, allow_empty_secrets=True)
    assert reloaded["api_key"] == ""
    # Mask still protects existing secret even when allow_empty_secrets=True
    masked_try = mgr.normalize({**base, "api_key": "••••••••"}, existing=base, allow_empty_secrets=True)
    assert masked_try["api_key"] == "sk-native-secret"

    # Also verify tools/sdk_stub.py __clear ordering & allow_empty_secrets parity
    import sys

    tools_dir = str(Path(__file__).resolve().parents[2] / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import sdk_stub

    stub_mgr = sdk_stub.ConfigSchemaManager(schema)
    assert stub_mgr.normalize({"api_key__clear": True, "api_key": "••••••••"}, existing=base)["api_key"] == ""
    assert stub_mgr.normalize({**base, "api_key": ""}, existing=base, allow_empty_secrets=True)["api_key"] == ""

    # Core R2-XMOD-02: legacy full dump self-heals on boot & reset writes explicit diff vs base_config
    reset_hub()
    base_cfg = {"enable": True, "takeover_all": True, "presence_knob": "lively", "debounce_seconds": 5.0}
    p1 = ChatDynamicsPlugin(object(), config=base_cfg, data_dir=tmp_path)
    # Simulate pre-R2 legacy full dump without _diff_version
    p1.store.save_config_override({**base_cfg, "unknown_legacy": 1})
    p1.store.set_kv("full_config", {**base_cfg, "reply_timeout": 90.0})
    asyncio.run(p1.terminate())

    # Reboot with native config changed to presence_knob="ghost" -> legacy dump self-heals & new native value wins
    reset_hub()
    p2 = ChatDynamicsPlugin(object(), config={**base_cfg, "presence_knob": "ghost"}, data_dir=tmp_path)
    try:
        saved_ov = p2.store.load_config_override()
        assert saved_ov.get("_diff_version") == 2
        assert "unknown_legacy" not in saved_ov
        full = load_full_core_config(p2.scheduler)
        assert full["reply_timeout"] == 90.0
        assert p2.store.get_kv("full_config").get("_diff_version") == 2

        # Save value back to schema default (takeover_all=False while native base has True) -> persisted in diff!
        save_full_core_config(p2.scheduler, {"takeover_all": False})
        assert p2.store.load_config_override().get("takeover_all") is False

        # Full reset writes explicit diff against base_config so restart stays reset to defaults
        reset_full_core_config(p2.scheduler)
        assert p2.scheduler.config.presence_knob == "sensible"
        assert p2.store.load_config_override().get("presence_knob") == "sensible"
    finally:
        asyncio.run(p2.terminate())


def test_r2_core_06_08_09_12_13_14_runtime_and_console_fixes(tmp_path: Path) -> None:
    """Verify R2-CORE-06, R2-CORE-08, R2-CORE-09, R2-CORE-12, R2-CORE-13, and R2-CORE-14."""

    async def run() -> None:
        reset_hub()
        sent: list[tuple[str, Any]] = []

        class _SlowCtx:
            async def llm_generate(self, **_kw: Any) -> _FakeLLMResponse:
                await asyncio.sleep(0.25)
                return _FakeLLMResponse(role="assistant", completion_text="慢速回复一段。\n\n慢速回复二段。")

            async def send_message(self, umo: str, msg: Any) -> None:
                sent.append((umo, msg))

        plugin = ChatDynamicsPlugin(
            _SlowCtx(),
            config={
                "enable": True,
                "takeover_all": False,
                "takeover_groups": ["620537488"],
                "exclude_groups": ["999999"],
                "private_chat_enabled": True,
            },
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        register_extension("dynamics_world", "2.0.0", title="群间世界", official=True)
        register_extension("dynamics_memory", "2.0.0", title="群间记忆", official=True)

        try:
            # R2-CORE-06: real AstrBot group UMO without group_id respects group takeover & exclude_groups!
            r_ok = await dispatch_proactive_outreach(
                plugin.scheduler, umo="夏目安安:GroupMessage:620537488", text="群早安"
            )
            assert r_ok["sent"] is True
            r_excl = await dispatch_proactive_outreach(
                plugin.scheduler, umo="夏目安安:GroupMessage:999999", text="排除群不应发"
            )
            assert r_excl["sent"] is False and r_excl["reason"] == "scope_disabled"

            # R2-CORE-08: main.on_message returns immediately without blocking on 0.25s LLM generation
            class _DmEv:
                message_str = "你好呀"
                unified_msg_origin = "夏目安安:FriendMessage:10001"
                is_at_or_wake_command = True
                call_llm = False
                message_obj = type("M", (), {"message_id": "m_dm1", "message_str": "你好呀", "message": []})()

                def get_group_id(self) -> str:
                    return ""

                def get_sender_id(self) -> str:
                    return "10001"

                def get_sender_name(self) -> str:
                    return "小明"

                def get_self_id(self) -> str:
                    return "bot"

                def get_messages(self) -> list[Any]:
                    return []

                def should_call_llm(self, val: bool) -> None:
                    self.call_llm = val

            t0 = time.monotonic()
            await plugin.on_message(_DmEv())
            elapsed = time.monotonic() - t0
            assert elapsed < 0.15, f"on_message blocked for {elapsed:.3f}s!"
            await asyncio.gather(*list(plugin.scheduler.debounce._background_tasks))

            # R2-CORE-12: console_show_message_content=False masks topics[*].label & replay input.text
            g_data = build_session_graph(plugin.scheduler, "夏目安安:FriendMessage:10001")
            assert all("你好呀" not in t["label"] for t in g_data["topics"])
            d_data = build_session_detail(plugin.scheduler, "夏目安安:FriendMessage:10001")
            assert all("你好呀" not in t["label"] for t in d_data["topics"])
            decs = plugin.store.recent_decisions(umo="夏目安安:FriendMessage:10001", limit=1)
            rep = await run_turn_replay(plugin.scheduler, {"decision_id": decs[0]["id"]})
            assert "正文已隐藏" in rep["input"]["text"]

            # R2-CORE-13: offline private session in build_group_matrix detected as is_private
            plugin.scheduler._sessions.pop("夏目安安:FriendMessage:10001", None)
            matrix = build_group_matrix(plugin.scheduler)
            priv_row = next(r for r in matrix["items"] if r["umo"] == "夏目安安:FriendMessage:10001")
            assert priv_row["takeover_enabled"] is True  # private_chat_enabled=True even though takeover_all=False!

            # R2-CORE-13: concurrent deliveries for same user all cancel on cancel_user_delivery
            ev1, ev2 = asyncio.Event(), asyncio.Event()
            plugin.scheduler._active_deliveries[("u:1", "alice")] = {ev1, ev2}
            assert plugin.scheduler.cancel_user_delivery("u:1", "alice") is True
            assert ev1.is_set() and ev2.is_set()

            # R2-CORE-14: apply_preset preserves tuned debounce_extended_cooldown; commands catalog updated
            save_full_core_config(plugin.scheduler, {"debounce_extended_cooldown": 9.5})
            assert plugin.scheduler.debounce.extended_cooldown == 9.5
            apply_preset(plugin.scheduler, "lively")
            assert plugin.scheduler.debounce.extended_cooldown == 9.5

            catalog = build_commands_catalog(plugin.handle.hub)
            cmd_map = {c["command"]: c for c in catalog["commands"]}
            assert "/见闻退订" in cmd_map and "/见闻恢复" in cmd_map
            assert cmd_map["/学习状态"]["permission"] == "all"

            # R2-CORE-09: AgentBudgetScheduler timeout race after _wake_waiters sets fut does NOT leak capacity
            budget = AgentBudgetScheduler(capacity=1, reply_reserve=0)
            gate = asyncio.Event()

            async def _hold() -> str:
                await gate.wait()
                return "ok"

            holder = asyncio.create_task(budget.run("reply", _hold))
            await asyncio.sleep(0)
            waiter = asyncio.create_task(budget.run("reply", lambda: asyncio.sleep(0), acquire_timeout=0.05))
            await asyncio.sleep(0)
            # Cancel waiter AFTER releasing holder in same tick to exercise wake+cancel race
            gate.set()
            waiter.cancel()
            await holder
            try:
                await waiter
            except (asyncio.CancelledError, BudgetBusyError):
                pass
            assert budget._active_total == 0
            assert await budget.run("reply", lambda: asyncio.sleep(0, result="alive"), acquire_timeout=0.5) == "alive"
        finally:
            await plugin.terminate()

    asyncio.run(run())
