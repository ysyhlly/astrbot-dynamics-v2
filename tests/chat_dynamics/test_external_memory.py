"""Exercise the host reply boundary without a running bot or real credentials."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from chat_dynamics import PLUGIN_VERSION
from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub, ReplyContext
from chat_dynamics.services import external_memory, host_adapter, reply_route

PROVIDER = "lxfight/astrbot_plugin_livingmemory"
GRANT = "test-only-grant"
FACT = "上次野餐时，篮子落在码头。"
QUERY = "你还记得上次野餐把篮子落在哪里了吗？"


def setup_turn(*, private=False, provider=PROVIDER):
    umo = "qq:FriendMessage:42" if private else "qq:GroupMessage:42"
    group = "" if private else "42"
    event = SimpleNamespace(
        unified_msg_origin=umo, plugins_name=None, get_platform_id=lambda: "qq", get_platform_name=lambda: "aiocqhttp",
        get_sender_id=lambda: "42", get_group_id=lambda: group, get_self_id=lambda: "bot",
    )
    ctx = ReplyContext(umo, group, "role", QUERY, "42", "小雨", extra={
        "event": event, "is_private": private, "context_tier": "full", "_tiered_tools": True,
        "_vision_direct": True, "decision": {"action": "reply"},
    })
    config = {"plugin_set": ["*"], "agent": {"runtime": "astrbot", "config": {"persona": {"persona_id": "role"}}}}
    reader = SimpleNamespace(search=AsyncMock(return_value=[{"id": 17, "text": FACT}]))
    host = SimpleNamespace(
        service=SimpleNamespace(require=AsyncMock(return_value=reader), probe=Mock(return_value=True)),
        get_config=Mock(return_value=config),
        persona_manager=SimpleNamespace(get_default_persona_v3=AsyncMock(return_value={"name": "role"})),
    )
    row = {"__template_key": "memory_recall", "provider": provider, "umo": umo, "persona_id": "role", "grant": GRANT}
    handle = DynamicsHub().register_extension("chat_dynamics", PLUGIN_VERSION)
    scheduler = SimpleNamespace(
        config=CoreConfig(takeover_all=True, private_chat_enabled=True), runtime_tuning={},
        is_shadow_mode_for=lambda *a, **kw: False, resolve_reply_provider_id=lambda **kw: "",
    )
    plugin = SimpleNamespace(raw_config={"external_memory": [row]}, context=host, scheduler=scheduler, handle=handle)
    return plugin, ctx, reader.search


@pytest.mark.parametrize("private,provider", [(False, PROVIDER), (True, "someone/other_memory")])
def test_bounded_transient_recall_in_real_prompt(private, provider):
    plugin, ctx, search = setup_turn(private=private, provider=provider)
    search.return_value += [{"id": 17, "text": "duplicate-id"}, {"id": 18, "text": FACT}]
    chat = AsyncMock(return_value="落在码头了。")
    plugin.handle.hub.llm.bind_chat(chat)
    assert asyncio.run(reply_route.dispatch(plugin, ctx, host_adapter.generate_host_reply)) == "落在码头了。"
    search.assert_awaited_once_with(QUERY, grant=GRANT, origin=ctx.umo, limit=3)
    plugin.context.service.require.assert_awaited_with(provider, "memory-recall", timeout=0)
    prompt = chat.await_args.args[0]
    system = chat.await_args.kwargs["system"]
    assert prompt.count(FACT) == 1 and QUERY in prompt and "duplicate-id" not in prompt
    assert "无法使用会话记忆检索" not in system and FACT not in system
    assert GRANT not in prompt + system + repr(ctx) and FACT not in repr(ctx)
    assert ctx.extra["no_learning"] and not ctx.extra.get("memory_injected_ids")


def test_config_empty_by_default_and_diagnostics_never_query():
    schema = json.loads((Path(external_memory.__file__).parents[1] / "_conf_schema.json").read_text("utf-8"))
    settings = schema["external_memory"]
    assert settings["default"] == []
    fields = settings["templates"]["memory_recall"]["items"]
    assert fields["grant"]["secret"] and fields["provider"]["default"] == PROVIDER
    plugin, ctx, search = setup_turn()
    event = ctx.extra["event"]
    assert "已找到" in asyncio.run(external_memory.status(plugin, event))
    plugin.context.service.probe.return_value = False
    assert "找不到" in asyncio.run(external_memory.status(plugin, event))
    plugin.raw_config.clear()
    assert not asyncio.run(external_memory.status(plugin, event))
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()


@pytest.mark.parametrize("flags", [
    {"is_private": True}, {"multi_speaker_ambient": True}, {"no_learning": True}, {"_vision_direct": False},
    {"peek_mode": True}, {"speculative_prefetch": True}, {"_core_local_text": True}, {"_group_video": True},
    {"memory_injected_ids": [17]}, {"memory_hits": [{"memory_id": 17}]}, {"decision": {"action": "close"}},
])
def test_no_lookups_for_ineligible_or_native_turns(flags):
    plugin, ctx, search = setup_turn()
    ctx.extra.update(flags)
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()


@pytest.mark.parametrize("tag,metadata", [
    ("followup_cue", {"followup_cue_id": 3}), ("shared_moment", {"shared_moment_evidence_ids": [1, 2]}),
])
def test_offered_native_history_precedes_external_recall(tag, metadata):
    plugin, ctx, search = setup_turn()
    ctx.extra.update(metadata, memory_hits=[], memory_injected_ids=[])
    ctx.add_block(tag, "上次野餐的安排")
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()
    assert not ctx.extra.get("no_learning")


@pytest.mark.parametrize("prompt", [
    "帮我查一下今天上海的天气", "帮我查一下游戏百科原神角色武器面板", "Steam 谁在玩？",
    "帮我查天气，顺便看看 Steam 谁在玩", "提醒我明早去买牛奶", "记住我喜欢拿铁",
])
def test_tool_only_turn_skips_readonly_service(prompt):
    plugin, ctx, search = setup_turn()
    ctx.trigger_text = prompt
    chat = AsyncMock(return_value="收到。")
    plugin.handle.hub.llm.bind_chat(chat)
    asyncio.run(reply_route.dispatch(plugin, ctx, host_adapter.generate_host_reply))
    plugin.context.service.require.assert_not_awaited()
    search.assert_not_awaited()
    assert FACT not in chat.await_args.args[0] and not ctx.extra.get("no_learning")


def test_discovered_tool_skips_recall_but_missing_tool_intent_keeps_it():
    plugin, ctx, search = setup_turn()
    ctx.trigger_text = "请列出今天的航班"
    ctx.extra["_tool_profile"] = "extension"
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()
    ctx.extra["_tool_profile"] = "lean"
    ctx.trigger_text = "今天又路过了那个码头。"
    assert FACT in asyncio.run(external_memory.recall(plugin, ctx))
    ctx.trigger_text = "帮我查一下上海天气，顺便回忆一下上次野餐的事"
    ctx.extra["_tool_profile"] = "mixed"
    assert FACT in asyncio.run(external_memory.recall(plugin, ctx))
    assert search.await_count == 2


def test_exact_binding_sender_and_host_policy_required():
    plugin, ctx, search = setup_turn()
    row = plugin.raw_config["external_memory"][0]
    event = ctx.extra["event"]
    config = plugin.context.get_config.return_value
    for values in ([], [row, row], [dict(row, grant="")], [dict(row, persona_id="other")],
                   [dict(row, umo="qq:FriendMessage:42")], [dict(row, umo="qq2:GroupMessage:42")]):
        plugin.raw_config["external_memory"] = values
        assert not asyncio.run(external_memory.recall(plugin, ctx))
    plugin.raw_config["external_memory"] = [row]
    for key, val in (("get_sender_id", lambda: "wrong"), ("get_group_id", lambda: "wrong"),
                     ("get_platform_id", lambda: "elsewhere"), ("plugins_name", [])):
        old = getattr(event, key)
        setattr(event, key, val)
        assert not asyncio.run(external_memory.recall(plugin, ctx))
        setattr(event, key, old)
    config["disabled_plugins"] = ["astrbot_plugin_livingmemory"]
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    config["disabled_plugins"] = []
    config["agent"]["config"]["persona"]["persona_id"] = "new-role"
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    config["agent"]["config"]["persona"]["persona_id"] = "role"
    row["umo"] = ctx.umo = event.unified_msg_origin = "qq:GroupMessage:42_42"
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()


@pytest.mark.parametrize("change", ["persona", "grant", "provider", "preference", "permission", "revision"])
def test_revalidate_in_flight_with_native_memory(change):
    plugin, ctx, search = setup_turn()
    memory = plugin.handle.hub.register_extension("dynamics_memory", "2.5.3")
    config = {"access_control_whitelist_enabled": True, "access_control_allowed_ids": ctx.umo}
    policy = {"umo": ctx.umo, "items": [], "privacy_revision": 1}
    memory.register_api("GET", "/api/dynamics/memory/config", lambda: {"config": config})
    memory.register_api("GET", "/api/dynamics/memory/chronicle/privacy", lambda params: policy)
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()
    ctx.extra.update(memory_injected_ids=[], memory_hits=[])
    assert FACT in asyncio.run(external_memory.recall(plugin, ctx))

    async def lookup(*args, **kwargs):
        if change == "persona":
            plugin.context.get_config.return_value["agent"] = {"runtime": "other", "config": {"persona_id": "other"}}
        elif change == "grant":
            plugin.raw_config["external_memory"].clear()
        elif change == "provider":
            plugin.context.service.require.return_value = object()
        elif change == "preference":
            plugin.handle.hub._member_controls = (plugin.handle, SimpleNamespace(excluded=lambda *args: {"someone"}))
        elif change == "permission":
            config["access_control_disabled_ids"] = "qq:42"
        elif change == "revision":
            policy["privacy_revision"] += 1
        return [{"id": 1, "text": FACT}]

    search.side_effect = lookup
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    assert search.await_count == 2


def test_failure_or_timeout_preserves_reply_and_does_not_retry(monkeypatch, caplog):
    plugin, ctx, search = setup_turn()
    chat = AsyncMock(return_value="没想起来。")
    plugin.handle.hub.llm.bind_chat(chat)

    async def slow(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(external_memory, "_TIMEOUT", 0.05)
    caplog.set_level("DEBUG", logger=external_memory.__name__)
    for error in (PermissionError(GRANT), slow):
        search.side_effect = error
        assert asyncio.run(reply_route.dispatch(plugin, ctx, host_adapter.generate_host_reply)) == "没想起来。"
        assert "无法使用会话记忆检索" in chat.await_args.kwargs["system"]
        assert not ctx.extra.get("no_learning")
    assert search.await_count == chat.await_count == 2 and GRANT not in caplog.text
