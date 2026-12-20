"""Ingress tests with fake OneBot events. Never connect a platform or a model."""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image as PILImage
from test_rhythm_pacing_and_batch import _make_scheduler

from chat_dynamics.sdk import reset_hub
from chat_dynamics.services.host_adapter import extract_event_fields
from chat_dynamics.services.qq_sticker import collection_metadata
from visual_media.runtime import VisualMediaRuntime
from visual_media.services.persona_review import LOCAL_VISION

CARD = "你是熟人群友，自称「吾辈」，小傲娇，冷吐槽。\n高兴趣区：写手、逃课流。\n【群聊语感示范】\n禁止泄露的测试示例：推理悬疑。"


def raw_message(*segments, **override):
    raw = dict(post_type="message", message_type="group", user_id=22, self_id=33, group_id=100,
               message=list(segments), message_id=55)
    raw.update(override)
    return NS(message_obj=NS(raw_message=raw))


def image(**kw):
    return {"type": "image", "data": kw}


@pytest.mark.parametrize("tag", [{"sub_type": "1"}, {"subType": 1}, {"summary": "[动画表情]"}, {"summary": "[表情包]"}])
def test_top_level_index_and_active_role_projection(tag):
    event = raw_message(image(sub_type=0), {"type": "reply", "data": {"message": [image(sub_type=1)]}},
                        image(**tag), image(summary="[图片]"))
    output = collection_metadata(event, [{}, {}, {}], "100", "22", CARD)
    assert output["qq_sticker_indices"] == (1,)
    assert set(output["sticker_traits"]) == {"小傲娇", "冷吐槽", "写手", "逃课流"}
    assert output["sticker_self"] == "吾辈"
    assert "示例" not in str(output)
    assert not collection_metadata(event, [{}], "100", "22", CARD)
    assert not collection_metadata(event, [{}, {}, {}], "999", "22", CARD)
    assert not collection_metadata(event, [{}, {}, {}], "100", "66", CARD)
    assert not collection_metadata(event, [{}, {}, {}], "100", "22", "没有匹配的角色")
    assert not collection_metadata(event, [{}, {}, {}], "100", "22", "你是安安，不喜欢冷吐槽")


@pytest.mark.parametrize("ev", [
    raw_message(image(sub_type=0, summary="[动画表情]")),
    raw_message(image(sub_type=1, subType=0)),
    raw_message(image(file="funny.gif")),
    raw_message(image(sub_type=1), message_type="private"),
    raw_message(image(sub_type=1), post_type="message_sent"),
    raw_message(image(sub_type=1), self_id=22),
    raw_message({"type": "text", "data": {"text": "[动画表情]"}}),
    raw_message({"type": "face", "data": {"id": 1}}),
])
def test_never_take_other_image_types(ev):
    assert not collection_metadata(ev, [{}], "100", "22", CARD)


@pytest.mark.parametrize("reject", ["", "decline", "other", "shadow", "private", "only_photo", "privacy"])
def test_preprocessed_qq_chain_to_nonblocking_background_intake(tmp_path, reject):
    async def run():
        _, scheduler, store = _make_scheduler(tmp_path)
        hub = scheduler.hub
        rt = VisualMediaRuntime(tmp_path / "plugin_data/visual_media", {
            "auto_collect_stickers": True, "sticker_intake": "persona_qq", "sticker_intake_personas": ["anan"],
            "vision_provider_id": LOCAL_VISION,
        })
        rt.start()
        try:
            temp = tmp_path / "temp"
            temp.mkdir()
            # Simulate AstrBot's normalization. Only the second attachment is a QQ sticker.
            class Image:
                def __init__(self, name):
                    self.file = self.url = str(temp / name)

            files = [Image("media_image_12345678901234567_0010.jpg"), Image("media_image_12345678901234567_0020.png")]
            b = io.BytesIO()
            PILImage.new("RGB", (150, 91), "pink").save(b, "PNG")
            await asyncio.to_thread((temp / "media_image_12345678901234567_0020.png").write_bytes, b.getvalue())
            event = raw_message(image(sub_type=0), image(sub_type=0 if reject == "only_photo" else 1))
            event.get_messages = lambda: files
            fields = extract_event_fields(event, bot_id="33")
            seen = []
            scheduler.handle.on("on_turn_ingested", lambda ev: seen.append(ev))
            scheduler.debounce.ingest = AsyncMock()
            scheduler.runtime_tuning.update(vision_provider=LOCAL_VISION, media_understand_reply_enabled=True,
                                            media_privacy_strict=reject == "privacy")
            scheduler.config.shadow_mode = reject == "shadow"
            opened, release = asyncio.Event(), asyncio.Event()

            async def fake_model(prompt, **kw):
                assert "小傲娇" in prompt and "写手" in prompt and "示例" not in prompt and "推理悬疑" not in prompt
                assert kw["local_only"] and kw["require_vision"] and kw["vision_task"] == "sticker_review"
                opened.set()
                await release.wait()
                return json.dumps(dict(scope="public", generic=True, safe=True, confidence=98, fit=95,
                                       trait="小傲娇", description="冒汗摇头的猫", text="才没急", scene="被调侃时嘴硬",
                                       emotion="嘴硬", tags=["嘴硬", "心虚"]), ensure_ascii=False)

            hub.llm.bind_chat(fake_model)
            private = reject == "private"
            await scheduler.ingest_message(
                umo="qq:FriendMessage:22" if private else "qq:GroupMessage:100",
                group_id="" if private else "100", is_private=private, user_id="22", bot_id="33", sender_name="synthetic",
                text="别偷这张图" if reject == "decline" else "[图片]", msg_id="55", event=event, immediate=True,
                metadata={"image_attachments": fields["image_attachments"]}, persona_id="other" if reject == "other" else "anan",
                persona_prompt=CARD,
            )
            assert seen and not rt.store.all_stickers()
            if not reject:
                assert seen[0].metadata["qq_sticker_indices"] == (1,)
                await asyncio.wait_for(opened.wait(), 3)
                release.set()
            await rt.tools.wait_pending_auto_collect(4)
            assert len(rt.store.all_stickers()) == int(not reject)
            assert opened.is_set() == (not reject)
        finally:
            rt.stop()
            await scheduler.close()
            store.close()
            reset_hub()
    asyncio.run(run())
