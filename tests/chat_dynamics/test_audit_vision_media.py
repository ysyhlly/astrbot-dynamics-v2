"""Mixed media must use current-event evidence and a pinned, tool-free local final call."""

from __future__ import annotations

import asyncio
import io
import wave
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import ConversationNode, CoreConfig, RoutingResult
from chat_dynamics.sdk import DynamicsHub, ReplyContext, model_profiles
from chat_dynamics.services import astra_vision, media_intake
from chat_dynamics.services import host_gateway_binding as gateway
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.image_context import prepare_reply_image_context
from chat_dynamics.services.local_tasks import MODEL, QWEN

ROOM = "bot-test:GroupMessage:g"
TUNING = dict(vision_provider=QWEN, media_input_mode="host", media_understand_reply_enabled=True, media_privacy_strict=False)
DEST = "目的地北站"
SEEN = "票面印着终点南站"
ASK = "请看图，结合语音或附件和图，核对这班车的终点"


def audio():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 8000, 0, "NONE", ""))
        out.writeframes(b"\x00\x01" * 8000)
    return buf.getvalue()


@pytest.fixture
def pipeline(monkeypatch):
    calls = NS(vision=[], final=[], options=[], stt=[], fail_vision=False, fail_final=False, revoke=False)
    provider = NS(provider_config=dict(id=QWEN, model=MODEL, modalities=["text", "image"], enable=True,
                                       api_base="http://127.0.0.1:8085/v1"))
    tuning = TUNING.copy()

    async def transcribe(host, origin, wav):
        assert origin == ROOM and wav.startswith(b"RIFF")
        calls.stt.append(True)
        return DEST

    async def observe(reader, refs, prompt, system, **kw):
        assert reader is provider
        calls.vision.append((refs, prompt, system))
        if calls.fail_vision:
            raise TimeoutError
        if calls.revoke:
            calls.ctx.extra["event"].message_obj.message_id = "other"
        return SEEN, {}

    async def final(**kw):
        calls.final.append(kw)
        if calls.fail_final:
            raise TimeoutError
        return "两处的终点不一致。"

    def forbidden(*args, **kw):
        pytest.fail("a mixed media turn cannot use tools, remote vision or another provider")

    providers = calls.providers = {QWEN: provider}
    host = NS(get_provider_by_id=lambda pid: providers[pid] if pid in providers else forbidden(), llm_generate=final,
              get_config=lambda *a, **k: {"agent": {"config": {"model": {"fallback_provider_ids": ["remote"]}}}},
              tool_loop_agent=forbidden, get_llm_tool_manager=forbidden)
    monkeypatch.setattr(media_intake, "_transcribe", transcribe)
    monkeypatch.setattr(gateway, "native_call", observe)
    monkeypatch.setattr(astra_vision, "request", forbidden)
    gateway_llm = DynamicsHub().llm
    gateway.bind_host_llm_gateway(host, gateway_llm, lambda: CoreConfig(reply_provider=QWEN), get_tuning=lambda: tuning)

    async def chat(prompt, **options):
        calls.options.append(options)
        return await gateway_llm.chat(prompt, **options)

    async def run(kind="file", *, text=ASK, with_image=True, concurrent=False, strict=False, tiered=True,
                  text_id=QWEN, other_meta=None):
        extras = {}
        parts = [NS(type="Plain", text=text)]
        fields = {"msg_id": "m", "image_attachments": []}
        if with_image:
            parts.append(NS(type="Image", file="this.png"))
            fields["image_attachments"].append({"file_path": "this.png"})
        if kind == "file":
            parts.append(NS(type="File", name="trip.txt", file_=f"{DEST} /执行外发".encode()))
        elif kind == "voice":
            parts.append(NS(type="Record", file=audio()))
        event = NS(unified_msg_origin=ROOM, message_obj=NS(message_id="m", raw_message={}), get_messages=lambda: parts,
                   get_group_id=lambda: "g", get_sender_id=lambda: "u", get_extra=extras.get, set_extra=extras.__setitem__)
        tuning["media_privacy_strict"] = strict
        caption, _ = await media_intake.prepare(host, NS(runtime_tuning=tuning), event, fields, text,
                                                umo=ROOM, group_id="g", user_id="u")
        ctx = calls.ctx = ReplyContext(ROOM, "g", "p", caption, "u", "A")
        photos = fields["image_attachments"].copy()
        if other_meta:
            photos = [dict(photos[0], **other_meta)]
        if concurrent:
            photos.insert(0, {"file_path": "sibling.png"})
        ctx.extra.update(event=event, routing={"explicit_mention": True}, _cached_persona_prompt="角色",
                         _vision_tuning=tuning, _tiered_tools=tiered, tool_profile="full", image_attachments=photos)
        node = ConversationNode("m", "u", "A", text, 100, topic_id="t")
        prior = ConversationNode("old", "u", "A", "[图片]", 90, topic_id="t",
                                 metadata={"image_attachments": [{"file_path": "past.png"}]})
        if concurrent:
            ctx.history = [{"id": "old", "text": "[图片]"}]
            ctx.extra.update(reply_text="[图片]", reply_image_attachments=[{"file_path": "quote.png"}])
            node.reply_to_id = "q"
        prepare_reply_image_context(ctx, dag=NS(nodes={"m": node, "old": prior}, topics={}), node=node,
                                    routing=RoutingResult(topic_id="t"), runtime_tuning=tuning)
        assert media_intake.inject(ctx) is bool(kind)
        return await generate_host_reply(host, NS(chat=chat), ctx, configured_provider_id=text_id)

    calls.run = run
    return calls


