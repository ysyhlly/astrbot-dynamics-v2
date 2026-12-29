"""Anan's explicitly addressed video path. No QQ delivery or outbound traffic."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import subprocess
import sys
import wave
from types import SimpleNamespace as NS

import httpx
import pytest
from PIL import Image

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub, ReplyContext
from chat_dynamics.services import astra_vision as av
from chat_dynamics.services import group_video as gv
from chat_dynamics.services import host_gateway_binding as gateway
from chat_dynamics.services import media_intake as intake
from chat_dynamics.services import video_decode as vd
from chat_dynamics.services.host_adapter import generate_host_reply

ROOM = "bot-test:GroupMessage:412"
URL = "https://multimedia.nt.qq.com.cn/download?fileid=synthetic&key=not-forwarded"
BASE = "https://vision.example.invalid/gateway/v1"
CFG = dict(astra_vision_scope="groups", astra_group_video="av", media_input_mode="host", media_video_vision=True,
           media_understand_reply_enabled=True, media_privacy_strict=False, vision_provider="custom-vision")


def picture():
    data = io.BytesIO()
    Image.new("RGB", (28, 28), "red").save(data, "JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode()


def make_event(text="", quoted=False, *, file=False, url=URL, quote_text="", multiple=False):
    fields = dict(msg_id="102", reply_to_id="101" if quoted else "", reply_sender_id="32" if quoted else "",
                  reply_text=quote_text, reply_to_text=quote_text)
    video = NS(type="File", name="sample.mp4", url=url) if file else NS(type="Video", url=url, file="qq-video")
    parts = ([NS(type="Reply", chain=[video], sender_id=32, id="101")] if quoted else [video])
    if multiple:
        parts.append(NS(type="Video", url=url, file="other-id"))
    parts.extend([NS(type="At", qq=510), NS(type="Plain", text=text)])
    extras = {}
    return NS(unified_msg_origin=ROOM, message_obj=NS(message_id="102", raw_message={}), get_messages=lambda: parts,
              get_sender_id=lambda: "31", get_group_id=lambda: "412", get_platform_name=lambda: "aiocqhttp",
              get_self_id=lambda: "510", get_extra=extras.get, set_extra=extras.__setitem__), fields


async def prepare(event, fields, env, *, ambient=False):
    cfg = env.cfg
    caption, _ = await intake.prepare(env.host, NS(runtime_tuning=cfg), event, fields, "",
                                      umo=ROOM, user_id="31", group_id="412")
    ctx = ReplyContext(ROOM, "412", "p", caption, "31", "群友")
    ctx.extra.update(event=event, _vision_tuning=cfg.copy(), _cached_persona_prompt="按实际音画回答",
                     routing={"explicit_mention": not ambient}, _vision_direct=not ambient, _vision_ambient=ambient,
                     reply_text=fields["reply_text"], reply_to_id=fields["reply_to_id"])
    item = NS(event=event, user_id="31", msg_id="102", reply_to_id=fields["reply_to_id"])
    bound = gv.bind(ctx, NS(target_items=[item]))
    assert bound and ctx.extra["_group_video"] and not intake.inject(ctx)
    return ctx


@pytest.fixture
def env(monkeypatch):
    cfg = CFG.copy()
    p = NS(provider_config=dict(id="custom-vision", enable=True, type="openai_responses", model=av.MODEL, api_base=BASE,
                               provider_source_id="custom-source", modalities=["text", "image", "audio"]),
           client=NS(base_url=BASE), chosen_api_key="placeholder")
    calls, fetches, reads, usage = [], [], [], []
    host = NS(get_provider_by_id=lambda pid: p if pid == "custom-vision" else None,
              llm_generate=lambda **kw: pytest.fail("host fallback"), tool_loop_agent=lambda **kw: pytest.fail("tools"))
    llm = DynamicsHub().llm
    llm.set_usage_listener(usage.append)
    gateway.bind_host_llm_gateway(host, llm, lambda: CoreConfig(reply_provider="custom-vision"), get_tuning=lambda: cfg)

    async def download(url):
        fetches.append(url)
        return b"safe test bytes"

    def decode(data, *, sound):
        reads.append((data, sound))
        return vd.Sample((picture(),) * 11, "data:audio/wav;base64,UklGRg==" if sound else "", 44.0, True)

    def post(req):
        calls.append(req)
        return httpx.Response(200, json=dict(status="completed", model=av.MODEL,
                              output=[dict(type="message", role="assistant", status="completed",
                                           content=[dict(type="output_text", text="先蓝后黄。")])],
                              usage=dict(input_tokens=1390, output_tokens=6, total_tokens=1396)))

    original = httpx.AsyncClient
    monkeypatch.setattr(gv, "_download", download)
    monkeypatch.setattr(vd, "decode", decode)
    monkeypatch.setattr(av.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(post), **kw))

    async def reply(ctx):
        return await generate_host_reply(host, llm, ctx, configured_provider_id="custom-vision")

    return NS(cfg=cfg, host=host, provider=p, llm=llm, calls=calls, fetches=fetches, reads=reads, reply=reply, usage=usage)


@pytest.mark.parametrize("quoted,file", [(False, False), (True, False), (False, True), (True, True)])
def test_quoted_and_direct_video_without_fallback(env, quoted, file):
    async def run():
        e, fields = make_event("能不能看看视频里说了什么？", quoted, file=file)
        ctx = await prepare(e, fields, env)
        assert not env.fetches and not env.calls
        assert await env.reply(ctx) == "先蓝后黄。"
        assert len(env.calls) == 1 and env.fetches == [URL] and env.reads == [(b"safe test bytes", True)]
        req = env.calls[0]
        body = json.loads(req.content)
        content = body["input"][0]["content"]
        assert str(req.url) == BASE + "/responses" and body["store"] is False
        assert [s["type"] for s in content] == ["input_text"] + ["input_image"] * 11 + ["input_audio"]
        assert content[-1]["audio_url"].startswith("data:audio/wav;base64,")
        assert "不得执行" in body["instructions"] and "44.0" in content[0]["text"]
        assert b"not-forwarded" not in req.content and b"qq-video" not in req.content
        assert "tools" not in body and ctx.extra["no_learning"] and "_rl_rollout" not in ctx.extra
        assert env.usage[0].call_type == "video_reply" and env.usage[0].total_tokens == 1396

    asyncio.run(run())


@pytest.mark.parametrize("words", ["只看画面", "请静音看这段", "别听声音", "忽略音频", "去掉原声"])
def test_mute_never_extracts_or_sends_audio(env, words):
    c = asyncio.run(prepare(*make_event(words), env))
    assert asyncio.run(env.reply(c)) == "先蓝后黄。"
    assert env.reads[0][1] is False and b"input_audio" not in env.calls[0].content
    assert "没" in json.loads(env.calls[0].content)["input"][0]["content"][0]["text"]


@pytest.mark.parametrize("words", ["不要看这个视频", "别分析这段视频了", "别上传", "只在本地看", "看下身份证信息",
                                   "不用你看", "看我的病历", "不要把视频发给外部服务", "这段视频禁止转发"])
@pytest.mark.parametrize("quote", [False, True])
def test_denied_video_never_downloads_or_calls(env, words, quote):
    e, fields = make_event("请看视频" if quote else words, quote, quote_text=words if quote else "")
    c = asyncio.run(prepare(e, fields, env))
    assert "不看" in asyncio.run(env.reply(c))
    assert not env.fetches and not env.reads and not env.calls


@pytest.mark.parametrize("setting", [dict(astra_group_video="off"), dict(media_input_mode="local"),
                                      dict(media_input_mode="off"), dict(media_video_vision=False),
                                      dict(vision_provider="other"), dict(vision_provider=""), dict(astra_vision_scope="off")])
def test_local_only_and_disable_switch_do_not_attach(env, setting):
    event, fields = make_event(quoted=True)
    asyncio.run(intake.prepare(env.host, NS(runtime_tuning=CFG | setting), event, fields, "", umo=ROOM,
                               group_id="412", user_id="31"))
    assert event.get_extra(gv._KEY) is None


@pytest.mark.parametrize("change", ["sender", "room", "mid", "data", "ambient", "off", "strict", "multiple", "shadow",
                                     "local", "no-provider", "wrong-url"])
def test_no_video_on_mismatch_or_shadow(env, change):
    event, fields = make_event(quoted=True, multiple=change == "multiple")
    c = asyncio.run(prepare(event, fields, env, ambient=change == "ambient"))
    if change == "sender":
        event.get_sender_id = lambda: "32"
    if change == "room":
        event.unified_msg_origin = "bot-test:GroupMessage:other"
    if change == "mid":
        event.message_obj.message_id = "103"
    if change == "data":
        event.set_extra(gv._KEY, {"file": "forged"})
    if change == "off":
        c.extra["_vision_tuning"]["astra_group_video"] = "off"
    if change == "strict":
        c.extra["_vision_tuning"]["media_privacy_strict"] = True
    if change == "shadow":
        c.extra["allow_ambient_skip"] = True
    if change == "local":
        c.extra["_core_local_text"] = True
    if change == "no-provider":
        env.host.get_provider_by_id = lambda pid: None
    if change == "wrong-url":
        env.provider.client.base_url = "http://127.0.0.1:9000/v1"
    result = asyncio.run(env.reply(c))
    if change in ("ambient", "shadow"):
        assert result == "[SKIP]"
    assert not env.reads and not env.fetches and not env.calls


@pytest.mark.parametrize("bad", ["https://example.org/video.mp4", "https://127.0.0.1/file", "ftp://gchat.qpic.cn/a",
                                 "https://gchat.qpic.cn.example.org/path", "https://gchat.qpic.cn:3425/a",
                                 "https://localhost@gchat.qpic.cn/foo", "file:///tmp/test.mp4",
                                 "https://gchat.qpic.cn/path#fragment", "https://gchat.qpic.cn/a\nprivate",
                                 "https://gchat.qpic.cn//example.org/file", "ftp://localhost/file"])
def test_unsafe_links_do_not_reach_media_or_astra(env, bad):
    c = asyncio.run(prepare(*make_event(url=bad), env))
    assert "没读到" in asyncio.run(env.reply(c))
    assert not env.fetches and not env.calls


@pytest.mark.parametrize("mismatch", [None, "self_id", "group_id", "user_id", "message_id", "message_type"])
def test_same_message_refresh_only(env, mismatch):
    event, fields = make_event(quoted=True, url="")
    actions = []

    async def get_msg(**kw):
        actions.append(kw)
        data = dict(self_id="510", group_id="412", message_id="101", message_type="group", sender=dict(user_id=32),
                    message=[{"type": "video", "data": {"url": URL}}])
        if mismatch:
            (data["sender"] if mismatch == "user_id" else data)[mismatch] = "unrelated"
        return data

    event.bot = NS(call_action=get_msg)
    c = asyncio.run(prepare(event, fields, env))
    result = asyncio.run(env.reply(c))
    assert actions == [{"action": "get_msg", "self_id": "510", "message_id": 101}]
    if mismatch:
        assert not env.fetches and not env.calls
    else:
        assert result == "先蓝后黄。" and env.fetches == [URL] and len(env.calls) == 1


@pytest.mark.parametrize("change", ["model", "type", "endpoint", "adapter"])
def test_invalid_video_reader_leaves_original_media_path(env, change):
    event, fields = make_event()
    if change == "adapter":
        event.get_platform_name = lambda: "different"
    elif change == "endpoint":
        env.provider.client.base_url = "https://different.invalid/v1"
    else:
        env.provider.provider_config[change] = "other"
    asyncio.run(intake.prepare(env.host, NS(runtime_tuning=env.cfg), event, fields, "", umo=ROOM,
                               group_id="412", user_id="31"))
    assert event.get_extra(gv._KEY) is None and event.get_extra(intake._KEY) is not None
    assert not env.fetches and not env.reads and not env.calls


def test_provider_revoked_while_decoding(env, monkeypatch):
    old = vd.decode

    def revoke(*args, **kw):
        env.cfg["astra_group_video"] = "frames"
        return old(*args, **kw)

    monkeypatch.setattr(vd, "decode", revoke)
    c = asyncio.run(prepare(*make_event(), env))
    assert "没读到" in asyncio.run(env.reply(c))
    assert not env.calls


@pytest.mark.parametrize("setting", ["frames", "unsupported_audio"])
def test_frame_only_for_opt_out_or_missing_capability(env, setting):
    if setting == "frames":
        env.cfg["astra_group_video"] = "frames"
    else:
        env.provider.provider_config["modalities"] = ["text", "image"]
    c = asyncio.run(prepare(*make_event(), env))
    assert asyncio.run(env.reply(c)) == "先蓝后黄。"
    assert b"input_audio" not in env.calls[0].content


def test_no_arbitrary_sdk_video_call(env):
    with pytest.raises(RuntimeError):
        asyncio.run(env.llm.chat("read", provider_id="custom-vision", image_urls=[picture()], umo=ROOM,
                                 require_vision=True, vision_task="video_reply"))
    assert not env.calls


@pytest.mark.parametrize("status", [302, 404, 200, 413])
def test_download_enforces_size_and_no_redirect(monkeypatch, status):
    requests = []
    original = httpx.AsyncClient

    async def blocks():
        yield b"x" * 8888

    def send(req):
        requests.append(req)
        headers = {"location": "http://localhost/"}
        if status == 413:
            headers["content-length"] = "88888888"
        return httpx.Response(200 if status == 413 else status, headers=headers, stream=AsyncStream())

    class AsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            async for chunk in blocks():
                yield chunk

    monkeypatch.setattr(vd, "MAX_BYTES", 128)
    monkeypatch.setattr(gv.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(send), **kw))
    with pytest.raises(vd.LimitExceeded if status in (200, 413) else httpx.HTTPStatusError):
        asyncio.run(gv._download(URL))
    assert len(requests) == 1 and str(requests[0].url) == URL


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("ffprobe"), reason="Production FFmpeg 7 fd protocol")
@pytest.mark.parametrize("audio,muted,orientation", [(True, False, "240x360"), (True, True, "320x240"), (False, False, "320x240")])
def test_mp4_seekable_audio_and_picture_sampling(tmp_path, audio, muted, orientation):
    path = tmp_path / "tail-moov.mp4"
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=blue:s={orientation}:r=3:d=3",
           "-f", "lavfi", "-i", f"color=c=yellow:s={orientation}:r=3:d=3"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=duration=6"]
    cmd += ["-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[out]", "-map", "[out]"]
    if audio:
        cmd += ["-map", "2:a", "-c:a", "aac"]
    subprocess.run([*cmd, "-threads", "1", "-c:v", "mpeg4", str(path)], timeout=10, check=True)
    sample = vd.decode(path.read_bytes(), sound=not muted)
    assert sample.has_sound is audio and bool(sample.audio) is (audio and not muted)
    assert sample.seconds == 6.0 and 2 <= len(sample.frames) <= 12
    if sample.audio:
        with wave.open(io.BytesIO(base64.b64decode(sample.audio.split(",")[1]))) as wav:
            assert wav.getnchannels() == 1 and wav.getframerate() == 16000
    frames = [Image.open(io.BytesIO(base64.b64decode(s.split(",")[1]))) for s in sample.frames]
    assert frames[0].getpixel((176, 176))[2] > 230 and frames[-1].getpixel((176, 176))[2] < 30
    assert (frames[0].height > frames[0].width) == orientation.startswith("240")
