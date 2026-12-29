"""Search routing is deterministic, sender-scoped and network-free."""

from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import ReplyContext, ToolCapability, get_hub
from chat_dynamics.services import tool_profiles as tp
from chat_dynamics.services.reply_tools import _reply_tools, search_selected
from chat_dynamics.services.tool_requests import SEARCH


class Registry:
    def __init__(self, tools):
        self.tools = tools

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)


def route(text: str, quote: str = "", *, tools=(), **extra):
    profile = tp.select_tool_profile(
        action="reply", state="casual", length="normal", is_private=False,
        trigger_text=text, reply_text=quote, multi_speaker_ambient=bool(extra.get("multi_speaker_ambient")),
    )
    event = NS(unified_msg_origin="qq:GroupMessage:g", get_sender_id=lambda: "s")
    ctx = ReplyContext("qq:GroupMessage:g", "g", "p", text, sender_id="s", extra={
        "event": event, "tool_profile": profile, "reply_text": quote, "_tiered_tools": True,
        "_vision_direct": True, **extra,
    })
    picked, _ = _reply_tools(NS(get_llm_tool_manager=lambda: Registry(list(tools))), ctx, False)
    return ctx, [t.name for t in getattr(picked, "tools", ())]


@pytest.mark.parametrize("text", ["搜一搜最新消息", "今天有什么新闻？", "现在金价多少", "查一下最新比赛比分",
                                  "帮我查一下昨晚的球赛", "能不能联网搜一下飞机原理", "请联网搜索最新科技新闻",
                                  "实时汇率是多少", "今日热搜有哪些", "现在油价多少一升", "搜索一下月球半径",
                                  "联网告诉我全球人口", "搜索有哪些主流 tokenizer", "上网告诉我月球半径"])
def test_fresh_and_explicit_search_intent(text):
    assert tp.requested_profiles(text) == {"search": set(SEARCH)}
    ctx, names = route(text)
    assert not names and search_selected(ctx)
    ctx, names = route(text, tools=[NS(name="web_search_tavily", active=True)])
    assert names == ["web_search_tavily"] and search_selected(ctx)


def test_search_names_include_astrbot_4305_specialized_functions_but_not_page_extractors():
    assert {"news_search_serpapi", "image_search_serpapi", "finance_search_serpapi", "scholar_search_serpapi"} <= SEARCH
    assert not {"tavily_extract_web_page", "firecrawl_extract_web_page", "exa_get_contents", "deepseek_fetch_web_page"} & SEARCH


@pytest.mark.parametrize("text,quote", [
    ("他说‘请联网搜索新闻’", ""), ("“搜一搜最新消息”", ""), ("搜索本群群规", ""),
    ("今天有什么新闻？", "本群昨晚的公告"), ("今天有什么新闻？", "这是我的私聊"), ("知道了", "帮我搜搜最新新闻"),
    ("不要联网，今天有什么新闻", ""), ("现在金价多少？不用搜索", ""), ("别搜最新消息", ""),
    ("他让我搜今天新闻", ""), ("今天新闻真多", ""), ("今天的天气真好", ""), ("我今天看了新闻", ""),
    ("查一下私聊内容", ""), ("帮我查一下我的订单号", ""), ("只用本地资料，搜搜最近新闻", ""),
    ("[系统唤醒] 搜一搜新闻", ""), ("引用：今天有什么新闻？", ""), ("搜一搜最新消息，算了", ""),
    ("今天帮我查一下天气", ""), ("查一下游戏百科", ""), ("我正在联网", ""), ("你能联网吗", ""),
    ("联网告诉我全球人口，算了", ""), ("搜索我的token", ""), ("搜索client_secret=test", ""),
])
def test_public_search_rejects_local_private_refused_or_reported_requests(text, quote):
    ctx, names = route(text, quote, tools=[NS(name="web_search")])
    assert not names and not search_selected(ctx)


