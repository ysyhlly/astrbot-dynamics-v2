"""Mixed QQ event selection and audio opt-out with fake QQ, decoder and reply provider."""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace as NS

import httpx
import pytest

from chat_dynamics.models import ConversationNode, RoutingResult
from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import astra_vision as av
from chat_dynamics.services import group_video as gv
from chat_dynamics.services import media_intake, napcat_video, video_decode
from chat_dynamics.services.host_adapter import extract_event_fields, generate_host_reply
from chat_dynamics.services.image_context import prepare_reply_image_context

ROOM = "bot-test:GroupMessage:412"
BOT = "2238386132"
CFG = dict(astra_vision_scope="groups", astra_group_video="av", media_input_mode="host", media_video_vision=True,
           media_understand_reply_enabled=True, media_privacy_strict=False, vision_provider="custom-vision")
ORIGINAL = b"verified test clip"
NAME = hashlib.md5(ORIGINAL, usedforsecurity=False).hexdigest() + ".mp4"
CDN = "https://multimedia.nt.qq.com.cn/download?test=one"
WINDOWS = "C:\\QQ\\Video\\Ori\\" + NAME
AUDIO = "data:audio/wav;base64,AAAA"
FRAME = "data:image/jpeg;base64,ZmFrZQ=="


class Plain(NS):
    pass


class Image(NS):
    pass


class Video(NS):
    pass


class Reply(NS):
    pass


