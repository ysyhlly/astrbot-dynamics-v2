"""Exercise the schemas and callbacks passed to a 4.30-style host."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ToolCapability, get_hub
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.reply_tools import _reply_tools, list_tool_capabilities
from chat_dynamics.services.tool_profiles import select_tool_profile


class Registry:
    def __init__(self, tools):
        self.tools = tools

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)


class Host:
    def __init__(self, *names):
        self.registry = Registry([NS(name=name, active=True) for name in names])
        self.provider_manager = NS(llm_tools=NS(get_full_tool_set=lambda: self.registry))
        self.calls = []

    async def tool_loop_agent(self, *, tools=None, prompt, event, **kwargs):
        self.calls.append(([t.name for t in getattr(tools, "tools", [])], prompt, kwargs))
        return NS(completion_text="已核对")

    async def chat(self, prompt, **kwargs):
        self.calls.append(([], prompt, kwargs))
        return "无法核实"

    def record_usage(self, **kwargs):
        pass


def turn(text, group="g", **flags):
    origin = f"qq:GroupMessage:{group}"
    profile = select_tool_profile(action="reply", state="casual", length="normal", is_private=False, trigger_text=text)
    extra = dict(event=NS(unified_msg_origin=origin, get_sender_id=lambda: "s"), tool_profile=profile, _tiered_tools=True)
    return ReplyContext(origin, group, "p", text, sender_id="s", extra={**extra, **flags})


def generate(host, ctx):
    asyncio.run(generate_host_reply(host, host, ctx, configured_provider_id="test"))
    return host.calls[-1]


@pytest.mark.parametrize("text", ["查一下本群的群规", "搜索群记忆", "搜索一下群公告", "帮我查下我们群的入群须知"])
def test_generated_schemas(text):
    host = Host("astr_kb_search", "web_search", "memory_recall", "query_group_chronicle")
    expected = ["memory_recall", "query_group_chronicle"] if "记忆" in text else ["astr_kb_search"]
    assert generate(host, turn(text))[0] == expected
    assert generate(host, turn("帮我查一下昨晚的球赛"))[0] == ["web_search"]


@pytest.mark.parametrize("text", [
    "Search the web for our group rules", "搜索本群群规", "搜索群记忆", "上网查一下谁提到过我", "联网搜索群里定了什么",
    "搜一下/补课", "搜索事件线", "联网查群公告，再帮我查天气", "搜一下“群规”",
    "查一下我们的群聊记录", "帮我找群里的攻略", "搜索一下知识库", "谁提到过我，帮我查一下",
])
@pytest.mark.parametrize("tiered", [True, False])
def test_no_web_fallback(text, tiered):
    host = Host("web_search", "query_weather", "wiki_search", "external", "send_message_to_user")
    assert generate(host, turn(text, _tiered_tools=tiered))[0] == []


def test_scoped_knowledge_filters_unbound_results_and_never_reuses_evidence():
    host = Host("web_search", "astr_kb_search")
    seen = []

    async def retrieve(**params):
        seen.append(params)
        return {"context_text": "全量不可见", "results": [
            {"kb_name": "rules-g", "content": "周三开会", "doc_name": "机密路径"},
            {"kb_id": "rules-h", "content": "周五开会"},
            {"kb_name": "other", "content": "不可见"},
        ]}

    host.kb_manager = NS(retrieve=retrieve)
    host.get_config = lambda *, umo: dict(kb_names=["rules-" + umo[-1]], kb_final_top_k=2, kb_dense_weight=0.3)
    for group, good, bad in [("g", "周三", "周五"), ("h", "周五", "周三")]:
        ctx = turn("查一下群公告", group, reply_text="不要发送的引文")
        tools, prompt, _ = generate(host, ctx)
        assert not tools and good in prompt and "证据" in prompt
        assert not any(t in prompt for t in (bad, "不可见", "机密路径", "rules-"))
        assert good not in str(ctx.extra)
        assert seen[-1] == dict(query="查一下群公告", kb_names=["rules-" + group], top_m_final=2, top_k_fusion=20, dense_weight=0.3)
    for flags in (dict(_vision_ambient=True), dict(decision={"action": "close"}), dict(event=NS(unified_msg_origin="qq:GroupMessage:h"))):
        assert "周三" not in generate(host, turn("搜索群规", **flags))[1]
    host.get_config = lambda *, umo: {}
    assert "无法使用" in generate(host, turn("搜索群规"))[2]["system"]
    assert len(seen) == 2


@pytest.fixture
def handle():
    h = get_hub().register_extension("test_delivery", "1")
    yield h
    h.dispose()


def test_reload_cleanup_and_idempotent_unregister():
    hub = DynamicsHub()
    first = hub.register_extension("one", "1")
    spec = ToolCapability("ticket", "工单", ("工单",))
    off = first.register_tool(spec)
    second = hub.register_extension("one", "2")
    assert first.disposed and not hub.tool_capabilities.snapshot()
    second.register_tool(spec)
    off()
    assert "ticket" in hub.tool_capabilities.snapshot()
    with pytest.raises(RuntimeError):
        first.register_tool(spec)
    with pytest.raises(ValueError):
        hub.register_extension("other", "1").register_tool(spec)
    hub.reset()
    assert not hub.tool_capabilities.snapshot() and second.disposed


def test_read_discovery_keeps_host_permission_guard_and_private_metadata(handle):
    host = Host("mcp_delivery", "expensive", "web_search", "raw")
    key = "mcp_servers/SECRET/tools/delivery"
    guarded = []

    async def call(context, **kwargs):
        guarded.append(kwargs)
        return "host permission denied"

    item = host.registry.tools[0]
    item.call = host.registry.tools[1].call = call
    item.resource_ref = NS(key=key)
    handle.register_tool(ToolCapability("mcp_delivery", "物流查询", ("快递",), description="SECRET",
        examples=("查询物流",), resource_key=key))
    handle.register_tool(ToolCapability("expensive", "物流查询", ("物流",), cost="high"))
    ctx = turn("查一下包裹到哪了")
    assert generate(host, ctx)[0] == ["mcp_delivery"]
    scoped = _reply_tools(host, ctx, False)[0].tools[0]
    assert scoped is not item and asyncio.run(scoped.call(None, number="X")) == "host permission denied"
    assert guarded == [{"number": "X"}]
    rows = [r for r in list_tool_capabilities(host) if r["source"] != "host"]
    assert len(rows) == 2 and rows[1]["source"] == "mcp" and "SECRET" not in str(rows)
    item.active = False
    assert generate(host, ctx)[0] == ["expensive"]
    assert "未执行" in asyncio.run(scoped.call(None))


@pytest.mark.parametrize("text", [
    "他说，帮我删除工单", "“删除工单”", "怎么删除工单", "我删除工单", "帮我删除工单，算了",
    "不要删除工单", "帮我删除工单，别删了", "帮我删除工单，停下", "查询工单", "[系统唤醒] 删除工单",
    "图里写着删除工单", "提醒我删除工单", "帮我删除工单，别说了",
])
def test_write_never_inferred(handle, text):
    host = Host("ticket_remove")
    host.registry.tools[0].call = lambda *a: None
    handle.register_tool(ToolCapability("ticket_remove", "删除工单", ("工单",), access="write",
        operations=("删除",), authorize=lambda *_: True))
    assert generate(host, turn(text, reply_text="帮我删除工单"))[0] == []


def test_write_authorized_again_before_execution_and_invalidated_on_dispose(handle):
    host = Host("ticket_remove")
    calls = []

    async def call(context, **kwargs):
        calls.append(kwargs)
        return "ok"

    host.registry.tools[0].call = call
    policy = dict(name="ticket_remove", purpose="删除工单", keywords=("工单",), access="write", operations=("删除",))
    off = handle.register_tool(ToolCapability(**policy))
    ctx = turn("请删除工单123")
    assert generate(host, ctx)[0] == []
    off()
    handle.register_tool(ToolCapability(**policy, authorize=lambda s, args: s.sender_id == "s" and
                         (args is None or args == {"ticket": "123"})))
    assert generate(host, turn(ctx.trigger_text, _vision_ambient=True))[0] == []
    tool = _reply_tools(host, ctx, False)[0].tools[0]
    assert "未执行" in asyncio.run(tool.call(None, ticket="321"))
    assert asyncio.run(tool.call(None, ticket="123")) == "ok"
    assert "未执行" in asyncio.run(tool.call(None, ticket="123"))
    stale = _reply_tools(host, ctx, False)[0].tools[0]
    handle.dispose()
    assert "未执行" in asyncio.run(stale.call(None, ticket="123"))
    assert calls == [{"ticket": "123"}]


def test_external_requires_consent_available_acl_and_matching_resource(handle):
    host = Host("lookup", "web_search")
    tool = host.registry.tools[0]
    tool.call = lambda *_: None
    tool.resource_ref = NS(key="mcp_servers/s/tools/lookup")
    allowed = False

    async def check(context):
        assert context.context.event.get_sender_id() == "s"
        return None if allowed else "denied"

    tool.check_permission = check
    handle.register_tool(ToolCapability("lookup", "查库存", ("库存",), egress="external",
        authorize=lambda scope, args: True, available=lambda scope: scope.group_id == "g",
        resource_key=tool.resource_ref.key))
    assert generate(host, turn("联网查一下库存"))[0] == []
    allowed = True
    assert generate(host, turn("联网查一下库存"))[0] == ["lookup"]
    assert generate(host, turn("联网查一下库存", "h"))[0] == []
    assert generate(host, turn("查一下库存"))[0] == []
    assert generate(host, turn("联网查一下本群库存"))[0] == []
    tool.resource_ref.key = "mcp_servers/other/tools/lookup"
    assert generate(host, turn("联网查一下库存"))[0] == []


def test_host_kb_filters_mixed_identity_and_rechecks_config():
    host = Host("astr_kb_search", "web_search")
    names = ["local-rules", "missing", "wrong"]
    host.get_config = lambda *, umo: {"kb_names": names}
    seen = []

    async def lookup(name):
        async def ep():
            return NS(api_base="http://localhost:8085/v1")

        async def rp():
            return None

        if name == "missing":
            return None
        return NS(kb=NS(kb_name="local-rules", kb_id="id-01"), get_ep=ep, get_rp=rp)

    async def retrieve(**params):
        seen.append(params["kb_names"])
        if len(seen) == 2:
            names.clear()
        return {"results": [
            {"kb_name": "other", "kb_id": "id-01", "content": "bad-name"},
            {"kb_name": "local-rules", "kb_id": "wrong-id", "content": "bad-id"},
            {"kb_id": "id-01", "content": "正确来源"},
        ]}

    host.kb_manager = NS(get_kb_by_name=lookup, retrieve=retrieve)
    tools, prompt, _ = generate(host, turn("查一下群规"))
    assert not tools and "正确来源" in prompt and "bad-" not in prompt
    assert "正确来源" not in generate(host, turn("查看群公告"))[1]
    assert seen == [["local-rules"], ["local-rules"]]


def test_no_external_provider_and_no_remote_embeddings():
    host = Host("web_search", "astr_kb_search")
    host.llm_generate = host.chat
    remote = NS(api_base="https://example.invalid/v1")
    local = NS(api_base="http://localhost:8085/v1")
    host.get_provider_by_id = lambda _: remote
    answer = asyncio.run(generate_host_reply(host, host, turn("查一下群规"), configured_provider_id="test"))
    assert "本地" in answer and not host.calls
    host.get_provider_by_id = lambda _: local
    seen = []

    async def lookup(name):
        async def ep():
            return remote
        return NS(get_ep=ep)

    async def retrieve(**params):
        seen.append(params)

    host.kb_manager = NS(get_kb_by_name=lookup, retrieve=retrieve)
    host.get_config = lambda *, umo: {"kb_names": ["one"]}
    tools, prompt, kwargs = generate(host, turn("查一下群规"))
    assert not tools and not seen and kwargs["chat_provider_id"] == "test" and "无法使用" in kwargs["system_prompt"]
