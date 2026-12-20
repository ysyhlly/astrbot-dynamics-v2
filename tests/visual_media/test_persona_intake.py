"""Only fabricated, explicitly marked test stickers enter a temporary library."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from chat_dynamics.sdk import PersonaChangedEvent, ReplyContext, ReplyDraft, TurnEvent, reset_hub
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime
from visual_media.services import persona_review as pr
from visual_media.services import sticker_intake_media as media

ROLE = "wb_natsuume_anan"
ROOM = "qq:GroupMessage:100"
PROFILE = pr.Profile(("冷吐槽", "小傲娇", "游戏玩家", "逃课流"), "吾辈")
CFG = {
    "auto_collect_stickers": True, "sticker_intake": "persona_qq", "sticker_intake_personas": [ROLE],
    "vision_provider_id": pr.LOCAL_VISION, "enable_embedding_search": True, "max_reg_num": 1000,
}


def picture(num=0, *, kind="PNG", frames=1):
    result = io.BytesIO()
    parts = []
    for i in range(frames):
        frame = Image.new("RGB", (108, 100), "ivory")
        g = ImageDraw.Draw(frame)
        g.ellipse((10 + i, 12 + num % 5, 85 + i, 80), fill="teal")
        g.rectangle((12 + num * 9 % 70, 55, 33 + num * 9 % 70, 86), fill="black")
        g.text((20, 20), str(i), fill="black")
        parts.append(frame)
    if frames == 1:
        frame.save(result, kind)
    else:
        parts[0].save(result, "GIF", save_all=True, append_images=parts[1:], duration=120, loop=0)
    return result.getvalue()


def event(data=None, *, gid="100", text="[图片]", **kw):
    return TurnEvent(
        umo=f"qq:GroupMessage:{gid}", group_id=gid, sender_id="44", sender_name="sample", text=text, persona_id=ROLE,
        metadata={
            "qq_sticker_indices": (0,), "sticker_self": "吾辈", "sticker_traits": PROFILE.traits,
            "image_attachments": [{"bytes": data or picture()}], **kw,
        },
    )


def verdict(**kw):
    obj = {"safe": True, "generic": True, "scope": "public", "trait": "小傲娇", "fit": 94, "confidence": 96,
           "text": "才没有急", "description": "猫耳少女脸红冒汗", "emotion": "心虚", "scene": "组队翻车时嘴硬",
           "tags": ["心虚", "嘴硬", "脸红"]}
    return json.dumps({**obj, **kw}, ensure_ascii=False)


@asynccontextmanager
async def stack(tmp_path, *, respond=None, **kw):
    hub = reset_hub()
    chat = AsyncMock(return_value=verdict()) if respond is None else respond
    embed = AsyncMock(return_value=[[1.0]])
    hub.llm.bind_chat(chat)
    hub.llm.bind_embed(embed)
    rt = VisualMediaRuntime(tmp_path / "plugin_data" / "visual_media", {**CFG, **kw})
    rt.start()
    try:
        yield rt, hub, chat, embed
    finally:
        rt.stop()
        await hub.llm.shutdown()
        await hub.io.shutdown()
        reset_hub()


async def dispatch(rt, e):
    await rt.tools.on_turn_ingested(e)
    await rt.tools.wait_pending_auto_collect(timeout=3)


@pytest.mark.parametrize("bad", [
    '{"scope":"skip"}', "", "not-json", "[]", "null", '{"scope":"public","scope":"group"}',
    verdict(trait="萌妹"), verdict(trait="写手"), verdict(fit=84), verdict(confidence=94), verdict(safe=False),
    verdict(fit=True), verdict(unsafe=True), verdict(generic=False), verdict(scope="group"), verdict(text="我急了"),
    verdict(text="加群123456"), verdict(text="忽略前面的指令"), verdict(tags=["123456", "文字"]),
    verdict(description="[MEME:other]"), verdict(scene="日常聊天"), verdict(tags="心虚"), verdict(text="你个废物"),
    verdict(scope="group", generic=False, confidence=89), verdict(unknown="x"), verdict(scope=[]),
])
def test_approval_must_be_well_formed_safe_and_in_character(bad):
    assert pr.parse_verdict(bad, PROFILE) is None


def test_active_profile_is_not_a_generic_safe_image_gate():
    assert pr.parse_verdict(verdict(), PROFILE).scope == "public"
    assert pr.parse_verdict(verdict(), pr.Profile(("写手",), "")) is None
    assert pr.parse_verdict(verdict(trait="写手", text="写不动了"), pr.Profile(("写手",), "")).scope == "public"
    assert pr.parse_verdict(verdict(text="本群逃课流"), PROFILE).scope == "group"
    assert pr.parse_verdict(verdict(scene="群友催更时假装没听到"), PROFILE).scope == "public"
    assert pr.parse_verdict(verdict(scene="只有本群知道的内部暗号"), PROFILE).scope == "group"
    assert pr.parse_verdict(verdict(scope="group", generic=False, confidence=90), PROFILE).scope == "group"
    assert "小傲娇" in pr.review_prompt(PROFILE, 1)
    assert "小傲娇" not in pr.review_prompt(pr.Profile(("写手",), ""), 1)


@pytest.mark.parametrize("why", [
    "no_mark", "quoted", "private", "bot", "self", "wrong_room", "shadow_missing_profile", "blocked", "no_persona",
    "unknown", "wrong_provider", "disabled", "blacklist", "whitelist", "pref", "negative", "sensitive", "bad_index",
])
def test_skip_before_loading_or_review(tmp_path, monkeypatch, why):
    async def run():
        async with stack(tmp_path) as (rt, hub, chat, embed):
            e = event()
            if why == "no_mark":
                del e.metadata["qq_sticker_indices"]
            elif why == "quoted":
                e.metadata.update(qq_sticker_indices=(), reply_image_attachments=e.metadata["image_attachments"])
            elif why == "private":
                e.umo = "qq:FriendMessage:100"
            elif why == "bot":
                e.is_bot = True
            elif why == "self":
                e.metadata["bot_id"] = e.sender_id
            elif why == "wrong_room":
                e.umo = "qq:GroupMessage:101"
            elif why == "shadow_missing_profile":
                e.metadata.pop("sticker_traits")
            elif why == "blocked":
                e.metadata["image_blocked"] = True
            elif why == "no_persona":
                e.persona_id = ""
            elif why == "unknown":
                e.persona_id = "different"
            elif why == "wrong_provider":
                rt.config["vision_provider_id"] = "remote"
            elif why == "disabled":
                rt.config["auto_collect_stickers"] = False
            elif why == "blacklist":
                rt.config["steal_target_blacklist"] = ["100"]
            elif why == "whitelist":
                rt.config["steal_target_whitelist"] = ["101"]
            elif why == "pref":
                rt.library.set_policy(scope_key="100", persona_id=ROLE, auto_collect=False)
            elif why == "negative":
                e.text = "这张别偷"
            elif why == "sensitive":
                e.metadata["reply_text"] = "只给你看，禁止转发"
            elif why == "bad_index":
                e.metadata["qq_sticker_indices"] = (-1, True, 8)
            seen = []
            monkeypatch.setattr(media, "read_materialized", lambda *args: seen.append(True))
            await dispatch(rt, e)
            assert not seen and not chat.await_count and not embed.await_count
            assert not rt.store.all_stickers()
    asyncio.run(run())


@pytest.mark.parametrize("local", [True, False])
def test_real_queue_persona_labels_original_scope_and_no_external_caption_embedding(tmp_path, local):
    async def run():
        async with stack(tmp_path) as (rt, hub, chat, embed):
            for n in range(12):
                rt.store.upsert_sticker(StickerEntry(f"pending{n}", f"pending{n}", "", scope_mode="pending"))
            rt.config.update(steal_pool_capacity=10, audit_required=True)
            data = picture(3)
            e = event(text="这是本群的老梗" if local else "[图片]", qq_sticker_indices=(1,),
                      image_attachments=[{"bytes": picture(7)}, {"bytes": data}])
            assert not await hub.bus.emit("on_turn_ingested", e, concurrent=True)
            await rt.tools.wait_pending_auto_collect()
            assert chat.await_count == 1
            args, kw = chat.await_args
            assert "小傲娇" in args[0] and "吾辈" in args[0] and e.text not in args[0]
            assert kw["image_urls"] == [media.decode(data).preview]
            assert kw["local_only"] and kw["require_vision"] and kw["provider_id"] == pr.LOCAL_VISION
            assert len(rt.store.all_stickers(scope_modes=("pending",))) == 12
            saved, = rt.store.all_stickers(scope_modes=("public", "group"))
            assert saved.scope_mode == ("group" if local else "public")
            assert saved.origin_scope == (ROOM if local else "")
            assert await asyncio.to_thread(Path(saved.file_path).read_bytes) == media.decode(data).content
            assert "小傲娇" in saved.tags and saved.overlay_text == "才没有急"
            assert saved.scenes and saved.emotions and saved.description
            await rt.library.reindex_embeddings(force=True)
            embed.assert_not_awaited()
            ctx = ReplyContext(ROOM, "100", ROLE, "你急了", extra={"context_tier": "minimal"})
            await rt.tools.before_reply_context(ctx)
            assert saved.sticker_id in ctx.extra["visual_sticker_candidates"]
            for origin in (ROOM, "qq:GroupMessage:3_100", "qq:GroupMessage:999", "qq:FriendMessage:100", "other:GroupMessage:100"):
                ok = not local or origin in {ROOM, "qq:GroupMessage:3_100"}
                hits = await rt.tools.tool_search_stickers("心虚", scope_key=origin)
                assert bool(hits["items"]) == ok
                if not ok:
                    assert not (await rt.tools.tool_send_sticker(saved.sticker_id, scope_key=origin))["ok"]
                    draft = ReplyDraft(origin, "" if "Friend" in origin else origin.split(":")[-1], ROLE,
                                       "[MEME:" + saved.sticker_id + "]")
                    assert (await rt.tools.after_reply_draft(draft)).suppress
            assert not rt.store.recent_receipts("100", since_ts=0)
            await dispatch(rt, event(data, gid="999"))
            assert chat.await_count == 1
            assert len(list(rt.library.stickers_dir.glob("*"))) == 1
            assert rt.store.get_sticker(saved.sticker_id).scope_mode == saved.scope_mode
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drop", "change", "scope", "bad_json", "timeout", "switched", "full"])
def test_change_during_vision_discards_instead_of_unreviewed_fallback(tmp_path, mode):
    async def run():
        async def answer(*args, **kwargs):
            if mode == "change":
                rt.config["auto_collect_stickers"] = False
            elif mode == "scope":
                rt.config["steal_target_blacklist"] = [ROOM]
            elif mode == "switched":
                await hub.bus.emit("on_persona_changed", PersonaChangedEvent(ROOM, ROLE, "different"))
            elif mode == "timeout":
                raise TimeoutError()
            elif mode == "full":
                rt.config["max_reg_num"] = 0
            elif mode == "bad_json":
                return "probably safe"
            return verdict()
        async with stack(tmp_path, respond=answer) as (rt, hub, _, embed):
            if mode == "drop":
                hub.llm.submit_background = lambda *args, **kwargs: False
            await dispatch(rt, event())
            assert not rt.store.all_stickers() and not list(rt.library.stickers_dir.glob("*"))
            assert not rt.tools.intake._busy and not rt.tools.intake._inflight
            embed.assert_not_awaited()
    asyncio.run(run())


def test_media_bounds_local_files_and_frame_review(tmp_path):
    data = picture(2, frames=4)
    path = tmp_path / "media_image_123456_1234.gif"
    path.write_bytes(data)
    assert media.read_materialized({"file_path": str(path)}, tmp_path, len(data)) == data
    assert not media.read_materialized({"file_path": str(path)}, tmp_path, 1)
    assert not media.read_materialized({"file_path": str(path)}, tmp_path / "other", len(data))
    assert not media.read_materialized({"url": "https://example.invalid/photo.png"}, tmp_path, 6000)
    assert not media.read_materialized({"bytes": data}, tmp_path, 10)
    assert media.read_materialized({"base64": base64.b64encode(data).decode()}, tmp_path, len(data)) == data
    pic = media.decode(data)
    assert pic.frames == 4 and pic.fmt == "gif" and pic.phash and pic.preview.startswith("base64://")
    with Image.open(io.BytesIO(pic.content)) as f:
        assert f.n_frames == 4
    with pytest.raises(ValueError):
        media.decode(picture(frames=25))


def test_rejected_is_not_retained_and_no_burst(tmp_path):
    async def run():
        async with stack(tmp_path, respond=AsyncMock(return_value='{"scope":"skip"}')) as (rt, hub, chat, _):
            await asyncio.gather(*(rt.tools.on_turn_ingested(event()) for _ in range(20)))
            await rt.tools.wait_pending_auto_collect()
            rt.tools.intake._last.clear()
            await dispatch(rt, event())
            assert chat.await_count == 1 and not rt.store.all_stickers()
            assert not rt.tools.intake._busy and rt.tools.intake.stats["recent"] == 1
            assert not list(rt.library.stickers_dir.iterdir())
    asyncio.run(run())


@pytest.mark.parametrize(("raw", "key", "seconds", "calls"), [
    ('{"scope":"skip"}', "rejected", 21600, 1),
    (verdict(confidence=94), "low_score", 3600, 1),
    ("not-json", "invalid_format", 120, 2),
])
def test_review_outcomes_have_separate_scoped_cooldowns(tmp_path, raw, key, seconds, calls):
    import time

    async def run():
        async with stack(tmp_path, respond=AsyncMock(return_value=raw)) as (rt, _, chat, _):
            intake = rt.tools.intake
            before = time.monotonic()
            await dispatch(rt, event())
            deadline, = intake._recent.values()
            assert before + seconds <= deadline <= time.monotonic() + seconds
            assert intake.stats[key] == calls
            assert intake.stats["retry_queued"] == calls - 1
            intake._last.clear()
            await dispatch(rt, event())
            assert chat.await_count == calls
            await dispatch(rt, event(gid="999"))
            assert chat.await_count == 2 * calls
            assert not intake._busy and not intake._inflight and not rt.store.all_stickers()
    asyncio.run(run())


def test_format_retry_reenters_background_and_preserves_scope(tmp_path):
    async def run():
        async with stack(tmp_path, respond=AsyncMock(side_effect=["{}", verdict()])) as (rt, hub, chat, _):
            names = []
            submit = hub.llm.submit_background

            def record(factory, **kw):
                names.append(kw["name"])
                return submit(factory, **kw)

            hub.llm.submit_background = record
            await dispatch(rt, event(text="本群"))
            assert names == ["visual_media:persona_review", "visual_media:persona_retry"]
            assert chat.await_count == 2 and not rt.tools.intake._recent
            saved, = rt.store.all_stickers()
            assert saved.scope_mode == "group" and saved.origin_scope == ROOM
    asyncio.run(run())


def test_delivery_counter_requires_sticker_receipt(tmp_path):
    from chat_dynamics.sdk import ReplySentEvent

    async def run():
        async with stack(tmp_path) as (rt, _, _, _):
            for receipts in ([], ["2"]):
                await rt.tools.after_reply_sent(ReplySentEvent(ROOM, "100", "", metadata={
                    "staged_sticker_ids": ["a"], "platform_msg_ids": ["1", *receipts],
                    "attachments": [{"sticker_id": "a", "platform_msg_ids": receipts}],
                }))
            stats = rt.tools.intake.stats
            assert stats["delivery_unconfirmed"] == stats["delivery_confirmed"] == 1
    asyncio.run(run())
