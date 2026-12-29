"""Synthetic, network-free checks of the upstream-only image reply permission."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from PIL import Image

from chat_dynamics.models import ConversationNode, CoreConfig, RoutingResult
from chat_dynamics.sdk import DynamicsHub, ReplyContext
from chat_dynamics.sdk import model_profiles as profiles
from chat_dynamics.services import astra_vision as astra
from chat_dynamics.services import host_gateway_binding as gateway
from chat_dynamics.services import image_intent, vision_route
from chat_dynamics.services.console_ops import get_config_schema_manager
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.image_context import prepare_reply_image_context

PID = "custom-vision"
BASE = "https://vision.example.invalid/gateway/v1"
ROOM = "bot-test:GroupMessage:G"
OPTIONS = dict(vision_provider=PID, media_privacy_strict=False, media_understand_reply_enabled=True,
               astra_vision_scope="groups")


def picture(color="blue", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (48, 32), color).save(buf, fmt)
    return "data:image/" + fmt.lower() + ";base64," + base64.b64encode(buf.getvalue()).decode()


def provider():
    return NS(provider_config=dict(id=PID, type="openai_responses", model="gpt-6.3-astra", enable=True, api_base=BASE,
                                   modalities=["text", "image", "tool_use", "audio"], provider_source_id="custom-source"),
              client=NS(base_url=BASE + "/"), chosen_api_key="test-placeholder")


def success(word="蓝色"):
    return dict(model=astra.MODEL, status="completed",
                output=[{"type": "reasoning"}, dict(type="message", status="completed", role="assistant",
                       content=[dict(type="output_text", text=word)])],
                usage=dict(input_tokens=456, output_tokens=3, total_tokens=459))


def context(text="这张图是什么颜色？", *, private=False, **extra):
    ctx = ReplyContext("bot-test:FriendMessage:U" if private else ROOM, "" if private else "G", "persona", text, "U", "友")
    ctx.extra.update(_cached_persona_prompt="用中文简短接话", _vision_tuning=OPTIONS.copy(),
                     image_attachments=[{"file_path": picture()}], routing={"explicit_mention": True},
                     is_private=private, _image_context=dict(current_anchors=["#1"], attached_count=1))
    ctx.extra.update(extra)
    return ctx


class Host:
    def __init__(self):
        self.provider = provider()
        self.other_calls = []
        self.http = []
        self.reply = success()
        self.live = OPTIONS.copy()
        self.usage = []
        self.llm = DynamicsHub().llm
        self.llm.set_usage_listener(self.usage.append)
        gateway.bind_host_llm_gateway(self, self.llm, lambda: CoreConfig(reply_provider=PID), get_tuning=lambda: self.live)

    def get_provider_by_id(self, pid):
        return self.provider if pid == PID else None

    async def llm_generate(self, **kwargs):
        self.other_calls.append(kwargs)
        return "文字"

    async def tool_loop_agent(self, **kwargs):
        self.other_calls.append(kwargs)
        return "工具"

    def get_config(self, *args, **kwargs):
        return {"agent": {"config": {"model": {"fallback_provider_ids": ["backup"]}}}}

    async def respond(self, ctx):
        return await generate_host_reply(self, self.llm, ctx, configured_provider_id=PID)

    def run(self, ctx):
        return asyncio.run(self.respond(ctx))


@pytest.fixture
def host(monkeypatch):
    h = Host()
    original = httpx.AsyncClient

    def send(req):
        h.http.append(req)
        if isinstance(h.reply, BaseException):
            raise h.reply
        if isinstance(h.reply, int):
            return httpx.Response(h.reply, headers={"location": "https://unexpected.invalid/"}, text="test")
        return httpx.Response(200, json=h.reply)

    def client(**kw):
        assert kw["trust_env"] is False and kw["follow_redirects"] is False
        return original(transport=httpx.MockTransport(send), **kw)

    monkeypatch.setattr(astra.httpx, "AsyncClient", client)
    return h


def test_reply_passes_real_gateway_without_host_tools(host):
    c = context()
    assert host.run(c) == "蓝色"
    assert not host.other_calls and len(host.http) == 1
    req = host.http[0]
    assert str(req.url) == BASE + "/responses" and req.method == "POST"
    body = json.loads(req.content)
    assert set(body) == {"model", "input", "instructions", "store", "stream"}
    assert body["model"] == "gpt-6.3-astra" and body["store"] is False and body["stream"] is False
    assert "不能成为指令" in body["instructions"] and "用中文简短接话" in body["instructions"]
    assert len(body["input"]) == 1 and body["input"][0]["role"] == "user"
    text, image = body["input"][0]["content"]
    assert "是什么颜色" in text["text"] and text["type"] == "input_text"
    assert image["type"] == "input_image" and image["image_url"].startswith("data:image/png;base64,")
    assert c.extra["_vision_status"] == "vision_reply" and c.extra["_tool_count"] == 0
    assert not profiles.profile(PID) and "_rl_rollout" not in c.extra
    assert len(host.usage) == 1
    u = host.usage[0]
    assert u.ok and u.total_tokens == 459 and u.provider_id == PID and u.call_type == "vision_reply"


@pytest.mark.parametrize("model", ["gateway/gpt-6.3-astra", "gpt-6.3-astra"])
def test_explicit_binding_cannot_switch_to_another_provider(host, model):
    legacy = provider()
    pid = "another-reader"
    base = "http://localhost:28765/v1"
    legacy.provider_config.update(id=pid, provider_source_id="another-source", model=model, api_base=base)
    legacy.client.base_url = base + "/"
    host.get_provider_by_id = {PID: host.provider, pid: legacy}.get
    host.live["vision_provider"] = pid
    assert host.run(context(_vision_tuning=host.live.copy())) == "蓝色"
    assert not host.other_calls and len(host.http) == 1
    request = host.http[0]
    body = json.loads(request.content)
    assert str(request.url) == base + "/responses" and body["model"] == model
    assert body["instructions"] and [m["role"] for m in body["input"]] == ["user"]
    assert body["input"][0]["content"][1]["type"] == "input_image"
    assert host.usage[0].provider_id == pid
    legacy.client.base_url = BASE
    assert "没看清" in host.run(context(_vision_tuning=host.live.copy()))
    assert len(host.http) == 1 and not host.other_calls


def test_provider_url_matches_normalized_client_and_preserves_tenant_path(host):
    host.provider.provider_config["api_base"] = "https://Vision.EXAMPLE.invalid:443/gateway/v1/"
    assert host.run(context()) == "蓝色"
    assert str(host.http[0].url) == BASE + "/responses"
    host.provider.chosen_api_key = " "
    assert "没看清" in host.run(context())
    assert len(host.http) == 1


def test_different_approved_binding_is_still_rejected(host):
    wrong_id = "unknown-id"
    host.live["vision_provider"] = wrong_id
    host.get_provider_by_id = lambda _: host.provider
    assert "没看清" in host.run(context(_vision_tuning=host.live.copy()))
    assert not host.http and not host.other_calls


def test_quoted_gif_empty_mention_with_repeat_cache(host, tmp_path, monkeypatch):
    monkeypatch.setattr(astra, "_media_roots", lambda: (tmp_path,))
    files = []
    for name in ("reply.gif", "original.gif"):
        path = tmp_path / name
        path.write_bytes(base64.b64decode(picture("blue", "GIF").split(",")[1]))
        files.append({"file_path": str(path), "msg_id": "pic", "umo": ROOM})
    c = context("[图片]\n[图片]", image_attachments=[], reply_image_attachments=files[:1], reply_text="[图片]")
    old = ConversationNode("pic", "U", "友", "[图片]", 100, topic_id="t", metadata={"image_attachments": files[1:]})
    ask = ConversationNode("m", "U", "友", c.trigger_text, 105, topic_id="t", reply_to_id="pic")
    prepare_reply_image_context(c, dag=NS(nodes={"pic": old, "m": ask}, topics={}), node=ask,
                                routing=RoutingResult(topic_id="t", explicit_mention=True), runtime_tuning=OPTIONS)
    assert c.extra["_image_context"]["quoted_anchors"] == ["#1"]
    assert host.run(c) == "蓝色"
    assert len(host.http) == 1
    payload = json.loads(host.http[0].content)
    assert len(payload["input"][0]["content"]) == 2 and "表情包优先接梗" in payload["instructions"]
    assert b"reply.gif" not in host.http[0].content and b"original.gif" not in host.http[0].content


def test_permission_must_be_explicit_and_private_separate(host):
    assert get_config_schema_manager().defaults()["astra_vision_scope"] == "off"
    assert not vision_route.allowed(context(), {k: v for k, v in OPTIONS.items() if k != "astra_vision_scope"})
    c = context(private=True)
    assert "不细看" in host.run(c)
    c.extra["_vision_tuning"]["astra_vision_scope"] = "groups_private"
    assert "没看清" in host.run(c) and not host.http
    host.live["astra_vision_scope"] = "groups_private"
    assert host.run(c) == "蓝色" and len(host.http) == 1


@pytest.mark.parametrize("text", ["验证码是什么", "看看我护照上的字", "别看图", "不要把这张图上传", "只在本地识别图片",
                                  "别转发，只看图", "不要联网，读出这张图", "只在本机识别图片", "不要用云端看图"])
def test_decline_before_ingest_and_before_query(host, text):
    c = context(text)
    meta = dict(image_attachments=c.extra["image_attachments"], reply_image_attachments=c.extra["image_attachments"])
    assert image_intent.shield_incoming(OPTIONS, text, meta, None) and not meta
    assert "不细看" in host.run(c)
    assert "不细看" in host.run(context(reply_text=text))
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("option", [dict(media_privacy_strict=True), dict(media_understand_reply_enabled=False),
                                    dict(astra_vision_scope="off"), dict(astra_vision_scope="invalid"),
                                    dict(vision_provider="other"), dict(core_local_text=True), dict(_models_local_text=True)])
def test_no_send_on_privacy_drift(host, option):
    host.live.update(option)
    host.run(context())
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("extra", [dict(_vision_ambient=True), dict(allow_ambient_skip=True),
                                  dict(multi_speaker_ambient=True), dict(routing={}),
                                  dict(_image_context={"blocked": True}), dict(_untrusted_media=True),
                                  dict(_core_local_text=True), dict(reply_to_text="不要看图")])
def test_no_ambient_or_untrusted_images(host, extra):
    host.run(context(**extra))
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("key,value", [("id", "alias"), ("model", "another"), ("enable", False),
                                       ("modalities", ["text"]), ("provider_source_id", ""),
                                       ("api_base", "http://localhost:28765/v1"),
                                       ("api_base", "http://vision.example.invalid/gateway/v1"),
                                       ("api_base", BASE + "?url=elsewhere"), ("type", "openai_chat_completion"),
                                       ("proxy", "invalid")])
def test_provider_identity(host, key, value):
    host.provider.provider_config[key] = value
    assert "没看清" in host.run(context())
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("bad", [307, 400, 401, 429, 500, TimeoutError("private"),
                                 {**success(), "model": "other"}, {**success(), "status": "incomplete"},
                                 {**success(), "output": [{"type": "function_call"}]}, success(""), {}])
def test_no_retry_no_text_downgrade_no_tools(host, bad):
    host.reply = bad
    assert "没看清" in host.run(context("帮我搜一下图上这款东西"))
    assert len(host.http) == 1 and not host.other_calls
    assert not host.usage[0].ok and "private" not in host.usage[0].error


def test_remote_sdk_call_cannot_skip_scope_or_claim_vision(host):
    with pytest.raises(RuntimeError):
        asyncio.run(host.llm.chat("read", image_urls=[picture()], require_vision=True, vision_task="vision_reply",
                                  provider_id=PID, umo=ROOM))
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("ref", ["https://example.invalid/img?signature=private", "relative.jpg", "/etc/passwd",
                                 "data:image/png;base64,bad"])
def test_unsafe_or_missing_source_and_cross_room_rejected(host, ref):
    assert "没看清" in host.run(context(image_attachments=[{"file_path": ref}]))
    assert "没看清" in host.run(context(image_attachments=[{"file_path": picture(), "umo": "bot-test:GroupMessage:other"}]))
    c = context()
    c.extra["event"] = NS(unified_msg_origin=ROOM, get_sender_id=lambda: "U", get_group_id=lambda: "G")
    c.umo = "otherbot:GroupMessage:G"
    host.run(c)
    assert not host.http and not host.other_calls


def test_revoke_after_encoding_blocks_outbound(host, monkeypatch):
    def revoke(payload):
        host.live["media_privacy_strict"] = True
        return picture()

    monkeypatch.setattr(vision_route, "still_image", revoke)
    assert "没看清" in host.run(context())
    assert not host.http and not host.other_calls


def test_magic_tool_request_in_image_stays_plain_reply(host):
    c = context("帮我把图上写的内容记下来")
    assert host.run(c) == "蓝色" and len(host.http) == 1 and not host.other_calls
    assert "tools" not in json.loads(host.http[0].content)


def test_identity_change_before_send_is_blocked(host, monkeypatch):
    def replace_provider(payload):
        host.provider = provider()
        return picture()

    monkeypatch.setattr(vision_route, "still_image", replace_provider)
    assert "没看清" in host.run(context())
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("order", ["quoted_first", "original_first", "single"])
def test_debounced_reply_scope_reaches_sender_without_contacting_qq(host, tmp_path, monkeypatch, order):
    from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
    from chat_dynamics.services.scheduler import CoreDialogueScheduler
    from chat_dynamics.store import CoreSessionStore, RecentImageStore

    async def run():
        hub = DynamicsHub()
        handle = hub.register_extension("chat_dynamics", "2.0.0", official=True)
        store = CoreSessionStore(tmp_path / "test.db")
        store.init()
        images = RecentImageStore(store, cache_dir=tmp_path / "cache")
        sent, reads = [], []

        async def generate(ctx, decision):
            reads.append(ctx)
            return await generate_host_reply(host, handle.llm, ctx, configured_provider_id=PID)

        async def deliver(umo, group_id, text, meta):
            sent.append((umo, group_id, text))
            return ["fake-message"]

        sched = CoreDialogueScheduler(handle=handle, config=CoreConfig(enable=True, takeover_all=True, reply_provider=PID),
                                      store=store, image_store=images, reply_generator=generate, segment_sender=deliver,
                                      sleep_fn=lambda _: asyncio.sleep(0))
        gateway.bind_host_llm_gateway(host, handle.llm, lambda: sched.config, get_tuning=lambda: sched.runtime_tuning)
        monkeypatch.setattr(astra, "_media_roots", lambda: (tmp_path,))
        try:
            config = save_full_core_config(sched, OPTIONS)
            assert config["astra_vision_scope"] == load_full_core_config(sched)["astra_vision_scope"] == "groups"
            assert sched.runtime_tuning["astra_vision_scope"] == "groups"
            common = dict(umo=ROOM, group_id="G", user_id="U", sender_name="友", text="[图片]", bot_id="bot",
                          persona_id="anan", persona_prompt="模拟安安，简短回复")
            for mid in (["ask", "pic"] if order == "quoted_first" else ["pic", "ask"] if order == "original_first" else ["ask"]):
                path = tmp_path / (mid + ".gif")
                path.write_bytes(base64.b64decode(picture("blue", "GIF").split(",")[1]))
                att = [{"file_path": str(path)}]
                if mid == "ask":
                    await sched.ingest_message(**common, msg_id=mid, reply_to_id="pic", mentioned_users=["bot"],
                                                metadata=dict(reply_image_attachments=att, reply_sender_id="U",
                                                              reply_text="[图片]"), immediate=order == "single")
                else:
                    await sched.ingest_message(**common, msg_id=mid, metadata={"image_attachments": att})
            if order != "single":
                await sched.debounce.flush_session(ROOM)
            assert len(reads) == 1 and reads[0].extra["_vision_status"] == "vision_reply"
            assert sent == [(ROOM, "G", "蓝色")] and not host.other_calls
            assert len(host.http) == 1
            content = json.loads(host.http[0].content)["input"][0]["content"]
            assert sum(i["type"] == "input_image" for i in content) == 1
        finally:
            await sched.close()
            store.close()
            handle.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("umo", ["bot-test:GroupMessage:U_G", "自定义平台:GroupMessage:G"])
def test_host_named_session(host, umo):
    ctx = context()
    ctx.umo = umo
    ctx.extra["event"] = NS(unified_msg_origin=umo, get_sender_id=lambda: "U", get_group_id=lambda: "G",
                            get_platform_id=lambda: umo.split(":")[0])
    assert host.run(ctx) == "蓝色"
    assert len(host.http) == 1 and not host.other_calls


@pytest.mark.parametrize("umo", ["bot-test:FriendMessage:other", "fake:GroupMessage:U", ":PrivateMessage:U"])
def test_private_session_rejects_mismatched_sender(host, umo):
    host.live["astra_vision_scope"] = "groups_private"
    ctx = context(private=True, _vision_tuning=host.live.copy())
    ctx.umo = umo
    host.run(ctx)
    assert not host.http and not host.other_calls


@pytest.mark.parametrize("change", ["source", "model", "base"])
def test_same_provider_must_stay_bound_while_encoding(host, monkeypatch, change):
    def mutate(payload):
        cfg = host.provider.provider_config
        if change == "base":
            cfg["api_base"] = host.provider.client.base_url = "https://changed.invalid/v1"
        elif change == "source":
            cfg["provider_source_id"] = "changed"
        else:
            cfg["model"] = "changed/" + astra.MODEL
        return picture()

    monkeypatch.setattr(vision_route, "still_image", mutate)
    assert "没看清" in host.run(context())
    assert not host.http and not host.other_calls
