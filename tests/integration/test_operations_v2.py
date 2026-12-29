"""Cross-module acceptance. Uses real plugin entrypoints and a synthetic AstrBot session."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as Obj

import pytest

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import ReplyContext, TurnEvent, reset_hub
from chat_dynamics.sdk.member_preferences import get_preferences
from chat_dynamics.services import host_adapter, media_intake, onboarding
from chat_dynamics.services.console_ops import load_full_core_config
from chat_dynamics.services.reply_tools import _reply_tools
from dynamics_memory.main import DynamicsMemoryPlugin

GROUP = "east:GroupMessage:123"
PREFIX = "/api/dynamics/core/"


def provider(pid="offline", url="http://127.0.0.1:8111/v1"):
    return Obj(provider_config=dict(model="reader", id=pid, api_base=url, enable=True), client=Obj(base_url=url))


def fake_context():
    registry = {"offline": provider()}
    return Obj(get_all_providers=lambda: list(registry.values()), get_provider_by_id=registry.get,
               get_current_chat_provider_id=lambda umo: "offline", registry=registry,
               platform_manager=Obj(platform_insts=[]))


class Plain:
    def __init__(self, text):
        self.text = text


class At:
    def __init__(self, qq):
        self.qq = qq


class Event:
    def __init__(self, text, who="one", *, room=GROUP, mid=None, admin=False, mention=""):
        self.message_str = text
        self.unified_msg_origin = room
        self.message_obj = Obj(message_id=mid or "test-" + str(id(self)), message=[Plain(text)])
        self.user, self.admin = who, admin
        if mention:
            self.message_obj.message.insert(0, At(mention))
        self.sent, self.stopped = [], False

    def get_messages(self):
        return self.message_obj.message

    def get_group_id(self):
        return self.unified_msg_origin.split(":")[-1].split("_")[-1]

    def get_sender_id(self):
        return self.user

    def get_self_id(self):
        return "bot"

    def get_sender_name(self):
        return "participant"

    def is_admin(self):
        return self.admin

    def is_stopped(self):
        return self.stopped

    def stop_event(self):
        self.stopped = True

    def should_call_llm(self, value):
        self.suppressed = value

    def plain_result(self, text):
        return text

    async def send(self, text):
        self.sent.append(text)


@pytest.fixture
def core(tmp_path):
    reset_hub()
    plugin = ChatDynamicsPlugin(fake_context(), {"takeover_groups": [GROUP]}, data_dir=tmp_path)
    yield plugin
    asyncio.run(plugin.terminate())
    reset_hub()


def request(core, route, body=None, *, code=200, query=None):
    status, value = asyncio.run(core.web_host.dispatch_http(
        "GET" if body is None else "POST", PREFIX + route, body=body, query=query))
    assert status == code, value
    return value


def command(fn, event):
    async def invoke():
        return [item async for item in fn(event)]
    return asyncio.run(invoke())


def test_cold_host_defers_idle_without_breaking_reload(tmp_path, monkeypatch):
    from chat_dynamics import main
    from chat_dynamics.services.ingress import host_starting

    context = fake_context()
    context.provider_manager = Obj(inst_map={})
    assert host_starting(context)
    monkeypatch.setattr(main.filter, "on_astrbot_loaded", lambda: lambda fn: fn, raising=False)

    async def run():
        core = ChatDynamicsPlugin(context, {}, data_dir=tmp_path / "boot")
        try:
            await core.initialize()
            assert core._idle_task is None
            context.provider_manager.inst_map["offline"] = context.registry["offline"]
            await core.on_host_ready()
            first = core._idle_task
            assert first is not None
            await core.on_host_ready()
            assert first is core._idle_task
        finally:
            await core.terminate()
        await core.on_host_ready()
        assert core._idle_task is None
        assert not host_starting(context)
        reloaded = ChatDynamicsPlugin(context, {}, data_dir=tmp_path / "reload")
        try:
            assert reloaded._idle_task is not None
        finally:
            await reloaded.terminate()

    reset_hub()
    asyncio.run(run())
    reset_hub()


def test_launch_detect_preview_confirm_persist_undo(core):
    data = request(core, "launch")
    assert data["recommended"] == "light" and data["pools"]["chat"][0]["local"]
    health = request(core, "health")
    assert {"missing_jev", "missing_rerank"} <= {row["code"] for row in health["warnings"]}
    before = load_full_core_config(core.scheduler)
    payload = {"mode": "standard", "group": "east:GroupMessage:456", "chat": "offline"}
    draft = request(core, "launch/preview", payload)
    assert load_full_core_config(core.scheduler) == before
    request(core, "launch/apply", payload, code=400)
    ready = dict(payload, confirm=True, revision=draft["revision"])
    request(core, "launch/apply", {**ready, "group":"*"}, code=400)
    request(core, "launch/apply", {**ready, "group":"789"}, code=400)
    updated = request(core, "launch/apply", ready)
    assert updated["previous"]["revision"] == draft["revision"]
    assert core.scheduler.decider.backend == "llm" and core.scheduler.decider.decision_llm_provider == "offline"
    assert core.scheduler.config.takeover_groups == [GROUP, "east:GroupMessage:456"]
    assert core.scheduler.config.routing_backend == "llm"
    request(core, "launch/apply", ready, code=400)
    request(core, "launch/undo", ready)
    assert load_full_core_config(core.scheduler) == before
    request(core, "launch/undo", ready, code=400)


def test_one_chat_only_direct_no_unsolicited_model_calls(core):
    draft = request(core, "launch/preview", {"mode":"light"})
    request(core, "launch/apply", {"mode":"light", "revision":draft["revision"], "confirm":True})
    assert not core.scheduler.router.enabled
    assert core.scheduler.config.presence_knob == "ghost"
    assert not core.scheduler.decider.semantic_completion_enabled
    assert core.scheduler.config.takeover_groups == [GROUP]
    assert not core.scheduler.config.private_chat_enabled
    request(core, "launch/preview", {"mode":"enhanced"}, code=400)


def test_untrusted_local_fallback_is_not_used(core):
    context = core.context
    context.registry["remote"] = provider("remote", "https://example.invalid/v1")
    context.get_config = lambda **kw: {"provider_settings":{"fallback_chat_models":["remote"]}}
    calls = []

    async def chat(**kwargs):
        calls.append(kwargs["chat_provider_id"])
        raise RuntimeError("offline")

    context.llm_generate = chat
    draft = request(core, "launch/preview", {"mode":"local"})
    request(core, "launch/apply", {"mode":"local", "confirm":True, "revision":draft["revision"]})
    with pytest.raises(RuntimeError):
        asyncio.run(core.handle.llm.chat("test", umo=GROUP, call_type="decision"))
    assert calls == ["offline"]
    context.registry["offline"] = provider("offline","https://example.invalid/v1")
    with pytest.raises(ValueError, match="on-device"):
        asyncio.run(core.handle.llm.chat("test", umo=GROUP))
    assert calls == ["offline"]
    request(core, "launch/preview", {"mode":"local", "chat":"remote"}, code=400)


def test_explicit_group_work_never_uses_agent(core):
    create = Event("/群事务 创建 报名 测试会 限2人", mid="c1")
    assert "测试会" in command(core.cmd_affairs, create)[0]
    assert create.stopped
    msg = Event("帮我创建周五晚上八点开黑的报名表", mention="bot", mid="c2")
    asyncio.run(core.on_message(msg))
    assert msg.stopped and "开黑" in msg.sent[0]
    assert not command(core.cmd_affairs, Event("群事务 列表", room="west:GroupMessage:123"))
    publish = Event("/群资料 发布 群规|第二条|请勿刷屏|管理组会议|长期 确认", admin=True, mid="c3")
    assert "已确认" in command(core.cmd_handbook, publish)[0]
    query = Event("查一下本群的群规第二条", mention="bot")
    asyncio.run(core.on_message(query))
    assert query.stopped and "请勿刷屏" in query.sent[0]
    board = request(core, "group-work", query={"umo": GROUP})
    assert board["affairs"]["total"] == 2 and board["handbook"]["active"] == 1
    request(core, "group-work", query={"umo": "west:GroupMessage:123"}, code=400)
    request(core, "group-work", query={"umo": "east:FriendMessage:123"}, code=400)
    core.scheduler.config.shadow_mode = True
    assert not command(core.cmd_handbook, Event("/群资料 查询 群规第二条"))
    request(core, "group-work", query={"umo": GROUP}, code=400)


def test_preferences_real_consent_path_and_cache(core, tmp_path):
    memory = DynamicsMemoryPlugin(core.context, data_dir=tmp_path / "memory")
    try:
        msg = Event("不要记录我的个人经历", mention="bot", mid="preference-1")
        asyncio.run(core.on_message(msg))
        assert msg.stopped and "已关闭" in msg.sent[0]
        assert not get_preferences(GROUP, "one")["remember"]
        assert get_preferences(GROUP, "two")["remember"]
        assert get_preferences("west:GroupMessage:123", "one")["remember"]
        assert not asyncio.run(memory.memory_store(Event("记住我"), "不应写入"))["ok"]
        assert "关闭" in command(core.cmd_preferences, Event("/群间偏好 游戏通知 关", mid="preference-2"))[0]
        assert not get_preferences(GROUP, "one")["steam"]
        asyncio.run(memory.runtime._on_turn_ingested(TurnEvent(GROUP, "123", "one", "成员", "禁止采集")))
        assert memory.store.fetchone("SELECT COUNT(*) AS n FROM evidence")["n"] == 0
        command(core.cmd_preferences, Event("群间偏好 记忆 开", mid="preference-3"))
        asyncio.run(memory.runtime._on_turn_ingested(TurnEvent(GROUP, "123", "one", "成员", "可以采集")))
        assert memory.store.fetchone("SELECT COUNT(*) AS n FROM evidence")["n"] == 1
        assert request(core, "quality-sample")["items"] == []
    finally:
        memory.runtime.dispose()


def test_usage_and_models_revisioned_endpoints(core):
    usage = request(core, "usage-policy")
    payload = {"settings": {**usage["settings"], "per_umo": {"tokens":50,"cost":0}},
               "revision":usage["revision"],"confirm":True}
    request(core, "usage-policy", payload)
    request(core, "usage-policy", payload, code=400)
    core.web_host.usage_policy.note_message(GROUP, "1")
    core.web_host.usage_policy.note_message(GROUP, "1")
    core.handle.llm.record_usage(umo=GROUP, total_tokens=55, provider_id="offline", background=True)
    report = request(core,"usage-policy",query={"umo":GROUP})["report"]
    assert report["summary"]["messages"] == 1 and report["summary"]["calls"] == 1
    assert report["budgets"]["umo"]["state"] == "paused"
    models = request(core, "local-models")
    update = {"profiles":[{"provider_id":"lab","model":"sample","port":9191,"capabilities":["text"]}],
              "revision":models["revision"],"confirm":True}
    assert request(core, "local-models", update)["profiles"][0]["port"] == 9191
    request(core, "local-models", update, code=400)
    assert not core.scheduler.config.reply_provider


def test_media_not_a_command_and_only_ephemeral(core):
    event = Event("不要主动找我聊天", mention="bot")
    event.message_obj.message = [At("bot"), {"type":"file","name":"document.txt","data":b"hello"}]
    assert media_intake.has_media(event)
    assert "文字" in command(core.cmd_preferences, event)[0]
    assert get_preferences(GROUP,"one")["proactive"]
    ctx = ReplyContext(GROUP,"123","p","请总结",sender_id="one",extra={"_untrusted_media":True,"event":event})
    assert _reply_tools(core.context,ctx,False) == (None,False)
    assert "暂时读不到" in asyncio.run(host_adapter.generate_host_reply(
        core.context,core.handle.llm,ctx,configured_provider_id="offline"))
    assert "user_prompt" not in ctx.extra["_rl_rollout"]


def test_launch_undo_cannot_overwrite_new_settings(core):
    options = {"mode":"light"}
    plan = onboarding.plan(core.web_host, options)
    options.update(revision=plan["revision"], confirm=True)
    request(core, "launch/apply", options)
    request(core, "config", {"presence_knob":"lively"})
    request(core, "launch/undo", options, code=400)
    assert core.scheduler.config.presence_knob == "lively"


@pytest.mark.parametrize("phrase", ["我错过了什么？", "What did I miss?"])
def test_direct_catchup_delivered_locally_with_evidence(core, tmp_path, phrase):
    import time

    from dynamics_memory.models import EvidenceTurn

    memory = DynamicsMemoryPlugin(core.context, data_dir=tmp_path / "memory")
    generated, delivered = [], []

    async def generate(*args):
        generated.append(True)
        return "不得生成猜测"

    async def send(umo, gid, text, meta):
        assert umo == GROUP and gid == "123"
        delivered.append(text)
        return [str(len(delivered))]

    async def run():
        sc = core.scheduler
        sc._reply_generator, sc._segment_sender = generate, send
        sc.runtime_tuning["semantic_completion_enabled"] = False
        memory.store.add_evidence(EvidenceTurn(umo=GROUP, group_id="123", sender_id="two", persona_id="p",
            text="We decided to meet on Friday", message_id="m1", timestamp=time.time()-60))
        e = Event(phrase, mention="bot", mid="request")
        await sc.ingest_message(umo=GROUP, group_id="123", user_id="one", sender_name="One", text=phrase,
                                msg_id="request", mentioned_users=["bot"], bot_id="bot", persona_id="p",
                                event=e, immediate=True)
        assert not generated
        text = "".join(delivered)
        assert "Friday" in text and "ev:" in text and "猜测" not in text, text
        assert len(delivered) == 1
        assert all("Friday" not in node.text for node in sc._sessions[GROUP].dag.nodes.values() if node.is_bot)

    try:
        asyncio.run(run())
    finally:
        memory.runtime.dispose()
