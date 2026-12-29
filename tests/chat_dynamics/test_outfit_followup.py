"""Exercise the photo request with local fixtures, without any QQ or provider calls."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub
from chat_dynamics.services import snapshot_intent
from chat_dynamics.services.graph import ConversationDAG
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.reply_tools import _reply_tools, _subset
from dynamics_world.services.world_tools import run_tool_take_life_snapshot

U = "test-bot:GroupMessage:123"
PID = "wb_natsuume_anan"
QUESTION = "安安平常穿什么"
ANSWER = "吾辈在家基本就穿睡衣，出门喜欢宽宽松松的卫衣配阔腿裤"


def case(words="看看", *, sticker=True, question=QUESTION, answer=ANSWER, author="u", since=20, **kwargs):
    dag = ConversationDAG(U)

    def add(i, uid, content, ts, parent="", **args):
        return dag.add_message(
            msg_id=i,
            user_id=uid,
            sender_name=uid,
            text=content,
            timestamp=ts,
            is_bot=uid == "bot",
            reply_to_id=parent,
            **args,
        )

    add("q", author, question, 90)
    add("a", "bot", answer, 100, "q")
    images, items = [], []
    if sticker is not None:
        images = [{"url": "file:///never-open.png"}]
        add("m", "u", "[图片]", 99 + since, metadata={"is_sticker": sticker, "image_attachments": images})
        items.append(NS(msg_id="m", user_id="u", image_attachments=images))
        words = "[图片]\n" + words
    add("t", "u", words, 100 + since)
    items.append(NS(msg_id="t", user_id="u", image_attachments=[]))
    extra = dict(
        _vision_direct=True,
        decision={"action": "reply"},
        routing={"ongoing_bot_thread": True, "bot_is_addressee": True, "addressee_ids": ["bot"]},
        image_attachments=images,
        _image_context={"current_anchors": ["#1"] if images else []},
        _tiered_tools=True,
    )
    extra.update(kwargs)
    ctx = ReplyContext(
        U,
        "123",
        PID,
        words,
        sender_id="u",
        extra=extra,
        history=[
            dict(id="q", user_id=author, sender_name="星", text=question),
            dict(id="a", user_id="bot", is_bot=True, reply_to_id="q", text=answer),
        ],
    )
    return ctx, dag, NS(target_items=items, multi_speaker_ambient=False)


def prepare(args):
    ctx, dag, batch = args
    snapshot_intent.prepare(ctx, dag, batch, "t", "bot")
    return ctx


@pytest.mark.parametrize("staged", [True, False])
def test_timeout_after_snapshot_only_preserves_the_finished_image(staged):
    from chat_dynamics.services.host_adapter import generate_host_reply

    async def run():
        ctx = prepare(case())
        ctx.extra.update(event=NS(), _cached_persona_prompt="用中文自然聊天")
        tool = NS(name="take_life_snapshot")

        async def agent(**kwargs):
            assert kwargs["tools"].tools == [tool] and "image_urls" not in kwargs
            if staged:
                ctx.extra["_staged_attachments"] = [{"type": "image", "file_path": "example.png"}]
            raise TimeoutError

        host = NS(provider_manager=NS(llm_tools=NS(tools=[tool], get_tool=lambda name: tool)), tool_loop_agent=agent)
        llm = NS(record_usage=lambda **kw: None)
        result = generate_host_reply(host, llm, ctx, configured_provider_id="mock")
        if staged:
            assert await result == ""
        else:
            with pytest.raises(TimeoutError):
                await result

    asyncio.run(run())


@pytest.mark.parametrize(
    "text,sticker",
    [
        ("看看", True),
        ("看看", None),
        ("给我看看嘛", None),
        ("康康", True),
        ("看看你的穿搭", True),
        ("发张你的自拍", None),
    ],
)
def test_photo_only_no_inspector_no_unrelated_tools(text, sticker):
    ctx = prepare(case(text, sticker=sticker))
    assert ctx.extra.get("_outfit_request") and ctx.extra["no_learning"]
    assert not ctx.extra["image_attachments"]
    assert _subset(ctx, True) == ("snapshot", {"take_life_snapshot"})

    class Tools:
        def __init__(self, tools):
            self.tools = tools

        def get_tool(self, name):
            return next(t for t in self.tools if t.name == name)

    host = NS(
        provider_manager=NS(
            llm_tools=Tools(
                [
                    NS(name=n)
                    for n in (
                        "visual_edit_image",
                        "take_life_snapshot",
                        "send_message_to_user",
                        "inspect_recent_images",
                        "visual_generate_image",
                    )
                ]
            )
        )
    )
    tools, allowed = _reply_tools(host, ctx, True)
    assert allowed and [t.name for t in tools.tools] == ["take_life_snapshot"]
    _, prompt = build_reply_inputs(ctx)
    assert ANSWER in prompt and "[图片" not in prompt and "never-open" not in prompt


@pytest.mark.parametrize(
    "override",
    [
        dict(words="看看这张图"),
        dict(words="看看图里写的啥"),
        dict(words="看看，算了"),
        dict(words="看看，不要发图"),
        dict(words="他说给我看看"),
        dict(words="“看看”"),
        dict(words="看看你穿的内衣"),
        dict(words="别让我看看"),
        dict(question="今天吃什么"),
        dict(answer="不给看，卫衣也不给看"),
        dict(author="v"),
        dict(since=91),
        dict(sticker=False),
        dict(_vision_ambient=True),
        dict(_vision_direct=False),
        dict(multi_speaker_ambient=True),
        dict(is_private=True),
        dict(_image_context={"blocked": True}),
        dict(reply_image_attachments=[{}]),
        dict(suppress_optional_media=True),
        dict(stop_requested=True),
        dict(comfort_kind="support"),
        dict(decision={"action": "close"}),
        dict(_untrusted_media=True),
        dict(routing={"addressee_ids": ["other"], "bot_is_addressee": True}),
        dict(routing={"bot_is_addressee": False}),
    ],
)
def test_reject_false_positives(override):
    ctx = prepare(case(**override))
    assert not ctx.extra.get("_outfit_request")
    assert ctx.extra["image_attachments"]


@pytest.mark.parametrize(
    "event", ["quoted_peer", "role_change", "intervening", "recalled", "mixed", "blocked", "new_person"]
)
def test_genuine_author_and_reply_edge_required(event):
    ctx, dag, batch = case()
    if event == "quoted_peer":
        dag.nodes["t"].reply_to_id = "q"
    elif event == "role_change":
        ctx.persona_id = "other"
    elif event == "intervening":
        dag.add_message(msg_id="b", user_id="peer", sender_name="other", text="看我这个呢", timestamp=112)
    elif event == "recalled":
        dag.nodes["a"].metadata["recalled"] = True
    elif event == "mixed":
        batch.multi_speaker_ambient = True
    elif event == "blocked":
        dag.nodes["m"].metadata["image_blocked"] = True
    else:
        dag.nodes["m"].user_id = "other"
    assert not prepare((ctx, dag, batch)).extra.get("_outfit_request")


@pytest.mark.parametrize(
    "session, platform, expected",
    [("u_123", "test-bot", True), ("other_123", "test-bot", False), ("123", "other-bot", False)],
)
def test_outfit_requires_the_current_platform_and_sender_session(session, platform, expected):
    ctx, dag, batch = case()
    ctx.umo = dag.umo = f"test-bot:GroupMessage:{session}"
    ctx.extra["event"] = NS(
        unified_msg_origin=ctx.umo,
        get_platform_id=lambda: platform,
        get_group_id=lambda: "123",
        get_sender_id=lambda: "u",
    )
    prepare((ctx, dag, batch))
    assert bool(ctx.extra.get("_outfit_request")) is expected
    assert bool(ctx.extra["image_attachments"]) is not expected


@pytest.mark.parametrize("prefetch", [True, False])
def test_real_scheduler_replays_burst_and_stages_one_image(tmp_path, prefetch):
    async def run():
        path = tmp_path / "gen_example.png"
        path.write_bytes(b"mock")
        seen, sent = [], []

        async def generate(ctx, decision):
            seen.append(ctx)
            if len(seen) == 1:
                return ANSWER
            if not ctx.extra.get("_outfit_request"):
                return "no photo"

            async def produce(**kw):
                assert kw["umo"] == U and kw["sender_id"] == "u" and not kw["bypass_cooldown"]
                return {"ok": True, "snapshot": {"renderer": "visual_media", "file_path": str(path), "job_id": "job42"}}

            service = NS(snapshot=NS(handle=handle), cmd_life_snapshot=produce, _check_world_enabled=lambda: None)
            result = await run_tool_take_life_snapshot(
                service, umo=ctx.umo, persona_id=ctx.persona_id, sender_id=ctx.sender_id
            )
            assert "等待发送" in result and str(path) not in result
            return "出门穿这套"

        async def yes(*args):
            return _jev_answers(reason="ongoing_thread")

        _, sched, store = _make_scheduler(tmp_path, reply_generator=generate, sent_records=sent)
        handle = register_extension("stub_world", "1")
        sched.decider.bind_jev_evaluator(yes)
        sched.runtime_tuning.update(
            speculative_prefetch_enabled=prefetch,
            natural_dialogue_personas=[PID],
            vision_provider="demo-reader/gpt-6.3-astra",
            media_privacy_strict=False,
            media_understand_reply_enabled=True,
            astra_vision_scope="groups",
        )
        try:
            kw = dict(umo=U, group_id="123", user_id="u", sender_name="星", persona_id=PID, bot_id="bot")
            await sched.ingest_message(**kw, text=QUESTION, msg_id="q", immediate=True)
            await sched.ingest_message(
                **kw,
                text="[图片]",
                msg_id="m",
                metadata={"image_attachments": [{"type": "sticker", "url": "file:///no.png"}]},
            )
            await sched.ingest_message(**kw, text="看看", msg_id="t")
            await sched.debounce.flush_session(U)
            assert len(seen) == 2, [(z.trigger_text, z.extra.get("routing")) for z in seen]
            ctx = seen[-1]
            assert ctx.extra.get("_outfit_request"), (
                ctx.trigger_text,
                ctx.extra.get("routing"),
                ctx.extra.get("_image_context"),
            )
            assert _subset(ctx, True) == ("snapshot", {"take_life_snapshot"})
            assert [t for _, _, t, _ in sent] == [ANSWER, "出门穿这套", ""]
            assert sent[-1][3]["attachments"] == [{"type": "image", "file_path": str(path), "job_id": "job42"}]
        finally:
            await sched.close()
            store.close()
            reset_hub()

    asyncio.run(run())
