"""Local opt-in profiles exercised through the real SDK binding and HTTP request builder."""
import asyncio
import base64
import io
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from PIL import Image

from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.sdk import model_profiles as mp
from chat_dynamics.services import closure_confirmation as cc
from chat_dynamics.services import vision_route
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from chat_dynamics.services.local_tasks import local_endpoint
from chat_dynamics.services.reply_route import StaleRoute
from chat_dynamics.store.session_store import CoreSessionStore
from dynamics_memory.services.runtime_bg import _local_route

PID = "lab/reader"
URL = "http://127.0.0.1:9191/v1"
ROW = dict(provider_id=PID, model="Reader-V2", port=9191, provider_source_id="lab",
           capabilities=["text", "vision", "structured", "closure"])


@pytest.fixture
def bound(tmp_path, monkeypatch):
    hub = DynamicsHub()
    monkeypatch.setattr(mp, "get_hub", lambda: hub)
    store = CoreSessionStore(tmp_path / "core.sqlite")
    store.init()
    handle = NS(disposed=False, hub=hub)
    mp.bind_profiles(handle, store)
    assert not mp.get_profiles()
    mp.set_profiles([ROW])
    try:
        yield handle, store
    finally:
        store.close()


class Reader:
    def __init__(self):
        self.provider_config = dict(id=PID, model=ROW["model"], provider_source_id="lab",
                                    modalities=["text", "image"], api_base=URL)
        self.client = NS(base_url=URL)
        self.calls = []

    async def text_chat(self, **kw):
        self.calls.append(self.provider_config)
        return NS(completion_text="晴天")


def gateway(reader, **kw):
    def lookup(pid):
        assert pid == PID
        return reader

    async def fallback(**kw):
        pytest.fail("unexpected generic routing")

    llm = DynamicsHub().llm
    tuning = dict(vision_provider=PID, media_privacy_strict=False, media_understand_reply_enabled=True)
    tuning.update(kw)
    bind_host_llm_gateway(NS(get_provider_by_id=lookup, llm_generate=fallback), llm,
                          lambda: NS(reply_provider=mp.DEFAULT_ID), get_tuning=lambda: tuning)
    return llm


def test_profiles_persist_and_dispose(bound):
    handle, store = bound
    snapshot = mp.get_profiles()
    snapshot[0]["capabilities"].clear()
    mp.bind_profiles(handle, store)
    assert mp.supports(PID, "structured") and mp.supports(mp.DEFAULT_ID, "vision")
    assert _local_route(NS(config={"learning_analysis_provider": PID}))
    assert not _local_route(NS(config={"learning_analysis_provider": "lab/unregistered"}))
    handle.disposed = True
    assert not mp.supports(PID, "vision")
    with pytest.raises(RuntimeError):
        mp.set_profiles([])


@pytest.mark.parametrize("change", [dict(port=True), dict(port=65536), dict(provider_id=mp.DEFAULT_ID),
                                    dict(capabilities=["unknown"]), dict(api_base=URL), dict(model="")])
def test_invalid_profile_is_atomic(bound, change):
    with pytest.raises(ValueError):
        mp.set_profiles([{**ROW, **change}])
    assert mp.supports(PID, "vision")


@pytest.mark.parametrize("mode", ["status_note", "memory_extract", "member_impression", "casual"])
def test_gateway_pins_selected_identity(bound, mode):
    reader = Reader()
    result = asyncio.run(gateway(reader).chat("输入", provider_id=PID, group_sampling=mode))
    assert "晴天" in result and len(reader.calls) == 1
    body = reader.calls[0]["custom_extra_body"]
    if mode == "member_impression":
        assert body["response_format"]["type"] == "json_schema"
    assert "custom_extra_body" not in reader.provider_config


@pytest.mark.parametrize("change", [dict(id=mp.DEFAULT_ID), dict(provider_source_id="other"), dict(model="reader-v2"),
                                    dict(api_base=URL.replace("9191", "8085")), dict(proxy="http://proxy"),
                                    dict(api_base="http://localhost.example:9191/v1"), dict(enable=False)])
