"""Native search registration and permission revalidation without loading a network client."""

import asyncio
import sys
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import host_search


class Context:
    def __init__(self, provider="tavily", keys=None):
        key = "websearch_baidu_app_builder_key" if provider == "baidu_ai_search" else f"websearch_{provider}_key"
        self.settings = {"web_search": True, "websearch_provider": provider, key: ["fake"] if keys is None else keys}
        self.cfg = {"provider_settings": self.settings}
        self.lookups = []

    def get_config(self, *, umo):
        self.lookups.append(umo)
        return self.cfg


class Tools:
    def __init__(self, tools):
        self.tools = tools

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)


def ctx(text="联网搜一下 AstrBot", *, private=False, **extra):
    umo = "qq:FriendMessage:7" if private else "qq:GroupMessage:42"
    gid = "" if private else "42"
    event = NS(unified_msg_origin=umo, get_sender_id=lambda: "7", get_self_id=lambda: "99",
               get_platform_id=lambda: "qq", get_group_id=lambda: gid)
    return ReplyContext(umo, gid, "p", text, sender_id="7", extra={
        "event": event, "is_private": private, "_vision_direct": True, **extra,
    })


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    async def search(wrapper, **kwargs):
        recorded.append(kwargs)
        return "结果"

    def apply(req, settings, event):
        assert settings.keys() == {"web_search", "websearch_provider"} and req.func_tool is None
        provider = settings["websearch_provider"]
        name = "web_search_baidu" if provider == "baidu_ai_search" else f"web_search_{provider}"
        req.func_tool = Tools([NS(name=name, active=True, call=search), NS(name="extract_web_page"),
                               NS(name="finance_search_serpapi"), NS(name="web_search_unselected")])

    monkeypatch.setitem(sys.modules, "astrbot.core.astr_agent_runtime.main_agent.web_search", NS(apply_web_search=apply))
    return recorded


@pytest.mark.parametrize("provider", ["tavily", "bocha", "brave", "firecrawl", "baidu_ai_search", "exa", "anysearch",
                                      "deepseek", "serpapi"])
def test_selected_engine_only(calls, provider):
    host = Context(provider, "fake" if provider == "baidu_ai_search" else ["fake"])
    row = ctx("今天有什么新闻？")
    existing = Tools([NS(name="other", check_permission=lambda _: "protected")])
    tools = host_search.augment(host, row, existing)
    expected = "web_search_baidu" if provider == "baidu_ai_search" else f"web_search_{provider}"
    assert [t.name for t in tools.tools] == ["other", expected]
    assert tools.tools[0] is existing.tools[0] and len(existing.tools) == 1
    assert tools.tools[1].parameters["required"] == ["query"]
    assert host_search.augment(host, row, tools) is tools
    assert not calls and host.lookups == [row.umo, row.umo]


@pytest.mark.parametrize("keys", [[], [" "], "", [None], False])
def test_native_grant_does_not_require_a_function_credential(calls, keys):
    host = Context(keys=keys)
    assert host_search.enabled(host, ctx())
    assert host_search.augment(host, ctx(), None) is None


@pytest.mark.parametrize("flags", [
    {"mentioned_ids": ["8"]}, {"_vision_direct": False}, {"_models_local_text": True}, {"_core_local_text": True},
    {"no_learning": True}, {"peek_mode": True}, {"multi_speaker_ambient": True}, {"reply_text": "这是本群群规"},
    {"reply_to_text": "我的身份证"}, {"routing": {"addressee_ids": ["8"]}}, {"_untrusted_media": True},
    {"event": None}, {"_vision_ambient": True}, {"shared_moment_evidence_ids": [1]}, {"decision": {"action": "close"}},
])
def test_denied_session(calls, flags):
    row = ctx(**flags)
    assert not host_search.enabled(Context(), row)
    assert not host_search.augment(Context(), row, None)


@pytest.mark.parametrize("field", ["get_sender_id", "get_group_id", "get_platform_id", "unified_msg_origin", "get_self_id"])
def test_live_event_identity(calls, field):
    row = ctx()
    setattr(row.extra["event"], field, (lambda: "7") if field == "get_self_id" else (lambda: "other"))
    assert not host_search.enabled(Context(), row)


@pytest.mark.parametrize("text", ["查一下我的身份证号码", "本机联网搜索今天新闻", "不要联网，今天新闻呢", "查查本群群友",
                                  "查询密码", "查一下我的订单", "搜一下 １３８００００００００", "查一下abc@example.org"])
def test_private_and_local_data_is_never_searched(calls, text):
    assert not host_search.enabled(Context(), ctx(text))


@pytest.mark.parametrize("text,query", [
    ("联网搜一下 AstrBot", "AstrBot"), ("联网告诉我全球人口", "全球人口"), ("查下月球半径", "月球半径"),
    ("搜搜月球半径", "月球半径"), ("搜索有哪些主流 tokenizer", "tokenizer"),
])
def test_private_search_uses_only_current_request_with_host_history(calls, text, query):
    host = Context()
    row = ctx(text, private=True, _tool_profile="search")
    row.history.append({"text": "之前说过的咖啡店"})
    assert host_search.enabled(host, row)
    tools, allowed = asyncio.run(host_search.attach(host, row, None, False))
    assert allowed and row.extra["_tool_count"] == 1
    wrapper = NS(context=NS(context=host, event=row.extra["event"]))
    assert "未执行" in asyncio.run(tools.tools[0].call(wrapper, query="咖啡店"))
    assert asyncio.run(tools.tools[0].call(wrapper, query=query)) == "结果"
    assert calls == [{"query": query}]