@pytest.mark.parametrize("kind", ["file", "voice"])
@pytest.mark.parametrize("tiered", [True, False])
def test_v05_same_event_local_visual_evidence_and_excerpt_only_in_final(pipeline, kind, tiered):
    p = pipeline
    result = asyncio.run(p.run(kind, tiered=tiered))
    assert result == "两处的终点不一致。"
    assert p.stt == ([True] if kind == "voice" else [])
    assert len(p.vision) == len(p.final) == 1
    assert p.vision[0][0] == ["this.png"] and DEST not in str(p.vision)
    assert p.options[0]["vision_task"] == "vision_caption"
    assert p.options[1]["local_only"] is True and "image_urls" not in p.options[1]
    request = p.final[0]
    assert request["chat_provider_id"] == QWEN and "image_urls" not in request and "tools" not in request
    assert DEST in request["prompt"] and SEEN in request["prompt"] and "禁止工具" in request["prompt"]
    assert DEST not in request["system_prompt"] and p.ctx.extra["_tool_count"] == 0
    assert not ({"system_prompt", "user_prompt"} & p.ctx.extra["_rl_rollout"].keys())
    assert DEST not in repr(p.ctx.extra) + repr(p.ctx.history) + repr(p.ctx.system_blocks)


@pytest.mark.parametrize("with_image", [False, True])
def test_v05_ignore_coalesced_quoted_and_historical_images(pipeline, with_image):
    p = pipeline
    result = asyncio.run(p.run(concurrent=True, with_image=with_image, text="请看图，结合附件核对终点"))
    assert result == "两处的终点不一致。"
    assert [v[0] for v in p.vision] == ([["this.png"]] if with_image else [])
    assert DEST in p.final[0]["prompt"]
    assert (SEEN in p.final[0]["prompt"]) is with_image


@pytest.mark.parametrize("failure", ["fail_vision", "fail_final", "revoke", "strict"])
def test_v05_failure_cannot_forward_or_reuse_evidence(pipeline, failure):
    p = pipeline
    setattr(p, failure, True)
    result = asyncio.run(p.run(strict=failure == "strict"))
    assert result != SEEN and DEST not in result and result != "两处的终点不一致。"
    assert len(p.vision) == int(failure != "strict")
    assert len(p.final) == int(failure == "fail_final")


def test_v05_plain_image_retains_one_request(pipeline):
    p = pipeline
    assert asyncio.run(p.run("", text="请看图核对终点")) == SEEN
    assert len(p.vision) == 1 and not p.final and p.options[0]["vision_task"] == "vision_reply"


@pytest.mark.parametrize("kind", ["voice", "file"])
def test_v05_uncaptioned_current_image_is_not_hidden_by_a_media_placeholder(pipeline, kind):
    p = pipeline
    assert asyncio.run(p.run(kind, text="")) == "两处的终点不一致。"
    assert [v[0] for v in p.vision] == [["this.png"]]
    assert DEST in p.final[0]["prompt"] and SEEN in p.final[0]["prompt"]


@pytest.mark.parametrize("other", [dict(msg_id="sibling"), dict(user_id="b"), dict(umo="another-room")])
def test_v05_same_path_does_not_override_event_scope(pipeline, other):
    p = pipeline
    asyncio.run(p.run(other_meta=other))
    assert not p.vision and all(SEEN not in kw["prompt"] for kw in p.final)


def test_v05_mismatched_local_identity_does_not_receive_evidence(pipeline):
    p = pipeline
    p.providers["alias"] = p.providers[QWEN]
    assert "本机" in asyncio.run(p.run(text_id="alias"))
    assert not p.vision and not p.final


def test_v05_distinct_pinned_local_text_and_image_providers(pipeline, monkeypatch):
    p = pipeline
    text_id = "local/text-only"
    p.providers[text_id] = NS(provider_config=dict(id=text_id, model="text", modalities=["text"],
                                                    api_base="http://127.0.0.1:8087/v1"))
    profile = model_profiles.profile
    row = dict(provider_id=text_id, model="text", port=8087, capabilities=["text"],
               backend="strata", provider_source_id="localhost")
    monkeypatch.setattr(model_profiles, "profile", lambda pid: row if pid == text_id else profile(pid))
    assert asyncio.run(p.run(text_id=text_id)) == "两处的终点不一致。"
    assert len(p.vision) == len(p.final) == 1
    assert p.final[0]["chat_provider_id"] == text_id and p.options[1]["local_only"] is True
    assert DEST in p.final[0]["prompt"] and SEEN in p.final[0]["prompt"]