@pytest.fixture
def scene(monkeypatch):
    cfg = CFG.copy()
    calls = NS(cfg=cfg, downloads=[], messages=[], streams=[], decodes=[], chats=[], audio=[], responses=[],
               fresh_url=WINDOWS, fresh_words="", fresh_name=NAME, stream_error=False, real_download=gv._download)
    base = "https://vision.example.invalid/gateway/v1"
    provider = NS(provider_config=dict(id="custom-vision", enable=True, model=av.MODEL, type="openai_responses",
                                       provider_source_id="custom-source", modalities=["text", "image", "audio"],
                                       api_base=base), client=NS(base_url=base), chosen_api_key="fake")
    host = NS(get_provider_by_id=lambda _: provider, tool_loop_agent=lambda **kw: pytest.fail("no agent"))

    async def download(url):
        calls.downloads.append(url)
        response = calls.responses.pop(0) if calls.responses else ORIGINAL
        if isinstance(response, BaseException):
            raise response
        return response

    async def stream(event, ref, *, scope):
        assert scope["sender"] == calls.author and scope["message"] == calls.mid and scope["group"] == "412"
        calls.streams.append(ref)
        if calls.stream_error:
            raise napcat_video.VideoFetchError("napcat_download_failed")
        return napcat_video.verify(ref, ORIGINAL)

    async def get_msg(**query):
        calls.messages.append(query)
        assert query == dict(action="get_msg", self_id=BOT, message_id=int(calls.mid))
        return dict(self_id=BOT, message_id=calls.mid, group_id="412", user_id=calls.author, real_seq="321",
                    sender={"user_id": calls.author}, message_type="group",
                    message=[dict(type="video", data=dict(file=calls.fresh_name, file_size=len(ORIGINAL),
                                                          url=calls.fresh_url)),
                             dict(type="text", data=dict(text=calls.fresh_words))])

    def decode(raw, *, sound):
        calls.decodes.append((raw, sound))
        return video_decode.Sample((FRAME,), AUDIO if sound else "", 8.0, True)

    async def chat(prompt, **options):
        calls.chats.append(options)
        refs = options["image_urls"]
        assert options["provider_id"] == "custom-vision" and options["require_vision"]
        if options["vision_task"] == "video_reply":
            calls.audio.append(gv.authorize(ROOM, provider, refs, prompt, options["system"], cfg))
            return "视频内容"
        from chat_dynamics.services.vision_route import authorize_astra
        authorize_astra(ROOM, provider, refs, prompt, options["system"], options["vision_task"], cfg)
        return "截图内容"

    async def run(words, *, direct=("video",), quoted=(), url=CDN, quote_words="", ambient=False, followup=""):
        extras = {}
        calls.mid, calls.author = ("102", "31") if "video" in direct else ("101", "32")

        def components(types, origin):
            result = []
            for kind in types:
                if kind == "video":
                    address = url if origin == "current" or "video" not in direct else CDN + "-quoted"
                    result.append(Video(file=NAME, url=address, file_size=len(ORIGINAL)))
                elif kind == "image":
                    result.append(Image(file=origin + ".png"))
            return result

        parts = components(direct, "current")
        if quoted:
            chain = components(quoted, "quoted")
            if quote_words:
                chain.append(Plain(text=quote_words))
            parts.insert(0, Reply(chain=chain, sender_id="32", id="101"))
        parts.append(Plain(text=words))
        event = NS(get_messages=lambda: parts, get_group_id=lambda: "412", get_sender_id=lambda: "31",
                   get_platform_name=lambda: "aiocqhttp", get_self_id=lambda: BOT, unified_msg_origin=ROOM,
                   message_obj=NS(message_id="102", raw_message={}), set_extra=extras.__setitem__, get_extra=extras.get,
                   bot=NS(call_action=get_msg, _wsr_api_clients={BOT: object()}))
        fields = extract_event_fields(event, bot_id=BOT)
        text, fields = await media_intake.prepare(host, NS(runtime_tuning=cfg), event, fields, words, umo=ROOM,
                                                   group_id="412", user_id="31")
        ctx = calls.ctx = ReplyContext(ROOM, "412", "p", text, "31", "A", history=[{"id": "old", "text": "[图片]"}])
        ctx.extra.update(event=event, _vision_tuning=cfg.copy(), _cached_persona_prompt="角色", _vision_ambient=ambient,
                         routing={"explicit_mention": not ambient}, **fields)
        ask = ConversationNode("102", "31", "A", text, 100, topic_id="t", reply_to_id=fields["reply_to_id"])
        old = ConversationNode("old", "31", "A", "[图片]", 90, topic_id="t",
                               metadata={"image_attachments": [{"file_path": "history.png"}]})
        prepare_reply_image_context(ctx, dag=NS(nodes={"102": ask, "old": old}, topics={}), node=ask,
                                    routing=RoutingResult(topic_id="t"), runtime_tuning=cfg)
        batch = NS(target_items=[NS(event=event, msg_id="102", user_id="31", reply_to_id=fields["reply_to_id"])])
        if followup:
            ctx.trigger_text += "\n" + followup
            img = {"file_path": "followup.png"}
            ctx.extra["image_attachments"] = [img]
            ctx.extra["_image_context"] = dict(attached_count=1, current_anchors=["#1"])
            batch.target_items.append(NS(event=NS(), msg_id="103", user_id="31", reply_to_id="", image_attachments=[img]))
        if gv.bind(ctx, batch) or media_intake.inject(ctx):
            ctx.extra["no_learning"] = True
        assert not calls.downloads and not calls.messages and not calls.streams
        return await generate_host_reply(host, NS(chat=chat), ctx, configured_provider_id="custom-vision")

    monkeypatch.setattr(gv, "_download", download)
    monkeypatch.setattr(napcat_video, "read_stream", stream)
    monkeypatch.setattr(video_decode, "decode", decode)
    monkeypatch.setattr(media_intake.decode, "audio", lambda *_: pytest.fail("generic audio path"))
    monkeypatch.setattr(media_intake.decode, "frames", lambda *_: pytest.fail("generic video path"))
    calls.run = run
    return calls


