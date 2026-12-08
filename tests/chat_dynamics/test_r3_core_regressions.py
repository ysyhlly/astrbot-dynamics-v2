"""Round 3 convergence hotfix regression tests for Core & AstrBot v4.30 host integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import ReplyContext, reset_hub
from chat_dynamics.services.console_ops import dispatch_proactive_outreach
from chat_dynamics.services.host_adapter import (
    _resolve_tool_set,
    build_reply_inputs,
    extract_event_fields,
    generate_host_reply,
    resolve_persona,
)


@dataclass
class _FakeTool:
    name: str
    active: bool = True


class _FakeToolSetWithList:
    """Mirrors real AstrBot v4.30 ToolSet(tools=[...]) with `.tools` and `.get_tool()`."""

    def __init__(self, tools: list[_FakeTool]) -> None:
        self.tools = list(tools)

    def get_tool(self, name: str) -> _FakeTool | None:
        return next((t for t in self.tools if t.name == name), None)


def test_r3_core_01_direct_send_tool_and_timeout_no_fallback(tmp_path: Path) -> None:
    """R3-CORE-01: direct-send tool (_has_send_oper=True + no final LLM resp) returns '' without fallback; TimeoutError propagates."""

    async def run() -> None:
        hub = reset_hub()
        fallback_calls: list[dict[str, Any]] = []
        usage_records: list[Any] = []

        class _HostCtx:
            async def tool_loop_agent(self, *, event: Any, prompt: str | None = None, **_kw: Any) -> Any:
                if prompt and "DIRECT_SEND" in prompt:
                    event._has_send_oper = True
                    raise Exception("Agent did not produce a final LLM response")
                if prompt and "SLOW_TIMEOUT" in prompt:
                    await asyncio.sleep(5.0)
                return type("R", (), {"role": "assistant", "completion_text": "ok"})()

            async def llm_generate(self, **kw: Any) -> Any:
                fallback_calls.append(kw)
                return type("R", (), {"role": "assistant", "completion_text": "unexpected_fallback"})()

        ctx_host = _HostCtx()
        plugin = ChatDynamicsPlugin(ctx_host, config={"enable": True, "takeover_all": True}, data_dir=tmp_path)
        hub.llm.set_usage_listener(usage_records.append)
        try:
            # 1. Direct-send tool sets event._has_send_oper=True and raises "Agent did not produce a final LLM response"
            ev = type("Ev", (), {"_has_send_oper": False})()
            rc_direct = ReplyContext("qq:GroupMessage:1", "1", "p1", "DIRECT_SEND 画图", extra={"event": ev})
            out = await generate_host_reply(ctx_host, hub.llm, rc_direct, configured_provider_id="p_chat", timeout=5.0)
            assert out == ""
            assert fallback_calls == []
            assert any(r.ok is True and r.call_type == "chat" for r in usage_records)

            # 2. TimeoutError propagates immediately without falling back to a second llm.chat() call
            ev_slow = type("Ev", (), {"_has_send_oper": False})()
            rc_slow = ReplyContext("qq:GroupMessage:1", "1", "p1", "SLOW_TIMEOUT", extra={"event": ev_slow})
            with pytest.raises(TimeoutError):
                await generate_host_reply(ctx_host, hub.llm, rc_slow, configured_provider_id="p_chat", timeout=0.05)
            assert fallback_calls == []
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_r3_core_02_resolve_tool_set_filters_inactive_tools() -> None:
    """R3-CORE-02: _resolve_tool_set strips active=False tools and returns None when all tools are disabled."""

    class _Mgr:
        def __init__(self, tools: list[_FakeTool]) -> None:
            self._tools = tools

        def get_full_tool_set(self) -> _FakeToolSetWithList:
            return _FakeToolSetWithList(self._tools)

    ctx_mixed = type(
        "Ctx",
        (),
        {
            "provider_manager": type(
                "PM",
                (),
                {
                    "llm_tools": _Mgr([
                        _FakeTool("memory_recall", active=True),
                        _FakeTool("query_weather", active=False),
                        _FakeTool("group_ban", active=False),
                        _FakeTool("visual_generate_image", active=True),
                    ])
                },
            )()
        },
    )()
    filtered = _resolve_tool_set(ctx_mixed)
    assert isinstance(filtered, _FakeToolSetWithList)
    assert [t.name for t in filtered.tools] == ["memory_recall", "visual_generate_image"]
    assert filtered.get_tool("group_ban") is None

    ctx_all_disabled = type(
        "Ctx",
        (),
        {"provider_manager": type("PM", (), {"llm_tools": _Mgr([_FakeTool("query_weather", active=False)])})()},
    )()
    assert _resolve_tool_set(ctx_all_disabled) is None


def test_r3_core_03_reply_chain_fallback_summarizes_quoted_media() -> None:
    """R3-CORE-03: when Reply.message_str/text are empty, extract_event_fields summarizes Reply.chain."""

    class Image:
        pass

    class Face:
        pass

    class Forward:
        pass

    class Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    class Reply:
        def __init__(self, chain: list[Any], sender_id: str = "bot_1", nick: str = "夏目安安") -> None:
            self.id = "9001"
            self.sender_id = sender_id
            self.sender_nickname = nick
            self.message_str = ""
            self.text = ""
            self.chain = chain

    class _Ev:
        def __init__(self, comps: list[Any]) -> None:
            self._comps = comps
            self.is_at_or_wake_command = True
            self.message_obj = type("M", (), {"message_id": "m_1", "message": comps})()

        def get_messages(self) -> list[Any]:
            return self._comps

    fields = extract_event_fields(_Ev([Reply([Image(), Face()])]), bot_id="bot_1", is_private=False)
    assert fields["reply_text"] == "[图片] [表情]"
    _, user_prompt = build_reply_inputs(
        ReplyContext("qq:GroupMessage:1", "1", "p1", "哈哈这张好笑", sender_name="Alice", extra=fields)
    )
    assert "[Quoted 夏目安安] [图片] [表情]" in user_prompt

    fields_fwd = extract_event_fields(_Ev([Reply([Plain("看这个"), Forward()])]), bot_id="bot_1", is_private=False)
    assert fields_fwd["reply_text"] == "看这个 [转发消息]"


def test_r3_core_04_is_private_umo_recognizes_group_prefix_fallback(tmp_path: Path) -> None:
    """R3-CORE-04: cold outreach with fallback 'group:<id>' UMO is treated as group scope, not private."""

    async def run() -> None:
        reset_hub()
        sent: list[tuple[str, Any]] = []

        class _Ctx:
            async def send_message(self, umo: str, msg: Any) -> None:
                sent.append((umo, msg))

        plugin = ChatDynamicsPlugin(
            _Ctx(),
            config={
                "enable": True,
                "takeover_all": False,
                "takeover_groups": ["111222"],
                "exclude_groups": ["999888"],
                "private_chat_enabled": True,
            },
            data_dir=tmp_path,
        )
        plugin.scheduler._sleep = lambda _s: asyncio.sleep(0)  # type: ignore[assignment]
        try:
            res_excl = await dispatch_proactive_outreach(plugin.scheduler, umo="group:999888", text="不应发到排除群")
            assert res_excl["sent"] is False and res_excl["reason"] == "scope_disabled"
            res_unlisted = await dispatch_proactive_outreach(plugin.scheduler, umo="group:555666", text="未在白名单群")
            assert res_unlisted["sent"] is False and res_unlisted["reason"] == "scope_disabled"
            res_ok = await dispatch_proactive_outreach(plugin.scheduler, umo="group:111222", text="白名单群外联")
            assert res_ok["sent"] is True
            assert len(sent) == 1
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_r3_plug_03_resolve_persona_falls_back_on_deleted_or_sentinel_persona() -> None:
    """R3-PLUG-03: deleted conv.persona_id or '[%None]' sentinel falls back cleanly to default persona."""

    async def run() -> None:
        class _ConvMgr:
            def __init__(self, pid: str) -> None:
                self._pid = pid

            async def get_curr_conversation_id(self, _umo: str) -> str:
                return "cid_1"

            async def get_conversation(self, _umo: str, _cid: str) -> Any:
                return type("Conv", (), {"persona_id": self._pid})()

        class _PersonaMgr:
            async def get_persona(self, persona_id: str) -> Any:
                if persona_id == "wb_natsuume_anan":
                    return {"name": "wb_natsuume_anan", "prompt": "你是夏目安安"}
                raise ValueError(f"Persona with ID {persona_id} does not exist.")

            async def get_default_persona_v3(self, umo: str = "") -> dict[str, Any]:
                _ = umo
                return {"name": "wb_natsuume_anan", "prompt": "你是夏目安安"}

        # 1. Deleted/stale persona on conversation raises ValueError -> fallback to default persona
        ctx_deleted = type(
            "Ctx", (), {"conversation_manager": _ConvMgr("忆失忆失忆_2297418135"), "persona_manager": _PersonaMgr()}
        )()
        pid, prompt = await resolve_persona(ctx_deleted, "雪团:GroupMessage:185472488")
        assert pid == "wb_natsuume_anan"
        assert prompt == "你是夏目安安"

        # 2. AstrBot '[%None]' sentinel ignored -> fallback to default persona
        ctx_none = type("Ctx", (), {"conversation_manager": _ConvMgr("[%None]"), "persona_manager": _PersonaMgr()})()
        pid2, prompt2 = await resolve_persona(ctx_none, "夏目安安:GroupMessage:620537488")
        assert pid2 == "wb_natsuume_anan"
        assert prompt2 == "你是夏目安安"

        # 3. Valid persona preserved
        ctx_valid = type(
            "Ctx", (), {"conversation_manager": _ConvMgr("wb_natsuume_anan"), "persona_manager": _PersonaMgr()}
        )()
        pid3, prompt3 = await resolve_persona(ctx_valid, "夏目安安:GroupMessage:620537488")
        assert pid3 == "wb_natsuume_anan"
        assert prompt3 == "你是夏目安安"

    asyncio.run(run())
