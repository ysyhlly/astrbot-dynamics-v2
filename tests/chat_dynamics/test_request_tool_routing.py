"""The read-only host registry is shared. Tool exposure must be local to a turn."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import tool_profiles as tp
from chat_dynamics.services.reply_tools import _reply_tools, _subset
from chat_dynamics.services.tool_requests import RECALL, REMIND, SEARCH, STEAM, WORLD


def route(text, quote="", *, priority=False, private=False, ambient=False, **extra):
    profile = tp.select_tool_profile(
        action="reply",
        state="casual",
        length="normal",
        is_private=private,
        multi_speaker_ambient=ambient,
        trigger_text=text,
        reply_text=quote,
        has_current_images=priority,
    )
    ctx = NS(
        trigger_text=text,
        extra=dict(
            tool_profile=profile,
            reply_text=quote,
            multi_speaker_ambient=ambient,
            _tiered_tools=True,
            image_attachments=[{}] if priority else [],
            **extra,
        ),
    )
    return _subset(ctx, priority)


@pytest.mark.parametrize("length", [13, 63, 64, 65, 120, 121, 188, 189, 1000, 3000])
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("priority", [True, False])
def test_length_and_stickers_are_not_actions(length, private, priority):
    text = ("今天同学们一起去公园走了很久，感觉终于放松了下来。" * 180)[:length]
    assert route(text, "提醒我明天报警，帮我记住，拍张照。", priority=priority, private=private) == ("lean", set())
    assert (
        tp.select_tool_profile(
            trigger_text=text, action="clarify", state="focused", length="detailed", is_private=private
        )
        == "lean"
    )


@pytest.mark.parametrize(
    "text",
    [
        "这个表情包太好笑了",
        "明早提醒我，算了不要提醒",
        "发张图片，别画图了",
        "假如我说帮我记住这事",
        "翻译提醒我吃饭这句话",
        "怎么画图",
        "画图功能是什么",
        "她说帮我记住明天开会",
        "我喜欢画图",
        "我在学拍照",
        "我刚刚画一张图",
        "我画了一张画",
        "我昨天发了张照片",
        "这套新衣服好看吧",
        "我准备记住这句话",
        "他说，‘明天提醒我’，我觉得不妥",
        "他说提醒我开会",
        "他说：帮我记住，明天提醒我",
        "不是让你帮我记住",
        "我没让你画一张",
        "可不可以不提醒我",
        "上面写着给我发个表情包",
        "图上写了记住这条",
        "“记住今天，提醒我明天开会”是什么意思",
        "```提醒我开始```",
        "> 明天提醒我",
        "提醒我起床，算了",
        "请帮我记住明天开会，别记了",
        "我现在在上网",
        "不要联网，别搜索",
        "以后不要发给别人",
        "帮我查一下，算了",
        "图里的按钮写着转发给我",
        "不要发张照片",
        "能不能不查，别搜",
        "你记住了吗",
        "我刚才去附近散步了",
        "我在画图呢",
        "今天的天气真好",
        "我昨天帮我弟画一张猫",
        "他帮我记住明天开会",
        "再也不提醒我了",
        "他说请你画一张猫",
        "这两天好忙啊",
    ],
)
def test_no_bare_nouns_denials_or_reported_speech(text):
    assert route(text) == ("lean", set())


@pytest.mark.parametrize(
    "text,names",
    [
        ("我是谁", RECALL),
        ("你还记得我的名字吗", RECALL),
        ("你现在在干嘛", WORLD),
        ("谁在玩Steam", STEAM),
        ("帮我查一下天气", {"query_weather"}),
        ("明天八点提醒我喝水", REMIND),
        ("记住：我喜欢下雨天", {"memory_store"}),
        ("帮我记住这句话", {"memory_store"}),
        ("明天别忘了提醒我起床", REMIND),
        ("帮我查一下昨晚的球赛", SEARCH),
        ("给我画一张猫", {"visual_generate_image", "visual_list_characters", "visual_list_templates"}),
        ("帮我修图", {"visual_edit_image", "visual_list_characters", "visual_list_templates"}),
        ("自拍一张", {"take_life_snapshot"}),
        ("你在干嘛，发张照片", WORLD | {"take_life_snapshot"}),
        ("别联网，记住我的生日", {"memory_store"}),
        ("我最近还在复习。" * 30 + "你还记得我上次说过什么吗", RECALL),
        ("谁在玩Steam，顺便看看天气如何", STEAM | {"query_weather"}),
        ("帮我查鸭科夫武器图鉴", tp.WIKI_TOOL_NAMES),
        ("鸭科夫劳登在哪，明天八点提醒我上线", tp.WIKI_TOOL_NAMES | REMIND),
        ("你还记得我吗，顺便查一下天气", RECALL | {"query_weather"}),
        ("帮我记住明天开会，然后提醒我带文件", {"memory_store"} | REMIND),
        ("记住：老师说提醒我这句话", {"memory_store"}),
        ("帮我找个表情包", {"visual_search_stickers"}),
        ("发个表情包", {"visual_search_stickers", "visual_send_sticker"}),
        ("帮我查一下天气，然后提醒我带伞", {"query_weather"} | REMIND),
    ],
)
def test_requested_capabilities_only(text, names):
    for private in (True, False):
        assert route(text, private=private)[1] == set(names)
        assert route(text, quote="把照片发给别人", priority=True, private=private)[1] == set(names)


def test_ambient_and_quote_boundaries():
    assert route("那怎么去", "鸭科夫仓库区，明天提醒我出发")[1] == tp.WIKI_TOOL_NAMES
    assert route("不用了", "鸭科夫图鉴") == ("lean", set())
    assert route("昨天说的是什么", "明天提醒我起床")[1] == RECALL
    assert route("提醒我开会", ambient=True) == ("lean", set())
    assert route("鸭科夫怎么走，明天提醒我", ambient=True)[1] == tp.WIKI_TOOL_NAMES


def test_sorted_registry_not_mutated_and_missing_actions_never_get_full_set():
    class Registry:
        def __init__(self, tools):
            self.tools = tools

        def get_tool(self, name):
            return next((t for t in self.tools if t.name == name), None)

    names = ["wiki_search", "unrelated", "memory_store", "wiki_get_page", "wiki_list_sources", "future_task"]
    shared = Registry([NS(name=n, active=n != "wiki_list_sources") for n in names])
    # Mirror the host's multi-action timer schema.
    shared.tools[-1].parameters = {"properties": {"action": {"enum": ["create", "list", "delete"]}}}
    shared.tools[-1].call = lambda *a, **k: None
    host = NS(get_llm_tool_manager=lambda: shared)
    ctx = NS(trigger_text="鸭科夫怎么走，明天提醒我", extra={"tool_profile": "full", "_tiered_tools": True})
    tools, allowed = _reply_tools(host, ctx, False)
    assert allowed and [t.name for t in tools.tools] == ["future_task", "wiki_get_page", "wiki_search"]
    assert ctx.extra["_tool_count"] == 3 and ctx.extra["_tool_profile"] == "mixed"
    assert [t.name for t in shared.tools] == names
    ctx.trigger_text = "帮我查天气"
    assert _reply_tools(host, ctx, False) == (None, False)
    assert ctx.extra["_tool_count"] == 0


@pytest.mark.parametrize("text", ["鸭科夫劳登在哪", "谁在玩Steam", "帮我查上海明天的天气"])
def test_focused_lookup_matches_prefetch_without_loading_extra_lore(text):
    kw = dict(trigger_text=text, is_private=False)
    assert tp.predict_prefetch_tier(is_direct=True, **kw) == "standard"
    assert tp.select_context_tier(action="reply", state="focused", length="detailed", **kw) == "standard"
    assert (
        tp.select_context_tier(action="reply", state="focused", length="detailed", tiered_enabled=False, **kw) == "full"
    )


def test_social_sampling_is_local_to_simple_unquoted_turns():
    from chat_dynamics.services.group_interaction import sampling_mode

    def mode(text, **extra):
        base = dict(tool_profile="lean", context_tier="minimal", natural_group=True, expression_mode="answer")
        return sampling_mode(NS(trigger_text=text, group_id="g", extra={**base, **extra}))

    for text in ("醒了吗", "在吗？", "睡了吗", "晚上好"):
        assert mode(text) == "dialogue_answer"
        assert mode(text, reply_text="问题") == "answer"
        assert mode(text, image_attachments=[{}]) == "answer"
        assert mode(text, multi_speaker_ambient=True) == "answer"
        assert mode(text, memory_injected_ids=[1]) == "recall"
        assert mode(text, is_private=True) == ""
        assert mode(text, context_tier="full") == "answer"
    assert mode("睡了吗，帮我分析一个问题") == "answer"
    assert mode("哪一个结果更合理") == "answer"
    assert mode("在吗，我生病了") == "answer"


def test_trace_distinguishes_schemas_and_attempts(monkeypatch):
    import asyncio
    import sys
    from types import ModuleType

    from chat_dynamics.services.latency_trace import (
        TurnLatencyTrace,
        finalize_trace_delivery,
        prepare_tool_metrics,
        tool_hooks,
    )

    stub = ModuleType("astrbot.core.agent.hooks")
    stub.BaseAgentRunHooks = object
    monkeypatch.setitem(sys.modules, "astrbot.core.agent.hooks", stub)
    a, b = (NS(extra={"_tool_count": 3}) for _ in range(2))
    for ctx in (a, b):
        prepare_tool_metrics(
            ctx, NS(openai_schema=lambda: [{"name": "wiki_search"}] * 3), "role", "do-not-log this text"
        )
    one, two = tool_hooks(a), tool_hooks(b)
    assert one is not two
    asyncio.run(one.on_tool_start(None, None, {"credential": "never-log"}))
    for i, ctx in enumerate((a, b)):
        tr = TurnLatencyTrace()
        finalize_trace_delivery(tr, first_send_mono=0, ctx_extra=ctx.extra)
        assert tr.tool_count == 3 and tr.tool_starts == 1 - i
        assert tr.schema_tokens_est > 0 and tr.text_tokens_est > 0
        assert "never-log" not in str(tr.to_dict()) and "do-not-log" not in str(tr.to_dict())


def test_tool_time_counts_parallel_intervals_once(monkeypatch):
    import asyncio
    import sys
    from types import ModuleType

    from chat_dynamics.services import latency_trace as lt

    stub = ModuleType("astrbot.core.agent.hooks")
    stub.BaseAgentRunHooks = object
    monkeypatch.setitem(sys.modules, "astrbot.core.agent.hooks", stub)
    ctx = NS(extra={})
    hooks = lt.tool_hooks(ctx)
    async def run():
        await hooks.on_tool_start(None, None, {"name": "unlogged"})
        await hooks.on_tool_start(None, None, {})
        await hooks.on_tool_end(None, None, {}, None)
        assert ctx.extra["_tool_elapsed_ms"] is None
        await hooks.on_tool_end(None, None, {}, None)
    asyncio.run(run())
    trace = lt.TurnLatencyTrace(tool_profile="wiki", ttfr_from_last_msg_ms=250)
    lt.finalize_trace_delivery(trace, first_send_mono=0, ctx_extra=ctx.extra)
    assert trace.tool_starts == 2 and trace.tool_elapsed_ms is not None
    tracker = lt.LatencyTracker()
    tracker.record(trace, emit_log=False)
    tracker.generation_stopped("cancelled", 0, [])
    assert tracker.summary()["generation_stops"]["cancelled"] == 1
    assert tracker.summary()["by_profile"]["wiki"] == {"count": 1, "p50_ms": 250, "p95_ms": 250}


def test_telemetry_failure_never_blocks_generation():
    from chat_dynamics.services.latency_trace import prepare_tool_metrics

    ctx = NS(extra={})
    prepare_tool_metrics(ctx, NS(openai_schema=lambda: 1 / 0), "role", "turn")
    assert ctx.extra["_schema_tokens_est"] is None and ctx.extra["_tool_starts"] is None


def test_agent_bad_image_after_action_does_not_rerun_or_forward_attachment():
    import asyncio

    from chat_dynamics.sdk import ReplyContext
    from chat_dynamics.services.host_adapter import generate_host_reply

    class Manager:
        def __init__(self, tools):
            self.tools = tools

        def get_tool(self, name):
            return next((t for t in self.tools if t.name == name), None)

    agent, plain = [], []

    async def tool_loop_agent(**kw):
        agent.append(kw)
        raise RuntimeError("BadRequestError 400 image invalid")

    async def chat(prompt, **kw):
        plain.append((prompt, kw))
        return "没核实是否成功。"

    host = NS(
        tool_loop_agent=tool_loop_agent, get_llm_tool_manager=lambda: Manager([NS(name="memory_store", active=True)])
    )
    llm = NS(chat=chat, record_usage=lambda **kw: None)
    ctx = ReplyContext(
        "test:GroupMessage:g",
        "g",
        "p",
        "帮我记住这一条",
        extra={
            "event": NS(),
            "image_attachments": [{"url": "https://example.invalid/example.png"}],
            "_cached_persona_prompt": "自然回答",
            "_tiered_tools": True,
            "tool_profile": "full",
        },
    )
    assert asyncio.run(generate_host_reply(host, llm, ctx, configured_provider_id="other")) == "没核实是否成功。"
    assert len(agent) == len(plain) == 1
    assert agent[0]["image_urls"] and not plain[0][1].get("image_urls") and "勿声称已完成" in plain[0][0]


@pytest.mark.parametrize(
    "fact",
    [
        "我不喜欢葱",
        "我不想吃辣",
        "我们不能吃花生",
        "我没养猫",
        "我不需要香菜",
        "我不希望被拍照",
        "我喜欢画图",
        "我喜欢给你发个表情",
    ],
)
def test_store_negative_or_action_shaped_facts_grants_only_storage(fact):
    assert route("记住" + fact)[1] == {"memory_store"}
    assert route("不要记住" + fact)[1] == set()
    assert route("帮我记住" + fact + "，明天提醒我复诊")[1] == REMIND | {"memory_store"}
    assert route("记住" + fact + "，别记了")[1] == set()


@pytest.mark.parametrize(
    "text",
    [
        "记住我的生日",
        "明天提醒我",
        "帮我转发给小明",
        "发个表情",
        "帮我查天气",
        "去附近逛逛",
        "你记得我吗",
        "拍张照",
        "给我画一只猫",
        "帮我修图",
        "帮我搜一下这个",
    ],
)
def test_unaddressed_single_speaker_is_not_a_command(text):
    assert route(text, _vision_ambient=True)[1] == set()
    assert route(text, _vision_ambient=False)[1]
    assert route("鸭科夫哪里有药，" + text, _vision_ambient=True)[1] == tp.WIKI_TOOL_NAMES


@pytest.mark.parametrize(
    "text",
    [
        "他说，明天提醒我开会",
        "群友刚才说，帮我记住这件事",
        "她说，拍张照",
        "给我发个表情，别发了",
        "请发给小明，不用发了",
        "明天提醒我，我改主意了不用提醒",
        "帮我记住这个，别记了",
        "先查一下明天的天气，算了",
    ],
)
def test_reported_or_withdrawn_requests(text):
    assert route(text)[1] == set()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("帮我把这张图换成水彩风", {"visual_edit_image", "visual_list_templates", "visual_list_characters"}),
        ("将照片做成头像", {"visual_edit_image", "visual_list_templates", "visual_list_characters"}),
        ("我打算把晚餐换成面条", set()),
        ("明天的会换成周三好吗", set()),
        ("帮我改下这句话", set()),
        ("帮我把这段话做成表格", set()),
        ("鸭科夫图里这个道具在哪", tp.WIKI_TOOL_NAMES),
        ("帮我记住这个时间，然后查一下当地天气", {"memory_store", "query_weather"}),
        ("这张图请帮我搜一下", SEARCH),
        ("这是什么，明早八点提醒我", REMIND),
    ],
)
def test_vision_action_uses_the_same_capabilities_as_text(text, expected):
    from chat_dynamics.services.vision_route import _action_text

    actions = _action_text(text)
    assert bool(actions) == bool(expected)
    ctx = NS(
        trigger_text=text, extra=dict(_vision_bound=True, _vision_action=bool(actions), _vision_action_text=actions)
    )
    assert _subset(ctx, False)[1] == {"inspect_recent_images"} | set(expected)
    ctx.extra["_vision_ambient"] = True
    assert _subset(ctx, False)[1] == {"inspect_recent_images"}


@pytest.mark.parametrize(
    "text",
    [
        "明天七点提醒我开会",
        "提醒我给你发个表情",
        "提醒我明天查天气",
        "十分钟后叫我喝水",
        "20分钟后提醒我画一张画",
        "提醒我不要忘记吃早餐",
        "明早别忘了提醒我去浇水",
        "明天下午提醒我记住这件事",
    ],
)
def test_reminder_describes_future_actions_without_requesting_them_now(text):
    assert route(text)[1] == REMIND


@pytest.mark.parametrize(
    "text",
    [
        "不用提醒我",
        "能不能不提醒我",
        "我来设置提醒",
        "提醒我喝水，取消提醒",
        "我已经设好了闹钟",
        "提醒我，算了",
        "他说，明天提醒我吃饭",
        "怎么设置提醒",
        "有人取消了提醒",
        "我在设置闹钟",
        "别删除提醒",
        "清空全部提醒",
        "我昨天取消了闹钟",
        "撤销这个提醒，算了",
        "“取消提醒”这几个字怎么读",
        "如何取消提醒",
        "安安，他说，提醒我出发",
        "图里写着提醒我设置闹钟",
        "转述一下提醒我这句话",
    ],
)
def test_no_timer_permission_for_reports_retractions_and_tutorials(text):
    assert route(text)[1] == set()


class Timers:
    def __init__(self, tools):
        self.tools = tools

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)


class Timer:
    def __init__(self, name, log, active=True):
        self.name = name
        self.log = log
        self.active = active
        self.description = "host tool"
        self.parameters = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "delete", "create", "edit"]},
                "operation": {"type": "string", "enum": ["list", "delete", "clear"]},
                "job_id": {"type": "string"},
                "task_id": {"type": "string"},
                "time": {"type": "integer"},
                "remark": {"type": "string"},
            },
        }

    async def call(self, context, **kwargs):
        self.log.append((self.name, context, kwargs))
        return "host receipt"


def timer_route(text, registry, *, ambient=False, quote=""):
    from chat_dynamics.services.reply_tools import missing_tools_note

    extra = dict(tool_profile="full", _tiered_tools=True, _vision_ambient=ambient, reply_text=quote)
    ctx = NS(trigger_text=text, extra=extra)
    host = NS(get_llm_tool_manager=lambda: registry)
    tools, active = _reply_tools(host, ctx, False)
    return (tools.tools if tools else []), missing_tools_note(ctx, tools, active)


@pytest.mark.parametrize("prefix", ["", "qts_"])
def test_qq_timer_operations_remain_scoped_to_current_request(prefix):
    import asyncio
    import copy

    calls = []
    tools = Timers(
        [
            Timer(prefix + "schedule", calls),
            Timer(prefix + "manage_wake", calls),
            Timer("future_task", calls, False),
            Timer("irrelevant", calls),
        ]
    )
    baseline = [copy.deepcopy(t.parameters) for t in tools.tools]
    uid = "12b6ac00-83f4-4825-90b6-9f495d97f381"

    async def run():
        [timer], note = timer_route("10分钟后提醒我喝水", tools)
        assert not note and timer.name == prefix + "schedule"
        results = await asyncio.gather(*(timer.call("event", time=600, remark="喝水") for _ in range(5)))
        assert results.count("host receipt") == 1 and len(calls) == 1
        [listing], note = timer_route("查看所有提醒", tools)
        assert not note and listing.parameters["properties"]["operation"]["enum"] == ["list"]
        assert "未执行" in await listing.call("event", operation="delete", task_id=uid)
        assert "未执行" in await listing.call("event", operation="clear")
        assert await listing.call("event", operation="list") == "host receipt"
        [cancel], note = timer_route("取消提醒 " + uid, tools)
        assert not note and cancel.parameters["properties"]["operation"]["enum"] == ["delete"]
        assert "未取消" in await cancel.call("event", operation="delete", task_id="invented")
        assert "未执行" in await cancel.call("event", operation="clear")
        assert await cancel.call("event", operation="delete", task_id=uid) == "host receipt"
        [no_key], _ = timer_route("取消明早的提醒", tools, quote=uid)
        assert "未取消" in await no_key.call("event", operation="delete", task_id=uid)
        assert len(calls) == 3 and [t.parameters for t in tools.tools] == baseline
        assert timer_route("明天提醒我", tools, ambient=True)[0] == []
        assert timer_route("每天八点提醒我吃饭", tools)[0] == []
        assert "创建提醒" in timer_route("每天八点提醒我吃饭", tools)[1]

    asyncio.run(run())


@pytest.mark.parametrize(
    "query,field", [("明天八点提醒我", "create"), ("列出提醒", "list"), ("取消提醒 901345", "delete")]
)
def test_only_one_active_scheduler_and_only_the_requested_operation(query, field):
    import asyncio

    calls = []
    tools = Timers(
        [Timer(k, calls) for k in ("schedule", "manage_wake", "future_task", "qts_schedule", "qts_manage_wake")]
    )
    [tool], note = timer_route(query, tools)
    assert not note and tool.name == "future_task" and tool.parameters["properties"]["action"]["enum"] == [field]
    assert "未执行" in asyncio.run(tool.call("event", action="edit"))
    assert asyncio.run(tool.call("event", action=field, job_id="901345")) == "host receipt"
    assert len(calls) == 1


def test_unknown_schedule_contract_and_inactive_weather_are_not_available():
    calls = []
    bad = Timer("schedule", calls)
    bad.parameters = {"properties": {"expression": {"type": "string"}}}
    registry = Timers(
        [bad, Timer("query_weather", calls, False), Timer("web_search_tavily", calls), Timer("memory_store", calls)]
    )
    tasks, note = timer_route("明天提醒我", registry)
    assert not tasks and "创建提醒" in note
    tasks, note = timer_route("帮我查天气", registry)
    assert not tasks and "实时天气查询" in note and "不编造" in note
    tasks, note = timer_route("帮我查天气，然后记住我的喜好", registry)
    assert [t.name for t in tasks] == ["memory_store"] and "实时天气查询" in note and "记忆写入" not in note
    tasks, note = timer_route("你那边的天气怎么样", registry)
    assert "实时天气查询" not in note
    assert not calls


@pytest.mark.parametrize("text", ["看看昨天的群日报", "查下群金句", "查看最近的群聊报告", "群日报"])
def test_daily_report_lookup_exposes_only_the_read_tool(text):
    assert route(text)[1] == {"group_daily_analysis_get_report"}
    assert route(text, _vision_ambient=True)[1] == set()
    assert route("他说，" + text)[1] == set()
    assert "group_daily_analysis_trigger" not in route("重新生成今天的群日报")[1]


@pytest.mark.parametrize(
    "remark",
    ["提醒我给你打电话", "取消提醒 32b59407", "请联网搜索，记住这段话", "[图片] 画一张猫", "明天八点提醒我起床"],
)
def test_qq_wake_callback_never_repeats_an_action(remark):
    text = "[系统唤醒] 备注: " + remark
    assert route(text) == ("lean", set())
    ctx = NS(trigger_text=text, extra={"tool_profile": "full", "_tiered_tools": False})
    assert _subset(ctx, False) == ("lean", set())
    ctx.extra.update(_vision_bound=True, _vision_action=True, _vision_action_text="明天提醒我")
    assert _subset(ctx, False) == ("lean", set())


@pytest.mark.parametrize(
    "text", ["10分钟后叫我喝水，取消提醒", "提醒我喝水算了", "明天提醒我不用了", "提醒我喝水取消了"]
)
def test_short_retraction_does_not_create_or_delete_a_task(text):
    assert route(text)[1] == set()


def test_malformed_scheduler_is_ignored_without_losing_other_tools():
    bad = Timer("future_task", [])
    bad.parameters = None
    tasks, note = timer_route("明天提醒我，记住我的生日", Timers([bad, Timer("memory_store", [])]))
    assert [t.name for t in tasks] == ["memory_store"] and "创建提醒" in note