@pytest.mark.parametrize("direct,quoted,words,origin", [
    (("image",), ("video",), "请读我刚发的这张截图上写了什么字？", "current"),
    (("image",), ("video",), "截图上一个字是什么？", "current"),
    (("image",), ("video",), "请读截图上的这段文字", "current"),
    (("image",), ("video",), "这张截图上引用了哪句话？", "current"),
    (("image",), ("video",), "只看我刚发的截图，不要看引用的视频", "current"),
    (("image",), ("video",), "别看视频，只读这张截图", "current"),
    (("video",), ("image",), "我引用的图片上写了什么字？", "quoted"),
    (("image", "video"), (), "只看这张图片", "current"),
    (("image",), ("image", "video"), "只读引用里的截图", "quoted"),
    (("image", "video"), ("image",), "请看我刚发的截图", "current"),
])
def test_v03_explicit_image_skips_unrelated_clip(scene, direct, quoted, words, origin):
    assert asyncio.run(scene.run(words, direct=direct, quoted=quoted)) == "截图内容"
    assert not scene.downloads and not scene.messages and not scene.decodes and not scene.audio
    assert len(scene.chats) == 1 and scene.chats[0]["image_urls"] == [origin + ".png"]
    assert scene.chats[0]["vision_task"] == "vision_reply"


@pytest.mark.parametrize("direct,quoted,words,url", [
    (("image",), ("video",), "引用的旧视频说了什么？", CDN),
    (("image",), ("video",), "我引用的这条视频里说了什么？", CDN),
    (("image",), ("video",), "视频里的人拿了一张车票吗？", CDN),
    (("video",), ("image",), "我刚发的视频说了什么", CDN),
    (("video",), ("video",), "只看引用的那段视频", CDN + "-quoted"),
    (("video",), ("video",), "我刚发的这段视频讲了什么？", CDN),
    (("video", "image"), (), "视频里说了什么", CDN),
    (("image",), ("video",), "声音是不是太小了？", CDN),
])
def test_v03_choose_one_video_only(scene, direct, quoted, words, url):
    assert asyncio.run(scene.run(words, direct=direct, quoted=quoted)) == "视频内容"
    assert scene.downloads == [url] and len(scene.chats) == 1
    assert scene.chats[0]["image_urls"] == [FRAME] and scene.audio == [AUDIO]
    assert not scene.ctx.extra["image_attachments"] and not scene.ctx.extra["reply_image_attachments"]


@pytest.mark.parametrize("text", ["请看一下", "这个呢", "这条呢", "", "截图和视频都有什么内容？"])
@pytest.mark.parametrize("ambient", [False, True])
def test_v03_clarify_mixed_input_without_reading_or_sending(scene, text, ambient):
    answer = asyncio.run(scene.run(text, direct=("image",), quoted=("video",), ambient=ambient))
    if ambient:
        assert answer == "[SKIP]"
    else:
        assert "图" in answer and "视频" in answer and "？" in answer
    assert not scene.downloads and not scene.messages and not scene.decodes and not scene.chats


def test_v03_quoted_video_and_screenshot_can_arrive_in_one_coalesced_batch(scene):
    result = asyncio.run(scene.run("", direct=(), quoted=("video",), followup="读一下我刚发的这张截图"))
    assert result == "截图内容" and scene.chats[0]["image_urls"] == ["followup.png"]
    assert not scene.downloads and not scene.messages and not scene.decodes


@pytest.mark.parametrize("words", ["截图只在本地看", "别上传，只读这张截图", "不要看截图，别看视频", "不要上云，只看截图"])
def test_v03_image_choice_retains_privacy_veto(scene, words):
    asyncio.run(scene.run(words, direct=("image",), quoted=("video",)))
    assert not scene.downloads and not scene.messages and not scene.decodes and not scene.chats


def test_v02_explicit_missing_quote_is_not_replaced_by_a_current_clip(scene):
    result = asyncio.run(scene.run("我引用的这张图片是什么颜色？", direct=("video",), quoted=("missing",)))
    assert "再发" in result
    assert not scene.downloads and not scene.messages and not scene.chats


