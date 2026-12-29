"""Exercise selection across the actual debounce, prefetch and delivery path with local fakes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services import astra_vision, group_video, media_intake, vision_route
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.local_tasks import MODEL, QWEN
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore, RecentImageStore

ROOM = "bot-test:GroupMessage:412"


@pytest.mark.parametrize("prefetch", [False, True])
@pytest.mark.parametrize("case", ["expired", "clip", "document", "coalesced"])
def test_selected_evidence_survives_scheduler_and_delivery(tmp_path, monkeypatch, case, prefetch):
    async def run():
        hub = DynamicsHub()
        handle = hub.register_extension("chat_dynamics", "2.0.0", official=True)
        store = CoreSessionStore(tmp_path / "ephemeral.db")
        store.init()
        images = RecentImageStore(store)
        current = tmp_path / "this.png"
        current.write_bytes(b"screenshot")
        other = tmp_path / "original.png"
        other.write_bytes(b"other")
        text = {"expired": "我引用的这张图片是什么颜色？", "clip": "请读我刚发的这张截图上写了什么字？",
                "document": "请看图，结合附件核对终点", "coalesced": "请比较这两张图片"}[case]
        pid = "custom-vision" if case == "clip" else QWEN
        base = "https://vision.example.invalid/gateway/v1"
        reader = NS(provider_config=dict(id=pid, enable=True, model=astra_vision.MODEL, type="openai_responses",
                                        provider_source_id="custom-source", modalities=["text", "image", "audio"],
                                        api_base=base), client=NS(base_url=base), chosen_api_key="fake")
        if pid == QWEN:
            reader = NS(provider_config=dict(id=pid, model=MODEL, modalities=["text", "image"],
                                             api_base="http://127.0.0.1:8085/v1"))
        tuning = dict(vision_provider=pid, media_privacy_strict=False, media_understand_reply_enabled=True,
                      astra_vision_scope="groups", astra_group_video="av", media_video_vision=True,
                      media_input_mode="host", speculative_prefetch_enabled=prefetch)
        calls, replies, contexts = [], [], []

        def forbidden(*a, **kw):
            pytest.fail("unexpected video, external or tool path")

        monkeypatch.setattr(group_video, "_read", forbidden)
        host = NS(get_provider_by_id=lambda _: reader, tool_loop_agent=forbidden, llm_generate=forbidden)

        async def chat(prompt, **kw):
            calls.append((prompt, kw))
            if case == "clip":
                vision_route.authorize_astra(ROOM, reader, kw["image_urls"], prompt, kw["system"], kw["vision_task"], tuning)
                return "截图是南站"
            if case == "document" and kw.get("vision_task") == "vision_caption":
                return "票面是南站"
            return "两个地点不一样"

        async def generate(ctx, decision):
            contexts.append(ctx)
            return await generate_host_reply(host, NS(chat=chat), ctx, configured_provider_id=pid)

        async def deliver(umo, group, result, meta):
            assert (umo, group) == (ROOM, "412")
            replies.append(result)
            return ["synthetic"]

        sched = CoreDialogueScheduler(handle=handle, config=CoreConfig(enable=True, takeover_all=True, reply_provider=pid),
                                      store=store, image_store=images, reply_generator=generate, segment_sender=deliver,
                                      sleep_fn=lambda _: asyncio.sleep(0))
        sched.runtime_tuning.update(tuning)
        sched.decider.configure(semantic_completion_enabled=False)
        common = dict(umo=ROOM, group_id="412", user_id="31", sender_name="A", bot_id="bot",
                      persona_id="anan", persona_prompt="请简洁回答")
        try:
            if case in {"coalesced", "expired"}:
                assert await sched.ingest_message(**common, text="[图片]", msg_id="100",
                                                  metadata={"image_attachments": [{"file_path": str(other)}]})
            parts = [NS(type="Plain", text=text)]
            fields = dict(msg_id="102")
            if case == "document":
                parts.append(NS(type="File", name="trip.txt", file_="附件是北站".encode()))
            if case == "clip":
                parts.append(NS(type="Reply", id="101", sender_id="32", chain=[NS(type="Video", file=b"must skip")]))
                fields.update(reply_text="[视频]", reply_sender_id="32", reply_to_id="101")
            if case in {"clip", "document"}:
                parts.append(NS(type="Image", file=str(current)))
                fields.update(image_attachments=[{"file_path": str(current)}])
            if case == "coalesced":
                fields.update(reply_text="[图片]", reply_sender_id="31", reply_to_id="100",
                              reply_image_attachments=[{"file_path": str(current)}])
            if case == "expired":
                fields.update(reply_text="[图片]", reply_sender_id="32", reply_to_id="unavailable")
            extras = {}
            event = NS(get_messages=lambda: parts, get_group_id=lambda: "412", get_sender_id=lambda: "31",
                       get_platform_name=lambda: "aiocqhttp", get_self_id=lambda: "bot", unified_msg_origin=ROOM,
                       message_obj=NS(message_id="102", raw_message={}), set_extra=extras.__setitem__, get_extra=extras.get)
            caption, meta = await media_intake.prepare(host, sched, event, fields, text, umo=ROOM,
                                                       group_id="412", user_id="31")
            assert await sched.ingest_message(**common, text=caption, msg_id="102", event=event, mentioned_users=["bot"],
                                              reply_to_id=fields.get("reply_to_id", ""), metadata=meta)
            await sched.debounce.flush_session(ROOM)
            assert len(contexts) == 1 and len(replies) == 1
            if case in {"expired", "coalesced"}:
                assert not calls and ("再发" if case == "expired" else "只找到1张") in replies[0]
            elif case == "clip":
                assert replies == ["截图是南站"] and len(calls) == 1
                assert calls[0][1]["image_urls"] == [str(current)]
            else:
                assert replies == ["两个地点不一样"] and len(calls) == 2
                assert calls[0][1]["image_urls"] == [str(current)] and "附件是北站" not in calls[0][0]
                assert "票面是南站" in calls[1][0] and "附件是北站" in calls[1][0]
                assert calls[1][1]["local_only"] and "image_urls" not in calls[1][1]
                assert contexts[0].extra["no_learning"] and "附件是北站" not in repr(contexts[0].extra["_rl_rollout"])
        finally:
            await sched.close()
            store.close()
            handle.dispose()

    asyncio.run(run())
