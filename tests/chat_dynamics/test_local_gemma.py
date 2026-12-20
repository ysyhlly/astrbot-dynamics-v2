import asyncio
import base64
import io
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from PIL import Image

from chat_dynamics.services import vision_route as vision
from chat_dynamics.services.closure_confirmation import _confirm_jev_closure, _local_closure_confirmation
from chat_dynamics.services.local_dialogue import prepare_local_turn
from chat_dynamics.services.local_tasks import GEMMA_MODEL, MODEL, QWEN, local_endpoint, status_note, structured

URL = "http://host.docker.internal:8085/v1"


def provider(**opts):
    cfg = dict(id=QWEN, enable=True, api_base=URL, model=GEMMA_MODEL, modalities=["text", "image", "tool_use"])
    cfg.update(opts)
    return NS(provider_config=cfg, client=NS(base_url=URL + "/"))


@pytest.mark.parametrize("extra", [{"model": "other"}, {"id": "other"}, {"proxy": "remote"}, {"enable": False},
                                   {"api_base": "http://localhost:8085/v1?k=2"}, {"provider_source_id": "remote"},
                                   {"modalities": ["text"]}, {"api_base": "http://host.docker.internal:8086/v1"}])
def test_local_endpoint(extra):
    assert local_endpoint(provider(), vision=True) == URL
    with pytest.raises(ValueError):
        local_endpoint(provider(**extra), vision=True)