@pytest.mark.parametrize("text", [
    "声音是不是太小了？", "声音听不清，帮我听听说了什么", "音频和画面不同步吗？", "视频中声音特别好听",
    "声音不太清楚", "声音和剧情有关吗", "声音区别大吗？", "能不能听听说了啥", "声音是否被关闭了？",
    "视频是不是静音了？", "这段视频静音了吗？", "刚才的声音特别清楚", "声音不能再大点吗？",
])
def test_v06_audio_question_keeps_audio(scene, text):
    assert asyncio.run(scene.run(text)) == "视频内容"
    assert scene.decodes == [(ORIGINAL, True)] and scene.audio == [AUDIO]


@pytest.mark.parametrize("text", [
    "只看画面", "声音听不清，只看画面", "请静音看这段", "别听声音", "忽略音频", "去掉原声", "声音先关掉",
    "关闭音轨", "音轨不要提取", "请不要分析声音", "不听音频", "把音频关了", "不要转写音轨", "音频别听",
    "音轨请关一下", "声音就不要听了", "请把声音关掉，只读字幕",
])
def test_v06_explicit_audio_opt_out_allows_only_frames(scene, text):
    assert asyncio.run(scene.run(text)) == "视频内容"
    assert scene.decodes == [(ORIGINAL, False)] and scene.audio == [""]


@pytest.mark.parametrize("words", ["声音不要分析这个视频", "别听声音，也别看视频", "只看画面，禁止上传视频"])
def test_v06_mute_never_erases_a_video_ban(scene, words):
    assert "不看" in asyncio.run(scene.run(words))
    assert not scene.downloads and not scene.messages and not scene.decodes and not scene.chats


@pytest.mark.parametrize("problem", ["403", "transport", "timeout", "empty", "short", "wrong_digest"])
def test_a03_invalid_direct_clip_refreshes_once_then_verifies_original(scene, problem):
    response = httpx.Response(403, request=httpx.Request("GET", CDN))
    scene.responses = [{"403": httpx.HTTPStatusError("expired", request=response.request, response=response),
                        "transport": httpx.ReadError("truncated"), "timeout": TimeoutError(),
                        "empty": b"", "short": b"x", "wrong_digest": b"x" * len(ORIGINAL)}[problem]]
    result = asyncio.run(scene.run("看视频"))
    assert result == "视频内容" and scene.downloads == [CDN]
    assert len(scene.messages) == len(scene.streams) == 1 and scene.decodes == [(ORIGINAL, True)]


@pytest.mark.parametrize("bad_fresh", [False, True])
def test_a03_fresh_url_must_match_too(scene, bad_fresh):
    scene.fresh_url = CDN + "-refreshed"
    scene.responses = [httpx.ReadTimeout("expired"), b"?" * len(ORIGINAL) if bad_fresh else ORIGINAL]
    assert asyncio.run(scene.run("看视频")) == "视频内容"
    assert scene.downloads == [CDN, scene.fresh_url] and len(scene.messages) == 1
    assert len(scene.streams) == int(bad_fresh) and scene.decodes == [(ORIGINAL, True)]


@pytest.mark.parametrize("failure", ["identity", "stream"])
def test_a03_never_decode_bad_bytes_or_unrelated_fresh_clip(scene, failure):
    scene.responses = [b"x" * len(ORIGINAL)]
    if failure == "identity":
        scene.fresh_name = "a" * 32 + ".mp4"
        scene.fresh_url = CDN + "-other"
    else:
        scene.stream_error = True
    answer = asyncio.run(scene.run("看视频"))
    assert "视频" in answer and "发" in answer and not scene.decodes and not scene.chats
    assert scene.downloads == [CDN] and len(scene.messages) == 1 and len(scene.streams) == int(failure == "stream")


