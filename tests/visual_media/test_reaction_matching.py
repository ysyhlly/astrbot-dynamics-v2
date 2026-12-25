"""Use gesture cues, not unrelated text just because it contains a common laugh."""

import asyncio

import pytest

from chat_dynamics.sdk import ReplyContext, ReplyDraft, reset_hub
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime


@pytest.fixture
def selection(tmp_path):
    reset_hub()
    rt = VisualMediaRuntime(tmp_path, {"enable_embedding_search": False, "auto_collect_stickers": False})
    rt.start()
    labels = (
        ("sharp", "表情呆滞无语", "一条蛆哈哈", ["冷吐槽"]),
        ("swear", "瞪大眼睛震惊", "笨蛋哈哈", ["互损"]),
        ("laugh", "捂嘴轻笑", "", ["捂嘴", "轻笑"]),
        ("shy", "捂脸脸红", "", ["害羞", "脸红"]),
        ("dance", "跳舞搞怪", "", ["搞怪", "发癫"]),
        ("hug", "两个小人贴脸拥抱", "", ["拥抱", "贴贴"]),
        ("head", "被摸头脸红", "", ["摸头", "脸红"]),
        ("sleep", "钻进被窝道晚安", "", ["被窝", "睡觉", "晚安"]),
        ("hide", "躲起来探头冒汗", "", ["心虚", "探头"]),
        ("pending", "张嘴大笑", "", ["大笑", "捂嘴", "憋笑", "轻笑"]),
    )
    for sid, desc, overlay, tags in labels:
        path = tmp_path / (sid + ".png")
        path.write_bytes(b"fake")
        item = StickerEntry(
            sid,
            sid,
            str(path),
            description=desc,
            overlay_text=overlay,
            tags=tags,
            scope_mode="pending" if sid == "pending" else "public",
        )
        rt.store.upsert_sticker(item)
    try:
        yield rt
    finally:
        rt.stop()
        reset_hub()


@pytest.mark.parametrize(
    "words,expected",
    [
        ("什么鬼哈哈哈", "laugh"),
        ("哈哈哈哈笑死", "laugh"),
        ("安安你脸红了吧", "shy"),
        ("哈哈哈你怎么又在摸鱼", "hide"),
        ("抱抱安安", "hug"),
        ("贴贴", "hug"),
        ("摸摸头", "head"),
        ("好困先睡了", "sleep"),
        ("安安晚安", "sleep"),
    ],
)
def test_best_gesture(selection, words, expected):
    ctx = ReplyContext(
        "qq:GroupMessage:123",
        "123",
        "anan",
        words,
        sender_id="u",
        extra={"expression_mode": "banter", "context_tier": "minimal"},
    )
    asyncio.run(selection.tools.before_reply_context(ctx))
    items = list(ctx.extra.get("visual_sticker_candidates", {}))
    assert items and items[0] == expected, items
    assert not {"sharp", "swear", "pending"}.intersection(items)


def test_no_change_to_manual_lookup(selection):
    results = asyncio.run(selection.tools.tool_search_stickers("一条蛆哈哈", scope_key="123"))
    assert "sharp" in {r["sticker_id"] for r in results["items"]}


@pytest.mark.parametrize(
    "control,should_attach",
    [("[MЕME:s2]", True), ("[МЕМЕ:s2]", True), ("［ＭＥＭＥ：s2］", True), ("[MЕME:s9]", False)],
)
def test_control_letters_only(selection, control, should_attach):
    draft = ReplyDraft(
        "qq:GroupMessage:123",
        "123",
        "anan",
        "Е" + control,
        metadata={"visual_sticker_ids": ("laugh", "shy"), "visual_sticker_aliases": {"s1": "laugh", "s2": "shy"}},
    )
    out = asyncio.run(selection.tools.after_reply_draft(draft))
    assert out.text == "Е" and bool(out.attachments) == should_attach
    if should_attach:
        assert out.attachments[0]["sticker_id"] == "shy"


def test_less_keeps_low_pressure(selection):
    selection.library.set_policy(scope_key="123", persona_id="anan", frequency="less")
    ctx = ReplyContext("qq:GroupMessage:123", "123", "anan", "哈哈哈哈", extra={"context_tier": "minimal"})
    asyncio.run(selection.tools.before_reply_context(ctx))
    assert ctx.extra["visual_sticker_aliases"] and "优先单发" not in "".join(ctx.system_blocks)
