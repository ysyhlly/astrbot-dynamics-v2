"""Synthetic checks for the selected remote-evidence policy."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub, ReplyContext
from chat_dynamics.services import host_knowledge, media_intake, reply_route
from chat_dynamics.services.host_adapter import bind_host_llm_gateway, generate_host_reply
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore

PID = "selected/astra"
BASE = "https://example.invalid/v1"


def provider(**changes):
    cfg = dict(id=PID, model="gpt-6.3-astra", type="openai_responses", enable=True,
               api_base=BASE, provider_source_id="selected", modalities=["text"], proxy="")
    cfg.update(changes)
    return NS(provider_config=cfg, client=NS(base_url=BASE + "/"), chosen_api_key="test")


def context(trigger_text="你可以读取这个聊天记录嘛", **extra):
    ctx = ReplyContext("qq:GroupMessage:g", "g", "p", trigger_text, "u")
    ctx.extra.update(_remote_evidence_provider=PID,
                     _vision_tuning=dict(media_input_mode="host", media_understand_reply_enabled=True,
                                         media_privacy_strict=False))
    ctx.extra.update(extra)
    return ctx


def test_selected_astra_can_receive_media_and_knowledge_evidence():
    ctx = context()
    p = provider()
    assert host_knowledge.remote_allowed(ctx, p, PID)
    assert media_intake.provider_allowed(p, PID, ctx)


@pytest.mark.parametrize("changes", [
    {"enable": False}, {"id": "other"}, {"model": "other-model"}, {"type": "openai_chat_completion"},
    {"chosen_api_key": ""},
])
def test_remote_evidence_requires_the_current_astra_identity(changes):
    ctx = context()
    p = provider(**{k: v for k, v in changes.items() if k != "chosen_api_key"})
    if "chosen_api_key" in changes:
        p.chosen_api_key = changes["chosen_api_key"]
    assert not host_knowledge.remote_allowed(ctx, p, PID)
    assert not media_intake.provider_allowed(p, PID, ctx)


@pytest.mark.parametrize("extra", [
    {"_remote_evidence_provider": "other"}, {"_core_local_text": True}, {"_models_local_text": True},
    {"_vision_tuning": {"media_input_mode": "off", "media_understand_reply_enabled": True,
                        "media_privacy_strict": False}},
    {"_vision_tuning": {"media_input_mode": "host", "media_understand_reply_enabled": False,
                        "media_privacy_strict": False}},
    {"_vision_tuning": {"media_input_mode": "host", "media_understand_reply_enabled": True,
                        "media_privacy_strict": True}},
    {"trigger_text": "只在本机读取，不上云"},
])
def test_privacy_or_route_flags_block_remote_evidence(extra):
    assert not host_knowledge.remote_allowed(context(_untrusted_media=True, **extra), provider(), PID)


def test_media_transient_requires_the_same_selected_provider():
    ctx = context()
    ctx.extra.update(_untrusted_media=True, _media_transient=object())
    assert not media_intake.transient(ctx, provider(), provider_id=PID)
    assert not media_intake.provider_allowed(provider(), "other", ctx)


@pytest.mark.parametrize("media", [True, False])
@pytest.mark.parametrize("failed", [True, False])
def test_selected_reply_gateway_never_falls_back(media, failed):
    ctx = context(_tiered_tools=True, _cached_persona_prompt="回答问题")
    parts = [NS(type="Plain", text=ctx.trigger_text)]
    event = NS(unified_msg_origin=ctx.umo, get_group_id=lambda: "g", get_sender_id=lambda: "u",
               message_obj=NS(message_id="m", raw_message={}), get_messages=lambda: parts)
    ctx.extra["event"] = event
    tuning = ctx.extra["_vision_tuning"]
    calls = []

    async def generate(**kwargs):
        calls.append(kwargs)
        if failed:
            raise TimeoutError
        return "收到"

    providers = {PID: provider(), "backup": NS(provider_config={"id": "backup"})}
    host = NS(get_provider_by_id=providers.get, llm_generate=generate,
              get_config=lambda **kw: {"provider_settings": {"fallback_chat_models": ["backup"]}},
              tool_loop_agent=lambda **kw: pytest.fail("unexpected tools"))
    llm = DynamicsHub().llm
    bind_host_llm_gateway(host, llm, lambda: CoreConfig(reply_provider=PID), get_tuning=lambda: tuning)
    if media:
        nodes = [NS(type="Node", content=[NS(type="Plain", text="转发正文" * 110 + f"第{i}条")]) for i in range(24)]
        parts.extend([NS(type="Nodes", nodes=nodes), NS(type="Share", title="分享标题"),
                      NS(type="File", name="doc.txt", file_="附件文字".encode())])
        asyncio.run(media_intake.prepare(host, NS(runtime_tuning=tuning), event, {"msg_id": "m"}, ctx.trigger_text,
                                         umo=ctx.umo, group_id="g", user_id="u"))
        assert media_intake.inject(ctx)
    assert host_knowledge.restricted(ctx)
    answer = asyncio.run(generate_host_reply(host, llm, ctx, configured_provider_id=PID))
    assert (answer == "收到") is not failed
    request, = calls
    assert request["chat_provider_id"] == PID and "tools" not in request
    if media:
        for token in ("第0条", "第23条", "附件文字", "分享标题"):
            assert token in request["prompt"] and token not in request["system_prompt"]
            assert token not in repr(ctx.extra["_rl_rollout"])


def test_forward_question_uses_the_senders_own_record_through_scheduler(tmp_path, monkeypatch):
    async def run():
        hub = DynamicsHub()
        handle = hub.register_extension("chat_dynamics", "2.6.2", official=True)
        store = CoreSessionStore(tmp_path / "forward.db")
        store.init()
        requests = []
        sent = []
        selected = provider()
        room = "qq:GroupMessage:412"
        tuning = context().extra["_vision_tuning"]

        async def gen(**kwargs):
            requests.append(kwargs)
            return "读到了"

        async def respond(ctx, decision):
            return await reply_route.dispatch(plugin, ctx, generate_host_reply)

        async def deliver(umo, group, text, metadata):
            sent.append(text)
            return ["stub"]

        host = NS(llm_generate=gen, get_provider_by_id=lambda pid: selected if pid == PID else None)
        scheduler = CoreDialogueScheduler(handle=handle, config=CoreConfig(enable=True, takeover_all=True, reply_provider=PID),
                                          store=store, reply_generator=respond, segment_sender=deliver,
                                          sleep_fn=lambda _: asyncio.sleep(0))
        scheduler.runtime_tuning.update(tuning)
        scheduler.decider.configure(semantic_completion_enabled=False)
        plugin = NS(context=host, raw_config={"reply_provider": "old"}, scheduler=scheduler, handle=handle)
        bind_host_llm_gateway(host, handle.llm, lambda: scheduler.config, get_tuning=lambda: scheduler.runtime_tuning)

        async def ingest(mid, sender, words, *segments):
            event = NS(unified_msg_origin=room, get_group_id=lambda: "412", get_sender_id=lambda: sender,
                       message_obj=NS(message_id=mid, raw_message={}),
                       get_messages=lambda: [*segments, NS(type="Plain", text=words)])
            text, _ = await media_intake.prepare(host, scheduler, event, {"msg_id": mid}, words,
                                                  umo=room, group_id="412", user_id=sender)
            assert await scheduler.ingest_message(umo=room, group_id="412", user_id=sender, sender_name=sender,
                                                  text=text, msg_id=mid, event=event, bot_id="bot", persona_id="p",
                                                  persona_prompt="简洁回答", mentioned_users=["bot"] if words else [])
            return event

        try:
            await ingest("a", "31", "", NS(type="Forward", content="正确记录A"))
            await ingest("b", "32", "", NS(type="Forward", content="旁人记录B"))
            await ingest("c", "31", "你可以读取这个聊天记录嘛")
            await scheduler.debounce.flush_session(room)
            own = [r for r in requests if "你可以读取这个聊天记录嘛" in r["prompt"]]
            assert own and sent and own[0]["chat_provider_id"] == PID
            assert "正确记录A" in own[0]["prompt"] and "旁人记录B" not in own[0]["prompt"]
            assert "正确记录A" not in own[0]["system_prompt"]
            monkeypatch.setattr(media_intake, "_FORWARD_LOOKBACK", 0.0)
            await ingest("d", "31", "", NS(type="Forward", content="已过期"))
            await asyncio.sleep(0.01)
            expired = await ingest("e", "31", "可以读取这条聊天记录吗")
            assert media_intake._get(expired, media_intake._KEY) is None
        finally:
            await scheduler.close()
            store.close()
            handle.dispose()

    asyncio.run(run())


def media_event(ctx, mid, *parts, raw=None):
    return NS(unified_msg_origin=ctx.umo, get_group_id=lambda: ctx.group_id, get_sender_id=lambda: ctx.sender_id,
              get_platform_name=lambda: "aiocqhttp", get_self_id=lambda: "100",
              message_obj=NS(message_id=mid, raw_message=raw or {}), get_messages=lambda: list(parts))


async def prepare_media(ctx, event, **fields):
    ctx.extra["event"] = event
    ctx.trigger_text, _ = await media_intake.prepare(
        NS(), NS(runtime_tuning=ctx.extra["_vision_tuning"]), event, {"msg_id": event.message_obj.message_id, **fields},
        ctx.trigger_text, umo=ctx.umo, group_id=ctx.group_id, user_id=ctx.sender_id,
    )
    assert media_intake.inject(ctx)


async def generate(ctx, live, selected):
    async def unexpected(**kw):
        pytest.fail("Media did not retain the most restrictive policy")

    host = NS(llm_generate=unexpected, tool_loop_agent=unexpected, get_provider_by_id=lambda pid: selected)
    llm = DynamicsHub().llm
    bind_host_llm_gateway(host, llm, lambda: CoreConfig(reply_provider=PID), get_tuning=lambda: live)
    return await generate_host_reply(host, llm, ctx, configured_provider_id=PID)


@pytest.mark.parametrize("denied", [{"media_privacy_strict": True}, {"media_understand_reply_enabled": False}])
def test_native_images_and_history_honor_explicit_privacy_even_with_blank_reader(denied):
    from chat_dynamics.services.image_context import execute_inspect_recent_images
    from chat_dynamics.services.image_intent import shield_incoming

    ctx = context("请看图", image_attachments=[{"file_path": "raw.png"}], _tiered_tools=True)
    tuning = ctx.extra["_vision_tuning"]
    tuning.update(vision_provider="", **denied)
    images = {"image_attachments": [{}], "reply_image_attachments": [{}]}
    assert shield_incoming(tuning, ctx.trigger_text, images, None) and not images
    result = asyncio.run(generate(ctx, tuning, provider(type="openai_chat_completion", model="native")))
    assert "不细看" in result
    assert not asyncio.run(execute_inspect_recent_images(NS(runtime_tuning=tuning), None, NS()))["ok"]


@pytest.mark.parametrize("preprocessed", [True, False])
def test_voice_local_intent_is_sticky_across_transcription(monkeypatch, preprocessed):
    words = "只在本机读取，不上云"
    ctx = context(words if preprocessed else "")
    calls = []

    async def transcribe(*args):
        calls.append(True)
        return words

    monkeypatch.setattr(media_intake.decode, "payload", lambda *a: b"audio")
    monkeypatch.setattr(media_intake.decode, "audio", lambda *a: (b"wav", "audio"))
    monkeypatch.setattr(media_intake, "_transcribe", transcribe)
    record = NS(type="Record")
    if preprocessed:
        ev = media_event(ctx, "1", NS(type="Plain", text=words), record, raw={"message": [{"type": "record"}]})
    else:
        ev = media_event(ctx, "1", record, record)
    asyncio.run(prepare_media(ctx, ev))
    assert len(calls) == int(not preprocessed)
    assert ctx.extra["_media_local_only"]
    assert "本机" in asyncio.run(generate(ctx, ctx.extra["_vision_tuning"], provider()))


@pytest.mark.parametrize("change", [{"media_privacy_strict": True}, {"media_understand_reply_enabled": False},
                                    {"media_input_mode": "local"}])
@pytest.mark.parametrize("loosen", [True, False])
def test_media_policy_is_intersection_of_arrival_turn_and_gateway(change, loosen):
    ctx = context(_tiered_tools=True)
    live = ctx.extra["_vision_tuning"].copy()
    if loosen:
        ctx.extra["_vision_tuning"].update(change)
    else:
        live.update(change)
    ev = media_event(ctx, "1", NS(type="Forward", content="never-forward"))
    asyncio.run(prepare_media(ctx, ev))
    if loosen:
        ctx.extra["_vision_tuning"] = live
    answer = asyncio.run(generate(ctx, live, provider()))
    assert "never-forward" not in answer


def test_forward_linking_respects_arrival_order_and_quoted_authorship():
    async def run():
        room = context()
        session = NS(umo=room.umo, group_id="g", is_private=False, recent_forwards={}, dag=NS(nodes={}))
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(**kw):
            started.set()
            await release.wait()
            return {"messages": [{"message": "old"}]}

        async def post(mid, segment=None, quoted=False):
            ctx = context("我刚才发的这份聊天记录里有什么？")
            ev = media_event(ctx, mid, segment, NS(type="Plain", text=ctx.trigger_text))
            ev.bot = NS(call_action=fetch)
            if segment:
                await prepare_media(ctx, ev, reply_to_id="7" if quoted else "", reply_sender_id="v" if quoted else "")
            node = NS(msg_id=mid, text=ctx.trigger_text, reply_to_id="7" if quoted else "", user_id="u")
            session.dag.nodes[mid] = node
            media_intake.link_forward(session, ev, node, ctx.extra["_vision_tuning"])
            return media_intake._get(ev, media_intake._KEY).rows

        old = asyncio.create_task(post("1", NS(type="Forward", id="f1")))
        await asyncio.wait_for(started.wait(), 2)
        await post("2", NS(type="Forward", content="mine"))
        release.set()
        await old
        await post("2", NS(type="Forward", content="duplicate"))
        assert await post("3", NS(type="Reply", chain=[NS(type="Forward", content="peer")]), True) == (("合并转发", "peer"),)
        assert await post("4") == (("合并转发", "mine"),)

    asyncio.run(run())


@pytest.mark.parametrize("mismatch", [None, "self_id", "group_id", "message_id", "author", "ambiguous"])
def test_placeholder_requires_original_quoted_message_and_exact_route(mismatch):
    ctx = context()
    quote = NS(type="Reply", id="77", sender_id="peer", chain=[NS(type="Plain", text="[合并转发]")])
    event = media_event(ctx, "78", quote, NS(type="Plain", text=ctx.trigger_text))
    calls = []

    async def fetch(action, **kwargs):
        calls.append(action)
        if action == "get_forward_msg":
            assert kwargs == {"self_id": "100", "message_id": "f"}
            return {"messages": [{"message": "original"}]}
        assert kwargs == {"self_id": "100", "message_id": 77}
        original = dict(self_id="100", group_id="g", message_id="77", message_type="group",
                        sender={"user_id": "peer"}, message=[{"type": "forward", "data": {"id": "f"}}])
        if mismatch == "author":
            original["sender"]["user_id"] = "other"
        elif mismatch == "ambiguous":
            original["message"] *= 2
        elif mismatch:
            original[mismatch] = "other"
        return original

    event.bot = NS(call_action=fetch)
    asyncio.run(prepare_media(ctx, event, reply_to_id="77", reply_sender_id="peer"))
    if mismatch:
        assert calls == ["get_msg"]
        assert "再发一次" in asyncio.run(generate(ctx, ctx.extra["_vision_tuning"], provider()))
    else:
        assert calls == ["get_msg", "get_forward_msg"]
        assert "original" in media_intake.transient(ctx, provider(), provider_id=PID)