@pytest.mark.parametrize("response_id", [GEMMA_MODEL, None, MODEL])
def test_gemma_image(monkeypatch, response_id):
    img = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(img, "PNG")
    ref = "base64://" + base64.b64encode(img.getvalue()).decode()
    requests = []
    old = httpx.AsyncClient

    def handler(req):
        requests.append(req)
        return httpx.Response(200, json={"model": response_id, "choices": [{"message": {"content": "红"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(vision.httpx, "AsyncClient", lambda **kw: old(transport=httpx.MockTransport(handler), **kw))
    if response_id == GEMMA_MODEL:
        assert asyncio.run(vision.native_call(provider(), [ref], "问题", "系统"))[0] == "红"
    else:
        with pytest.raises(ValueError):
            asyncio.run(vision.native_call(provider(), [ref], "问题", "系统"))
    assert len(requests) == 1 and json.loads(requests[0].content)["model"] == GEMMA_MODEL


@pytest.mark.parametrize("busy", [True, False, None, 0, "false"])
@pytest.mark.parametrize("name", [GEMMA_MODEL, MODEL])
def test_closure_idle(busy, name):
    calls = []

    def handle(req):
        calls.append(req.url.path)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": name}]})
        if req.url.path == "/slots":
            return httpx.Response(200, json=[{"is_processing": False}, {"is_processing": busy}])
        assert req.url.path == "/v1/chat/completions" and json.loads(req.content)["model"] == GEMMA_MODEL
        return httpx.Response(200, json={"model": name, "choices": [{"message": {"content": "close"}, "finish_reason": "stop"}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await _confirm_jev_closure(client, (URL + "/chat/completions", GEMMA_MODEL, "test"), "好，晚安", 0.98)

    assert asyncio.run(run()) is (busy is False and name == GEMMA_MODEL)
    assert calls.count("/v1/chat/completions") == int(busy is False and name == GEMMA_MODEL)


def test_closure_identity(tmp_path):
    p = tmp_path / "plugin_data" / "test"
    cfg = dict(provider=[dict(provider_source_id="localhost", id=QWEN, model=GEMMA_MODEL, enable=True)],
               provider_sources=[dict(id="localhost", api_base=URL, key=["test"])])
    f = tmp_path / "cmd_config.json"
    f.write_text(json.dumps(cfg))
    assert _local_closure_confirmation(p, QWEN) == (URL + "/chat/completions", GEMMA_MODEL, "test")
    cfg["provider"][0]["model"] = "fake"
    f.write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        _local_closure_confirmation(p, QWEN)


@pytest.mark.parametrize("text,hint", [("你今天写了多少字？", "可信进度"), ("快，安安你选哪个？", "选项"),
                                        ("别再问啦", "界限"), ("我家仓鼠叫什么？", "最新有效事实")])
def test_instructions(text, hint):
    v = prepare_local_turn(NS(trigger_text=text, extra={}), "原文")
    assert v.startswith("原文\n") and hint in v


@pytest.mark.parametrize("text", ["晚安", "帮我写一段台词：别再问啦", "故事里安安打到第几层", "好呀"])
def test_no_extra_hint(text):
    assert prepare_local_turn(NS(trigger_text=text, extra={}), "原文") == "原文"


def test_gemma_local_json(monkeypatch):
    import hashlib

    from chat_dynamics.services import local_tasks as lt
    monkeypatch.setattr(lt, "_MEMORY_SYSTEM_SHA256", hashlib.sha256(b"fixed").hexdigest())

    class P:
        provider_config = provider().provider_config

        async def text_chat(self, **kw):
            extra = self.provider_config["custom_extra_body"]
            assert "strata_prefix" not in extra and extra["reasoning_effort"] == "none"
            assert "response_format" in extra or extra["stop"] == ["\n"]
            return NS(completion_text="风把纸飞机带走了。", raw_completion={"choices": [{"finish_reason": "stop"}]})
    ctx = NS(get_provider_by_id=lambda k: P())
    asyncio.run(structured(ctx, dict(system_prompt="fixed", prompt="s"), "memory_extract"))
    assert json.loads(asyncio.run(status_note(ctx, "- 测试。", "test"))[1])["note"] == "风把纸飞机带走了。"
    assert "custom_extra_body" not in P.provider_config


@pytest.mark.parametrize("question,expected", [
    ("安安你今天写了多少字呀？", "说不准"), ("你自己打到第几层啦？", "说不准"),
    ("你今天画了几张小稿？", "不确定"), ("你今天自己打通几关？", "不太确定"),
    ("安安，你的连载更到第几章啦？", "说不准"), ("你自己那本书看到哪一页啦？", "记不清"),
])
def test_unknown_progress(question, expected):
    from chat_dynamics.sdk import ReplyContext
    from chat_dynamics.services.local_dialogue import grounded_answer
    ctx = ReplyContext("demo:GroupMessage:g", "g", "wb_natsuume_anan", question, "demo")
    ctx.extra.update(natural_group=True, routing={"bot_is_addressee": True}, tool_profile="lean", conversation_linked=True)
    ctx.history = [{"user_id": "other", "text": "我今天写了700字"}]
    assert expected in grounded_answer(ctx, QWEN, provider(), [], False, "到第三层了")
    for field in ("is_private", "memory_injected_ids", "image_attachments", "reply_text", "comfort_kind", "multi_speaker_ambient"):
        ctx.extra[field] = True
        assert grounded_answer(ctx, QWEN, provider(), [], False, "原回复") == "原回复"
        del ctx.extra[field]
    for block in ("[world_now]\n本人已写640字", "[project]\n本人今天没有动笔", "[world_cues]\n进度依据"):
        ctx.system_blocks = [block]
        assert grounded_answer(ctx, QWEN, provider(), [], False, "原回复") == "原回复"
    ctx.system_blocks = []
    assert grounded_answer(ctx, QWEN, provider(model=MODEL), [], False, "原回复") == "原回复"
    assert grounded_answer(ctx, QWEN, provider(), [], True, "原回复") == "原回复"
    assert grounded_answer(ctx, QWEN, provider(), [], False, "[SKIP]") == "[SKIP]"
    assert grounded_answer(ctx, "external", provider(), [], False, "原回复") == "原回复"


def test_direct_link_does_not_imply_a_previous_turn():
    from chat_dynamics.sdk import ReplyContext
    from chat_dynamics.services import conversation
    from chat_dynamics.services.local_dialogue import grounded_answer
    ctx = ReplyContext("demo:GroupMessage:g", "g", "wb_natsuume_anan", "安安你选哪个？", "speaker")
    ctx.extra.update(natural_group=True, routing={"bot_is_addressee": True}, tool_profile="lean")
    ctx.history = [dict(user_id="other", text="我喝果汁")]
    conversation.prepare(ctx, direct=True, ongoing=False, quiet=False, mode="casual", multi=False)
    assert ctx.extra["conversation_linked"]
    assert "选项" in grounded_answer(ctx, QWEN, provider(), [], False, "果汁")
    assert grounded_answer(ctx, QWEN, provider(), [], False, "有哪些？") == "有哪些？"
    ctx.history.append(dict(user_id="speaker", text="果汁和牛奶"))
    assert grounded_answer(ctx, QWEN, provider(), [], False, "果汁") == "果汁"
    ctx.trigger_text = "你今天打通几关？"
    ctx.extra["routing"]["ongoing_bot_thread"] = True
    assert grounded_answer(ctx, QWEN, provider(), [], False, "三关") == "三关"
    ctx.extra["routing"]["ongoing_bot_thread"] = False
    assert grounded_answer(ctx, QWEN, provider(), [], False, "不知道。") == "不知道。"
    ctx.history.append(dict(is_bot=True, text="今天打通了三关"))
    assert grounded_answer(ctx, QWEN, provider(), [], False, "三关") == "三关"