@pytest.mark.parametrize("text", ["今天新闻呢", "联网", "帮我查一下", "联网搜一下刚才说的", "搜搜那个", "查下它",
                                  "查一下上面那个人", "联网查一下我的订单", "他说联网告诉我全球人口", "联网告诉我这个"])
def test_private_history_cannot_supply_a_request_or_subject(calls, text):
    row = ctx(text, private=True)
    row.history.append({"text": "联网搜一下 AstrBot"})
    assert not host_search.enabled(Context(), row)
    assert host_search.augment(Context(), row, None) is None


@pytest.mark.parametrize("flags", [{"reply_to_id": "other"}, {"reply_text": "普通话题"},
                                   {"reply_to_text": "普通话题"}, {"reply_image_attachments": [{}]}])
def test_private_search_rejects_quoted_turns(calls, flags):
    assert not host_search.enabled(Context(), ctx(private=True, **flags))


@pytest.mark.parametrize("words", ["tokenizer", "tokenization", "secretary", "api keyword"])
def test_public_words_do_not_match_credential_labels(calls, words):
    host = Context()
    row = ctx("搜索一下 " + words, _tool_profile="search")
    assert host_search.enabled(host, row)
    tools, allowed = asyncio.run(host_search.attach(host, row, None, False))
    assert allowed
    wrapper = NS(context=NS(context=host, event=row.extra["event"]))
    assert asyncio.run(tools.tools[0].call(wrapper, query=words)) == "结果"
    assert calls == [{"query": words}]


@pytest.mark.parametrize("words", ["我的token", "access_token=test", "secret: test", "API Key=test",
                                   "api_key", "t o k e n = test", "client_secret=test", "Bearer test"])
def test_credential_labels_still_block_request_and_tool_argument(calls, words):
    host = Context()
    assert not host_search.enabled(host, ctx("搜索一下" + words))
    row = ctx()
    wrapper = NS(context=NS(context=host, event=row.extra["event"]))
    tool = host_search.augment(host, row, None).tools[0]
    assert "未执行" in asyncio.run(tool.call(wrapper, query=words))
    assert not calls


@pytest.mark.parametrize("allow", [True, False])
def test_attach_preserves_non_search_agent_policy(calls, allow):
    row = ctx("读图", _tool_profile="inspect", _tool_count=0)
    assert asyncio.run(host_search.attach(Context(), row, None, allow)) == (None, allow)
    assert row.extra["_tool_count"] == 0


def test_attach_counts_existing_and_new_tools_and_checks_platform_recipient(calls):
    host = Context()
    row = ctx(_tool_profile="search", routing={"bot_is_addressee": True, "addressee_ids": ["99"]})
    existing = Tools([NS(name="other")])
    tools, allowed = asyncio.run(host_search.attach(host, row, existing, False))
    assert allowed and row.extra["_tool_count"] == len(tools.tools) == 2
    row.extra["routing"]["addressee_ids"] = ["8"]
    assert not host_search.enabled(host, row)
    assert asyncio.run(host_search.attach(host, row, existing, False)) == (existing, False)


@pytest.mark.parametrize("key", ["image_attachments", "reply_image_attachments"])
def test_images_only_for_explicit_native_request(calls, key):
    row = ctx("帮我联网搜索这张图的出处", **{key: [{}], "_vision_bound": True, "reply_to_id": "other"})
    assert host_search.enabled(Context(), row)
    assert not host_search.augment(Context(), row, None)
    row.trigger_text = "这是什么？"
    row.extra["reply_text"] = "联网搜索"
    assert not host_search.enabled(Context(), row)


def test_denied_or_duplicated_registry_tool_is_never_replaced(calls):
    host = Context()
    row = ctx()
    host.get_llm_tool_manager = lambda: NS(get_func=lambda name: NS(active=False))
    assert host_search.augment(host, row, None) is None
    host.cfg["inactivated_llm_tools"] = ["web_search_tavily"]
    assert not host_search.enabled(host, row)
    host.settings["web_search"] = False
    assert not host_search.enabled(host, row)


def test_call_rechecks_live_context_permissions_and_query(calls):
    host = Context()
    row = ctx()
    wrapper = NS(context=NS(context=host, event=row.extra["event"]))
    tool = host_search.augment(host, row, None).tools[0]
    assert asyncio.run(tool.call(wrapper, query="AstrBot")) == "结果"
    for kwargs in ({"query": "本群群规"}, {"query": "A", "params": {"url": "https://invalid"}},
                   {"query": "https://example.org"}, {"query": "私聊"}, {"query": ""}):
        assert "未执行" in asyncio.run(tool.call(wrapper, **kwargs))
    host.settings["web_search"] = False
    assert "未执行" in asyncio.run(tool.call(wrapper, query="AstrBot"))
    host.settings["web_search"] = True
    wrapper.context.event = ctx().extra["event"]
    assert "未执行" in asyncio.run(tool.call(wrapper, query="AstrBot"))
    assert calls == [{"query": "AstrBot"}]