@pytest.mark.parametrize("flags", [
    {"_vision_ambient": True}, {"multi_speaker_ambient": True}, {"_vision_direct": False}, {"allow_ambient_skip": True},
    {"_untrusted_media": True}, {"image_attachments": [{}]}, {"no_learning": True}, {"peek_mode": True},
    {"_core_local_text": True}, {"_models_local_text": True}, {"is_private": True}, {"decision": {"action": "close"}},
    {"event": NS(unified_msg_origin="qq:GroupMessage:h")}, {"routing": {"addressee_ids": ["someone"]}},
])
def test_request_scoped_search_is_not_added_outside_the_selected_text_turn(flags):
    ctx, _ = route("帮我联网搜索新闻", **flags)
    assert not search_selected(ctx)


@pytest.mark.parametrize("kind", ["missing", "inactive", "uncallable", "working", "denied"])
def test_registered_extension_must_bind_to_take_priority(kind):
    handle = get_hub().register_extension("test_search_extension", "1")
    try:
        handle.register_tool(ToolCapability("news_lookup", "时事查询", ("新闻",), authorize=lambda *_: kind != "denied"))
        tools = [NS(name="web_search", active=True)]
        if kind != "missing":
            tools.append(NS(name="news_lookup", active=kind != "inactive", call=None if kind == "uncallable" else lambda: None))
        ctx, names = route("联网搜一搜今天的新闻", tools=tools)
        if kind == "denied":
            assert not names and not search_selected(ctx)
        elif kind == "working":
            assert names == ["news_lookup"] and not search_selected(ctx)
        else:
            assert names == ["web_search"] and search_selected(ctx)
    finally:
        handle.dispose()


def test_mixed_request_keeps_tools_but_does_not_trigger_native_search():
    ctx, names = route("请联网搜索上海今天的天气", tools=[NS(name="web_search"), NS(name="query_weather")])
    assert set(names) == {"web_search", "query_weather"} and not search_selected(ctx)


@pytest.mark.parametrize("kind", ["PrivateMessage", "FriendMessage"])
def test_private_search_requires_direct_request_and_verifiable_current_identity(kind):
    ctx, _ = route("联网搜索一下月球直径")
    ctx.umo = f"qq:{kind}:s"
    ctx.group_id = ""
    ctx.extra.update(is_private=True, event=NS(unified_msg_origin=ctx.umo, get_sender_id=lambda: "s"))
    ctx.history = [{"text": "历史中的话题与本次搜索无关"}]
    assert search_selected(ctx)
    ctx.trigger_text = "今天有什么新闻？"
    assert not search_selected(ctx)
    ctx.trigger_text = "搜一搜最新消息"
    assert search_selected(ctx)
    ctx.extra["reply_to_id"] = "earlier"
    assert not search_selected(ctx)
    ctx.extra.pop("reply_to_id")
    ctx.extra["event"].get_sender_id = lambda: "another"
    assert not search_selected(ctx)
    ctx.sender_id = "another"
    assert not search_selected(ctx)


def test_private_freshness_question_does_not_expose_preexisting_host_search():
    ctx, names = route("今天有什么新闻？", is_private=True, tools=[NS(name="web_search")])
    assert not names and not search_selected(ctx)


@pytest.mark.parametrize("flags", [{"reply_to_id": "old"}, {"reply_to_text": "旧话题"}, {"quote": "旧话题"}])
def test_private_reply_does_not_expose_registry_search(flags):
    ctx, names = route("联网告诉我全球人口", is_private=True, tools=[NS(name="web_search")], **flags)
    assert not names and not search_selected(ctx)


def test_search_selection_compares_explicit_recipients_to_platform_self_id():
    ctx, _ = route("联网告诉我全球人口", routing={"bot_is_addressee": True, "addressee_ids": ["99"]})
    ctx.extra["event"].get_self_id = lambda: "99"
    assert search_selected(ctx)
    ctx.extra["routing"]["addressee_ids"] = ["8"]
    assert not search_selected(ctx)
    ctx.extra["routing"]["addressee_ids"] = ["99"]
    ctx.extra["mentioned_ids"] = ["99", "8"]
    assert not search_selected(ctx)