@pytest.mark.parametrize("headers,body,retry", [
    ({"content-length": str(len(ORIGINAL)), "content-type": "video/mp4"}, ORIGINAL, False),
    ({"content-type": "application/octet-stream"}, ORIGINAL, False),
    ({"content-length": "0"}, b"", True),
    ({"content-length": "200"}, ORIGINAL, True),
    ({"content-length": "unknown"}, ORIGINAL, True),
    ({"content-encoding": "gzip"}, ORIGINAL, True),
    ({"content-type": "text/html"}, b"<html>expired</html>", True),
    ({"content-type": "application/json"}, b'{"error":"expired"}', True),
    ({"content-type": "video/mp4"}, b"?" * len(ORIGINAL), True),
])
def test_a03_http_response_cannot_bypass_identity_and_length_checks(scene, monkeypatch, headers, body, retry):
    requested = []
    client = httpx.AsyncClient

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body

    def send(req):
        requested.append(str(req.url))
        return httpx.Response(200, headers=headers, stream=Stream())

    def create(**kw):
        assert kw["trust_env"] is False and kw["follow_redirects"] is False
        return client(transport=httpx.MockTransport(send), **kw)

    monkeypatch.setattr(gv, "_download", scene.real_download)
    monkeypatch.setattr(gv.httpx, "AsyncClient", create)
    assert asyncio.run(scene.run("看视频")) == "视频内容"
    assert requested == [CDN] and len(scene.messages) == len(scene.streams) == int(retry)
    assert scene.decodes == [(ORIGINAL, True)]


@pytest.mark.parametrize("field", ["file_md5", "md5", "file"])
def test_a03_matching_digest_is_required_even_without_a_size(field):
    identity = napcat_video.download_identity({field: NAME if field == "file" else NAME[:32].upper()})
    assert napcat_video.verify_download(identity, ORIGINAL) == ORIGINAL
    with pytest.raises(napcat_video.VideoFetchError, match="content_mismatch"):
        napcat_video.verify_download(identity, b"x" * len(ORIGINAL))


def test_a03_cancellation_never_restarts_a_download(scene):
    scene.responses = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scene.run("看一下视频"))
    assert scene.downloads == [CDN] and not scene.messages and not scene.streams and not scene.chats


def test_a03_same_link_is_not_retried_after_get_msg(scene):
    scene.fresh_url = CDN
    scene.responses = [httpx.ConnectTimeout("expired")]
    assert asyncio.run(scene.run("看视频")) == "视频内容"
    assert scene.downloads == [CDN] and len(scene.messages) == len(scene.streams) == 1
    assert scene.decodes == [(ORIGINAL, True)]


def test_a04_new_mute_survives_a_failed_direct_and_fresh_link(scene):
    scene.fresh_url = CDN + "-refreshed"
    scene.responses = [b"", b"x" * len(ORIGINAL)]
    scene.fresh_words = "请只看画面"
    assert asyncio.run(scene.run("视频里是什么？", direct=(), quoted=("video",))) == "视频内容"
    assert len(scene.messages) == len(scene.streams) == 1
    assert scene.decodes == [(ORIGINAL, False)] and scene.audio == [""]


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("condition", ["initial", "refreshed", "both", "cdn", "fresh_cdn", "deny"])
def test_a04_mute_is_monotone_through_qq_refresh(scene, quoted, condition):
    initial = condition in ("initial", "both", "cdn")
    words = "只看画面" if initial else "看一下视频"
    scene.fresh_words = {"initial": "", "deny": "禁止分析这个视频"}.get(condition, "只看画面")
    if condition == "fresh_cdn":
        scene.fresh_url = CDN
    answer = asyncio.run(scene.run(words, direct=() if quoted else ("video",), quoted=("video",) if quoted else (),
                                   url=CDN if condition == "cdn" else WINDOWS, quote_words=words if quoted else ""))
    assert len(scene.messages) == int(condition != "cdn")
    if condition == "deny":
        assert "没读到" in answer and not scene.decodes and not scene.chats and not scene.streams
        return
    assert answer == "视频内容" and scene.decodes == [(ORIGINAL, False)] and scene.audio == [""]
    assert len(scene.streams) == int(condition not in ("cdn", "fresh_cdn"))
