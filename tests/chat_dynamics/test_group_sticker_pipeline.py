"""Run group sticker selection through the real scheduler and pacer with no external sends."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.models import RoutingResult
from chat_dynamics.sdk import ReplyContext, reset_hub
from chat_dynamics.services.graph import ConversationDAG
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.prefetch import _prepare_context
from chat_dynamics.services.qq_sticker import is_incoming_sticker
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime


def event_for(*segments):
    return NS(message_obj=NS(raw_message={"message": list(segments)}))


def test_onebot_only_counts_current_sticker():
    sticker = {"type": "image", "data": {"sub_type": "1"}}
    assert is_incoming_sticker(event_for(sticker), [])
    assert is_incoming_sticker(event_for({"type": "image", "data": {"summary": "[动画表情]"}}), [])
    assert is_incoming_sticker(None, [{"type": "sticker"}])
    assert not is_incoming_sticker(event_for({"type": "image", "data": {"sub_type": 0}}), [])
    assert not is_incoming_sticker(event_for({"type": "reply", "data": {"message": [sticker]}}), [])
    assert not is_incoming_sticker(event_for({"type": "text", "data": {"text": "[表情包]"}}), [])
    assert not is_incoming_sticker(None, [{"file_path": "photo.gif"}])


def test_sticker_exchange_uses_only_recent_room_turns():
    dag = ConversationDAG("qq:GroupMessage:123")
    for n, (ts, bot, sticker) in enumerate([
        (1, False, True), (98, False, True), (99, True, True), (100, False, False), (101, False, True),
    ]):
        dag.add_message(msg_id=str(n), user_id=str(n), sender_name="a", text="[图片]",
                        timestamp=ts, is_bot=bot, metadata={"is_sticker": sticker})
    ctx = ReplyContext(dag.umo, "123", "anan", "[图片]")
    _prepare_context(ctx, dag, "4", RoutingResult(), None, {})
    assert ctx.extra["trigger_is_sticker"] and ctx.extra["room_sticker_count"] == 2
    other = ReplyContext("qq:FriendMessage:123", "", "anan", "[图片]", extra={"is_private": True})
    _prepare_context(other, dag, "4", RoutingResult(), None, {})
    assert "room_sticker_count" not in other.extra


@pytest.mark.parametrize("prefetch", [True, False])
@pytest.mark.parametrize("answer,expected", [
    ("我来", ["我来"]),
    ("[MEME:s2]", ["panic"]),
    ("[MEME:panic]", []),
    ("稳的 [MEME:s2] [MEME:s1]", ["稳的", "panic"]),
    ("稳的 [MEME:old]", ["稳的"]),
    ("[MEME:old]", []),
    ("[SKIP]", []),
])
def test_selection_owned_by_reply_model(tmp_path, prefetch, answer, expected):
    async def run():
        observed, sent, drafts = [], [], []

        async def generate(ctx, decision):
            observed.append(ctx)
            return answer

        async def yes(*args):
            return _jev_answers()

        _, sched, store = _make_scheduler(tmp_path, reply_generator=generate, sent_records=sent)
        async def receipt(umo, gid, text, metadata):
            sent.append((umo, gid, text, metadata))
            return {"message_id": f"local-{len(sent)}"}

        sched._segment_sender = receipt
        rt = VisualMediaRuntime(tmp_path / "media", {"auto_collect_stickers": False, "enable_embedding_search": False})
        rt.start()
        sched.decider.bind_jev_evaluator(yes)
        sched.runtime_tuning.update(natural_dialogue_personas=["anan"], speculative_prefetch_enabled=prefetch)
        sched.handle.use("after_reply_draft", lambda draft: drafts.append(draft) or draft, priority=90)
        try:
            for sid, desc in (("confident", "自信得意"), ("panic", "心虚冷汗"), ("old", "烤面包")):
                path = tmp_path / f"{sid}.png"
                path.write_bytes(b"fake")
                rt.store.upsert_sticker(StickerEntry(sid, sid, str(path), description=desc))
            await sched.ingest_message(
                umo="qq:GroupMessage:123", group_id="123", user_id="user", sender_name="甲",
                text="这把你来带我", msg_id="m1", bot_id="bot", mentioned_users=["bot"], persona_id="anan",
                immediate=True,
            )
            assert len(observed) == 1
            ctx = observed[0]
            assert ctx.extra["expression_mode"] in ("brief", "casual", "reaction", "banter")
            assert "_sticker_pool" not in ctx.extra
            assert list(ctx.extra["visual_sticker_candidates"]) == ["confident", "panic"]
            prompt = "\n".join(build_reply_inputs(ctx))
            assert prompt.count("[visual_stickers]") == 1 and "反差" in prompt and "panic" not in prompt and "[MEME:s2]" in prompt
            actual = [text or meta["attachments"][0]["sticker_id"] for _, _, text, meta in sent]
            assert actual == expected
            assert len(rt.store.recent_receipts("123", since_ts=0)) == int("panic" in expected)
            assert all("[MEME:" not in draft.text for draft in drafts)
        finally:
            await sched.close()
            store.close()
            rt.stop()
            reset_hub()
    asyncio.run(run())


@pytest.mark.parametrize("failure", [False, True])
def test_late_suppression_or_failed_hook_never_attaches(tmp_path, failure):
    async def run():
        seen, sent = [], []

        async def generate(ctx, decision):
            seen.append(ctx)
            return "好 [MEME:smile]"

        async def yes(*args):
            return _jev_answers()

        async def veto(ctx):
            if failure:
                raise RuntimeError("local picker unavailable")
            ctx.extra["suppress_optional_media"] = True
            return ctx

        _, sched, store = _make_scheduler(tmp_path, reply_generator=generate, sent_records=sent)
        rt = VisualMediaRuntime(tmp_path / "vis", {"enable_embedding_search": False})
        if failure:
            with patch("visual_media.services.llm_tools.VisualToolSuite.finalize_reply_context", new=lambda self, ctx: veto(ctx)):
                rt.start()
        else:
            rt.start()
            sched.handle.use("finalize_reply_context", veto, priority=10)
        sched.decider.bind_jev_evaluator(yes)
        try:
            path = tmp_path / "smile.png"
            path.write_bytes(b"fake")
            rt.store.upsert_sticker(StickerEntry("smile", "smile", str(path), description="开心"))
            await sched.ingest_message(
                umo="qq:GroupMessage:123", group_id="123", user_id="user", sender_name="甲", text="好耶",
                msg_id="m1", bot_id="bot", mentioned_users=["bot"], persona_id="anan", immediate=True,
            )
            assert seen and "visual_sticker_candidates" not in seen[0].extra
            assert sent and sent[0][2] == "好"
            assert not any(meta["attachments"] for _, _, _, meta in sent)
            assert not rt.store.recent_receipts("123", since_ts=0)
        finally:
            await sched.close()
            store.close()
            rt.stop()
            reset_hub()
    asyncio.run(run())
