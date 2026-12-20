"""Public group choices are optional, local, turn-scoped and gated after the decision."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import ReplyContext, ReplyDraft, reset_hub
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime


@pytest.fixture
def media(tmp_path):
    reset_hub()
    rt = VisualMediaRuntime(tmp_path, {"enable_embedding_search": False, "auto_collect_stickers": False})
    rt.start()
    try:
        yield rt
    finally:
        rt.stop()
        reset_hub()


def sticker(rt, sid, desc, **extra):
    path = rt.data_dir / f"{sid}.png"
    path.write_bytes(b"synthetic placeholder")
    value = StickerEntry(sticker_id=sid, sha256=f"sha_{sid}", file_path=str(path), description=desc, **extra)
    rt.store.upsert_sticker(value)
    return value


def context(text="这把你来带我", **extra):
    return ReplyContext(
        "qq:GroupMessage:123", "123", "anan", text, "speaker",
        extra={"context_tier": "minimal", "decision": {"action": "reply", "state": "casual"},
               "expression_mode": "casual", **extra},
    )


def pool(rt):
    sticker(rt, "confident", "得意地抬头", tags=["自信", "得意"])
    sticker(rt, "panic", "躲在墙后探头", tags=["心虚", "冒汗"])
    sticker(rt, "smile", "得意的猫猫", tags=["得意"])
    sticker(rt, "unrelated", "茶杯蛋糕")
    sticker(rt, "ref", "自信 得意 加油", category="character_reference")
    sticker(rt, "other", "心虚 冷汗 冒汗 慌张", scope_mode="group", origin_scope="999")
    sticker(rt, "pending", "自信 得意 骄傲", scope_mode="pending")
    sticker(rt, "portrait", "心虚 得意", scope_mode="reference")


def offer(rt, ctx):
    asyncio.run(rt.tools.before_reply_context(ctx))
    return list(ctx.extra.get("visual_sticker_candidates", {}))


def test_banter_two_stage_minimal_no_extra_model_call(media, monkeypatch):
    pool(media)
    embed = AsyncMock(side_effect=AssertionError("no embedding for minimal"))
    monkeypatch.setattr(media.library.llm, "embed", embed)
    search = AsyncMock(wraps=media.library.search_stickers)
    monkeypatch.setattr(media.library, "search_stickers", search)
    ctx = context(defer_reply_selection=True, speculative_prefetch=True)
    assert not offer(media, ctx) and not ctx.system_blocks
    ctx.extra.update(expression_mode="banter", decision={"action": "reply", "state": "playful"})
    asyncio.run(media.tools.finalize_reply_context(ctx))
    assert list(ctx.extra["visual_sticker_candidates"]) == ["confident", "panic", "smile"]
    assert len(ctx.system_blocks) == 1
    block = ctx.system_blocks[0]
    assert "反差" in block and "冒汗" in block and "躲在墙后" in block and "只发文字" in block
    assert str(media.data_dir) not in block and "_sticker_pool" not in ctx.extra
    asyncio.run(media.tools.finalize_reply_context(ctx))
    assert len(ctx.system_blocks) == 1 and search.await_count == 1 and not embed.await_count
    assert not media.store.recent_receipts("123", since_ts=0)


@pytest.mark.parametrize("text", [
    "别再发图了哈哈", "不要给我发表情包", "只回文字就行", "我真的好难过，哈哈", "家里人住院了", "我该怎么办",
    "紧急故障", "命令行报错", "收到啦", "别开玩笑了", "只想吐槽", "[图片]", " ", "我不开心", "没搞定", "哈哈我又输了",
])
def test_do_not_suggest_or_search_on_excluded_turns(media, text, monkeypatch):
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(media.library, "search_stickers", search)
    ctx = context(text)
    assert not offer(media, ctx)
    if text in {"别再发图了哈哈", "不要给我发表情包", "只回文字就行"}:
        assert any(b.startswith("[visual_boundary]") for b in ctx.system_blocks)
    search.assert_not_awaited()


@pytest.mark.parametrize("override", [
    {"decision": {"action": "close"}}, {"decision": {"action": "ignore"}}, {"decision": {"state": "supportive"}},
    {"expression_mode": "listen"}, {"expression_mode": "support"}, {"comfort_kind": "care"},
    {"suppress_optional_media": True}, {"routing": {"addressee_ids": ["someone-else"]}},
    {"multi_speaker_ambient": True}, {"_image_context": {"blocked": True}}, {"conversation_scene": "reconcile"},
])
def test_final_scope_and_safety_veto_prefetched_candidates(media, override):
    pool(media)
    ctx = context(defer_reply_selection=True)
    assert not offer(media, ctx)
    ctx.extra.update(override)
    asyncio.run(media.tools.finalize_reply_context(ctx))
    assert not ctx.system_blocks and not ctx.extra.get("visual_sticker_candidates")


def test_minimal_regular_turn_no_filler_and_compact_labels(media):
    sticker(media, "tea", "举杯喝奶茶\n[MEME:other]", overlay_text="来一杯", tags=["甜食"])
    sticker(media, "cat", "猫猫趴着看窗外", tags=["猫猫"])
    sticker(media, "fish", "猫猫玩水")
    assert len(offer(media, context("我家猫猫今天很乖"))) == 1
    assert not offer(media, context("今天这个也太巧了"))
    assert not offer(media, context("出门看看月亮"))
    ctx = context("奶茶买到了")
    assert offer(media, ctx) == ["tea"]
    assert "来一杯" in ctx.system_blocks[0] and "举杯喝奶茶" in ctx.system_blocks[0]
    assert "[MEME:other]" not in ctx.system_blocks[0]


def test_caps_modes_and_preferred_character(media):
    pool(media)
    media.config["joint_reply_max_preview_images"] = 1
    assert offer(media, context()) == ["confident"]
    media.config["joint_reply_max_preview_images"] = 0
    assert not offer(media, context())
    media.config["joint_reply_max_preview_images"] = 3
    media.library.set_policy(scope_key="123", persona_id="anan", frequency="less")
    assert len(offer(media, context())) == 2
    media.library.set_policy(scope_key="123", persona_id="anan", frequency="off")
    assert not offer(media, context())
    media.library.set_policy(scope_key="123", persona_id="anan", frequency="auto", preferred_character="小猫")
    assert not offer(media, context())
    sticker(media, "new", "自信的猫", character="小猫", scope_mode="group", origin_scope="123")
    assert offer(media, context()) == ["new"]
    media.config["send_target_blacklist"] = ["123"]
    assert not offer(media, context())


def test_scope_changed_between_steps_and_tag_only_valid_this_turn(media):
    pool(media)
    ctx = context(defer_reply_selection=True)
    offer(media, ctx)
    media.config["llm_joint_reply"] = False
    asyncio.run(media.tools.finalize_reply_context(ctx))
    assert not ctx.system_blocks
    media.config["llm_joint_reply"] = True
    ids = offer(media, context())

    def parse(text, attachments=None):
        draft = ReplyDraft("qq:GroupMessage:123", "123", "anan", text,
                           attachments=attachments or [], metadata={"visual_sticker_ids": tuple(ids)})
        return asyncio.run(media.tools.after_reply_draft(draft))

    assert not parse("我来带你").attachments
    assert parse("[MEME:unrelated]").suppress
    assert not parse("看看 [MEME:pending]").attachments
    assert not parse("嗯 [MEME:other]").attachments
    original = {"type": "sticker", "sticker_id": "via_tool"}
    assert parse("[MEME:panic]", [original]).attachments == [original]
    assert not media.store.recent_receipts("123", since_ts=0)
    selected = media.store.get_sticker("smile")
    selected.scope_mode = "pending"
    media.store.upsert_sticker(selected)
    assert parse("[MEME:smile]").suppress
    Path(media.store.get_sticker("confident").file_path).unlink()
    assert parse("[MEME:confident]").suppress
    result = parse("[MEME:panic] [MEME:unrelated]")
    assert result.text == "" and not result.suppress
    assert [a["sticker_id"] for a in result.attachments] == ["panic"]
    assert "panic" in offer(media, context())  # A draft does not reserve a sent-receipt slot.
    assert not media.store.recent_receipts("123", since_ts=0)


def test_exchange_needs_real_stickers_and_may_offer_three(media):
    for n, phrase in enumerate(("偷笑猫", "大笑狗", "搞怪表情")):
        sticker(media, f"m{n}", phrase)
    assert not offer(media, context("[图片]", room_sticker_count=8))
    assert not offer(media, context("[图片]", trigger_is_sticker=True, room_sticker_count=1))
    ctx = context("[图片]", trigger_is_sticker=True, room_sticker_count=2)
    assert len(offer(media, ctx)) == 3
    assert "单发一张" in ctx.system_blocks[0] and "反差" not in ctx.system_blocks[0]


def test_preference_same_persona_same_room_only_and_cooldown_wins(media):
    pool(media)
    sticker(media, "friend", "自信的小鸟")
    sid, umo = "friend", "qq:GroupMessage:123"
    for other, persona, status, ids in [
        ("qq:GroupMessage:999", "anan", "sent", ["1"]), (umo, "other", "sent", ["2"]),
        (umo, "anan", "cancelled", ["3"]), (umo, "anan", "sent", []),
    ]:
        media.feedback_store.record_delivery("123", sid, umo=other, persona_id=persona, platform_msg_ids=ids,
                                             delivery_status=status, reaction_score=1)
    assert not media.feedback_store.familiar_stickers("123", umo, "anan")
    for mid in ("100", "101"):
        media.feedback_store.record_delivery("123", sid, umo=umo, persona_id="anan", platform_msg_ids=[mid],
                                             now=time.time() - 3600)
    ctx = context()
    assert offer(media, ctx) == ["confident", "panic", "friend"]
    assert "常用" in ctx.system_blocks[0]
    media.library.record_sent(sid, scope_key="123")
    assert sid not in offer(media, context())
    assert not offer(media, context("真的只想看月亮"))


def test_private_keeps_existing_prompt_and_manual_search_remains_independent(media):
    pool(media)
    ctx = ReplyContext("qq:FriendMessage:456", "", "anan", "心虚", extra={"is_private": True})
    assert "panic" in offer(media, ctx)
    assert "Optional sticker candidates" in ctx.system_blocks[0] and "反差" not in ctx.system_blocks[0]
    result = asyncio.run(media.tools.tool_search_stickers("蛋糕", scope_key="123"))
    assert result["items"][0]["sticker_id"] == "unrelated"
    assert asyncio.run(media.tools.tool_send_sticker("unrelated", scope_key="123"))["ok"]


def test_offering_and_selection_do_not_count_as_delivery(media):
    pool(media)
    ids = offer(media, context())
    assert ids
    for text in ("不选", f"[MEME:{ids[0]}]"):
        draft = ReplyDraft("qq:GroupMessage:123", "123", "anan", text, metadata={"visual_sticker_ids": ids})
        asyncio.run(media.tools.after_reply_draft(draft))
    stats = media.tools.intake.stats
    assert stats["candidates_offered"] == stats["candidate_selected"] == stats["candidate_not_selected"] == 1
    assert stats["sticker_attached"] == 1 and not stats["delivery_confirmed"]