def test_bad_destination_never_falls_back(bound, change):
    reader = Reader()
    reader.provider_config.update(change)
    reader.client.base_url = reader.provider_config["api_base"]
    with pytest.raises(ValueError):
        asyncio.run(gateway(reader).chat("输入", provider_id=PID, group_sampling="feedback_eval"))
    assert not reader.calls


def test_vision_transport_and_revocation(bound, monkeypatch):
    reader = Reader()
    img = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(img, "PNG")
    ref = "base64://" + base64.b64encode(img.getvalue()).decode()
    requests = []
    client = httpx.AsyncClient

    def send(req):
        requests.append(req)
        return httpx.Response(200, json={"model": ROW["model"], "choices": [
            {"message": {"content": "蓝色"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(vision_route.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(send), **kw))

    def run(**kw):
        return asyncio.run(gateway(reader, **kw).chat("输入", provider_id=PID, image_urls=[ref], require_vision=True))

    assert run() == "蓝色"
    for kw in [dict(media_privacy_strict=True), dict(media_understand_reply_enabled=False)]:
        with pytest.raises(StaleRoute, match="Image reading disabled"):
            run(**kw)
    with pytest.raises(ValueError, match="Vision route must be local"):
        run(vision_provider=mp.DEFAULT_ID)
    reader.client.base_url = "http://external.invalid:9191/v1"
    with pytest.raises(ValueError):
        run()
    reader.client.base_url = URL
    mp.set_profiles([{**ROW, "capabilities": ["text"]}])
    with pytest.raises(ValueError):
        run()
    assert len(requests) == 1 and str(requests[0].url) == URL + "/chat/completions"
    assert json.loads(requests[0].content)["model"] == ROW["model"]


def test_closure_checks_exact_identity_after_reload(bound, tmp_path):
    cfg = dict(provider=[dict(id=PID, provider_source_id="lab", model=ROW["model"], enable=True)],
               provider_sources=[dict(id="lab", api_base=URL, key=["test"])])
    (tmp_path / "cmd_config.json").write_text(json.dumps(cfg))
    route = cc._local_closure_confirmation(tmp_path / "plugins" / "core", PID)
    assert route[0] == URL + "/chat/completions"
    mp.set_profiles([])
    assert not asyncio.run(cc._confirm_jev_closure(None, route, "晚安", 0.99))
    with pytest.raises(ValueError):
        cc._local_closure_confirmation(tmp_path / "plugins" / "core", PID)


def test_jev_is_not_a_chat_profile(bound):
    mp.set_profiles([{**ROW, "capabilities": ["jev"]}])
    reader = Reader()
    assert mp.jev_enabled(PID, ROW["model"], reader)
    with pytest.raises(ValueError):
        local_endpoint(reader)
    reader.base_url = "http://remote.invalid:9191/v1"
    assert not mp.jev_enabled(PID, ROW["model"], reader)


def test_different_registered_provider_is_rejected(bound):
    other = {**ROW, "provider_id": "lab/other"}
    mp.set_profiles([ROW, other])
    reader = Reader()
    reader.provider_config["id"] = other["provider_id"]
    with pytest.raises(ValueError):
        asyncio.run(gateway(reader).chat("输入", provider_id=PID, group_sampling="memory_extract"))
    assert not reader.calls


def test_no_structured_implicit_grant(bound):
    mp.set_profiles([{**ROW, "capabilities": ["text"]}])
    reader = Reader()
    with pytest.raises(ValueError):
        asyncio.run(gateway(reader).chat("输入", provider_id=PID, group_sampling="feedback_eval"))
    assert not reader.calls


def test_missing_local_decision_never_uses_active_provider(bound):
    from chat_dynamics.services.jev_adapter import resolve_decision_provider

    mp.set_profiles([{**ROW, "capabilities": ["jev"]}])
    active = NS(id="other", ask=lambda: None)
    context = NS(provider_manager=NS(curr_decision_provider_inst=active))
    assert resolve_decision_provider(context, PID) == ("", None)
