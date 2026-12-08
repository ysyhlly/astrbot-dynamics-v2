"""Regression tests for stripping hallucinated media placeholders (e.g. `[图片]`) and DAG image dedup."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from chat_dynamics.models import CoreConfig, DebounceItem, DebounceResult, GroupChatMode
from chat_dynamics.sdk import ReplyDraft, ReplySentEvent, get_hub, register_extension, reset_hub
from chat_dynamics.services import BuiltinPacer, ConversationDAG, CoreDialogueScheduler, StyleShaper
from chat_dynamics.services.console_ops import dispatch_proactive_outreach
from chat_dynamics.services.room_rhythm import plan_batch_turn
from chat_dynamics.services.tuning_sync import resolve_batch_dag_node
from chat_dynamics.store import CoreSessionStore


def test_style_shaper_strips_unquoted_media_placeholders_and_preserves_quotes_and_code() -> None:
    shaper = StyleShaper()
    # Exact live production regressions
    assert shaper.clean_media_placeholders("[图片]\n这堆得像座山，确定不是来砸人的？") == "这堆得像座山，确定不是来砸人的？"
    assert (
        shaper.clean_media_placeholders("[图片]\n确实，对面AMX 32、Strv 105和勒克莱尔这种硬茬子")
        == "确实，对面AMX 32、Strv 105和勒克莱尔这种硬茬子"
    )
    # Standalone / stacked / annotated / fullwidth placeholders become empty
    for bare in (
        "[图片]",
        "[图片]\n[表情包]",
        "[动画表情]",
        "[表情]",
        "[图片: 生气的猫]",
        "[表情包：滑稽]",
        "[image]",
        "[sticker: happy]",
        "[MEME: 未解析标签]",
        "【图片】",
        "【表情包：无语】",
    ):
        assert shaper.clean_media_placeholders(bare) == "", f"expected empty for {bare!r}"

    # Inline leading/trailing/middle cleanup
    assert shaper.clean_media_placeholders("[图片] 别闹") == "别闹"
    assert shaper.clean_media_placeholders("别闹 [图片]") == "别闹"
    assert shaper.clean_media_placeholders("哈哈 [表情包] 笑死") == "哈哈笑死"
    assert shaper.clean_media_placeholders("hello [image] [sticker] world") == "hello world"
    assert shaper.clean_media_placeholders("第一句\n\n[图片]\n\n第二句") == "第一句\n\n第二句"

    # Legitimate quoted references to `[图片]` MUST stay intact
    for quoted in (
        "吾辈这边只看到个“[图片]”，图没加载出来，发了啥？",
        "吾辈这边只看到个「[图片]」，图没加载出来啊，到底发了啥",
        "不过下次不许只发个“[图片]”吊吾辈胃口了啊。",
        '你发的"[图片]"我看不见',
        "你发的『[图片]』我看不到",
    ):
        assert shaper.clean_media_placeholders(quoted) == quoted

    # Non-media brackets and code/URLs stay intact; leading placeholder outside code/URL is stripped
    assert shaper.clean_media_placeholders("[1] 第一点 [doge]") == "[1] 第一点 [doge]"
    assert shaper.clean_media_placeholders("`[图片]` 没加载出来") == "`[图片]` 没加载出来"
    assert (
        shaper.clean_media_placeholders("[图片]\n```python\nmsg = '[图片]'\n```")
        == "```python\nmsg = '[图片]'\n```"
    )

    pacer = BuiltinPacer(base_thinking_delay=0.0, min_typing_delay=0.0)
    plan_url = pacer(text="[图片]\n看这个 https://example.com/a", mode=GroupChatMode.CHILL_FADE)
    assert [s.text for s in plan_url.segments] == ["看这个 https://example.com/a"]
    plan_only = pacer(text="[图片]", mode=GroupChatMode.FAST_BANTER)
    assert plan_only.segments == []


def test_scheduler_sanitizes_literal_image_placeholder_and_suppresses_empty_reply(tmp_path: Path) -> None:
    reset_hub()

    async def run() -> None:
        handle = register_extension("chat_dynamics", "2.0.0", official=True)
        store = CoreSessionStore(tmp_path / "core.db")
        store.init()
        sent: list[tuple[str, str, str, dict[str, Any]]] = []
        sent_events: list[ReplySentEvent] = []
        handle.on("after_reply_sent", lambda ev: sent_events.append(ev))

        replies = iter(
            [
                "[图片]\n这堆得像座山，确定不是来砸人的？",
                "[图片]",
                "[图片]\n[MEME:stk_ok]",
            ]
        )

        async def fake_reply(_ctx, _dec) -> str:
            return next(replies)

        async def fake_send(umo: str, gid: str, text: str, meta: dict[str, Any]) -> None:
            sent.append((umo, gid, text, dict(meta)))

        def fake_meme_middleware(draft: ReplyDraft) -> ReplyDraft:
            if "[MEME:stk_ok]" in draft.text:
                draft.text = draft.text.replace("[MEME:stk_ok]", "").strip()
                draft.attachments.append({"type": "sticker", "sticker_id": "stk_ok", "file_path": "/tmp/a.png"})
            return draft

        ext = register_extension("fake_visual", "1.0.0")
        ext.use("after_reply_draft", fake_meme_middleware, priority=40)

        cfg = CoreConfig(
            enable=True,
            takeover_groups=["g1"],
            presence_knob="lively",
            debounce_seconds=0.02,
            participation_backend="rule",
            routing_backend="rule",
            bot_names=["安安"],
        )
        scheduler = CoreDialogueScheduler(
            handle=handle, config=cfg, store=store, reply_generator=fake_reply, segment_sender=fake_send
        )
        scheduler.pacer.configure(base_thinking_delay=0.0, min_typing_delay=0.0, inter_burst_interval=0.0)

        # 1. Leading `[图片]\n` stripped cleanly before delivery and event recording
        await scheduler.ingest_message(
            umo="qq:group:g1", group_id="g1", user_id="u1", sender_name="Alice",
            text="@bot 看看这个", msg_id="m1", mentioned_users=["bot"], bot_id="bot", immediate=True,
        )
        assert len(sent) == 1
        assert sent[0][2] == "这堆得像座山，确定不是来砸人的？"
        assert "[图片]" not in sent_events[-1].reply_text
        assert "[图片]" not in str(sent_events[-1].metadata.get("draft_text") or "")

        # 2. Standalone `[图片]` with no sticker attachment -> completely suppressed
        await scheduler.ingest_message(
            umo="qq:group:g1", group_id="g1", user_id="u1", sender_name="Alice",
            text="@bot 再发一个", msg_id="m2", mentioned_users=["bot"], bot_id="bot", immediate=True,
        )
        assert len(sent) == 1
        assert len(sent_events) == 1

        # 3. `[图片]\n[MEME:stk_ok]` -> strips `[图片]`, sends ONLY the real sticker bubble
        await scheduler.ingest_message(
            umo="qq:group:g1", group_id="g1", user_id="u1", sender_name="Alice",
            text="@bot 来个表情包", msg_id="m3", mentioned_users=["bot"], bot_id="bot", immediate=True,
        )
        assert len(sent) == 2
        assert sent[1][2] == ""
        assert sent[1][3].get("attachment_only") is True
        assert sent[1][3]["attachments"][0]["sticker_id"] == "stk_ok"

        # 4. Proactive outreach also strips/suppresses bare `[图片]`
        res_empty = await dispatch_proactive_outreach(scheduler, umo="qq:group:g1", text="[图片]", group_id="g1")
        assert res_empty["sent"] is False
        res_ok = await dispatch_proactive_outreach(scheduler, umo="qq:group:g1", text="[图片]\n晚上好呀", group_id="g1")
        assert res_ok["sent"] is True
        assert res_ok["segments"] == ["晚上好呀"]

        await scheduler.close()
        store.close()
        assert get_hub() is not None

    asyncio.run(run())
    reset_hub()


def test_resolve_batch_dag_node_does_not_duplicate_unmerged_image_placeholder() -> None:
    dag = ConversationDAG("qq:g_img")
    dag.add_message(msg_id="m_img", user_id="u1", sender_name="无论云泥", text="[图片]", timestamp=100.0)
    dag.add_message(msg_id="m_txt", user_id="u1", sender_name="无论云泥", text="白蛇大侠来袭", timestamp=102.0)

    turn = DebounceResult(
        umo="qq:g_img",
        user_id="__room__",
        consolidated_text="[图片]\n白蛇大侠来袭",
        items=[
            DebounceItem(
                text="[图片]", event=None, timestamp=100.0, msg_id="m_img",
                user_id="u1", sender_name="无论云泥", image_attachments=[{"url": "https://img.example/1.jpg"}],
            ),
            DebounceItem(
                text="白蛇大侠来袭", event=None, timestamp=102.0, msg_id="m_txt",
                user_id="u1", sender_name="无论云泥",
            ),
        ],
    )
    plan = plan_batch_turn(turn, bot_id="bot", bot_names=("安安",), dag=dag)
    assert plan.primary_item.msg_id == "m_txt"
    assert "m_img" not in plan.merged_msg_ids

    node, _uid, target_text, _meta = resolve_batch_dag_node(dag, plan, turn, bot_id="bot", now=103.0)
    # Current turn still receives combined text for multimodal/decision context
    assert target_text == "[图片]\n白蛇大侠来袭"
    # DAG keeps m_img and m_txt distinct without duplicating `[图片]` onto m_txt
    assert dag.nodes["m_img"].text == "[图片]"
    assert node.msg_id == "m_txt"
    assert node.text == "白蛇大侠来袭"
