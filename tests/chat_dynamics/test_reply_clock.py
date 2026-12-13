"""Regression coverage for the live wake-up and current-time replies."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub
from chat_dynamics.services.host_adapter import build_reply_inputs, generate_host_reply
from chat_dynamics.services.reply_clock import direct_clock_reply, ground_clock_claim
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore


def context(text: str, *, history: list[dict[str, Any]] | None = None, when: str = "2026-12-12T02:48:29+08:00") -> ReplyContext:
    return ReplyContext(
        umo="qq:GroupMessage:g1", group_id="g1", persona_id="anan", sender_id="u1", trigger_text=text,
        history=history or [], extra={"_reply_clock_ts": datetime.fromisoformat(when).timestamp()},
    )


def test_clock_replies_are_computed_from_one_instant() -> None:
    assert direct_clock_reply(context("深圳现在几点了？")) == "北京时间 02:48。"
    assert direct_clock_reply(context("东京现在几点了？")) == "北京时间 02:48，日本时间 03:48。"
    when = "2026-12-12T23:50:59+08:00"
    assert direct_clock_reply(context("日本现在几点", when=when)) == "北京时间 23:50，日本时间 次日 00:50。"
    assert direct_clock_reply(context("明早几点起床？")) is None
    assert direct_clock_reply(context("六点半叫我起床")) is None


def test_clock_corrections_keep_speaker_and_answer_context() -> None:
    history = [
        {"user_id": "u1", "text": "起床起床"},
        {"is_bot": True, "text": "六点半才起，你这算清晨早起还是纯属赖床"},
    ]
    correction = context("哪来的六点半", history=history)
    assert direct_clock_reply(correction).startswith("刚才的时间说错了。现在是 ")
    correction.sender_id = "different-sender"
    assert direct_clock_reply(correction) is None

    history += [
        {"user_id": "u1", "text": "哪来的六点半"},
        {"is_bot": True, "text": "现在深圳才五点半，你这倒算光天化日"},
    ]
    japan = context("还有日本时间,不过也不对啊", history=history)
    assert direct_clock_reply(japan) == "北京时间 02:48，日本时间 03:48。"
    _, prompt = build_reply_inputs(japan)
    assert "北京时间 02:48，日本时间 03:48" in prompt
    assert ground_clock_claim(japan, "日本现在六点半，你这算是在日落前起夜") == "北京时间 02:48，日本时间 03:48。"
    assert ground_clock_claim(japan, "明天早上六点半出发") == "明天早上六点半出发"


def test_chat_pipeline_keeps_wake_banter_and_bypasses_model_for_current_time(tmp_path: Path) -> None:
    async def run() -> None:
        sent: list[str] = []
        model_calls = 0
        reset_hub()
        store = CoreSessionStore(tmp_path / "core.db")
        store.init()
        handle = register_extension("chat_dynamics", "2.0.0", title="Core")

        async def model_chat(prompt: str, **_kwargs: Any) -> str:
            nonlocal model_calls
            model_calls += 1
            assert "[Real Clock]" in prompt
            return "六点半才起，你这算清晨早起还是纯属赖床"

        async def reply(ctx: ReplyContext, _decision: Any) -> str:
            ctx.extra["_reply_clock_ts"] = datetime.fromisoformat("2026-12-12T02:48:29+08:00").timestamp()
            return await generate_host_reply(SimpleNamespace(), SimpleNamespace(chat=model_chat), ctx)

        async def send(_umo: str, _group_id: str, text: str, _meta: dict[str, Any]) -> None:
            sent.append(text)

        async def no_wait(_seconds: float) -> None:
            pass

        scheduler = CoreDialogueScheduler(
            handle=handle, config=CoreConfig(enable=True, takeover_all=True),
            store=store, reply_generator=reply, segment_sender=send, sleep_fn=no_wait,
        )
        try:
            for i, text in enumerate(("起床起床", "日本现在几点？")):
                await scheduler.ingest_message(
                    umo="qq:GroupMessage:g1", group_id="g1", user_id="u1", sender_name="Alice",
                    text=text, msg_id=f"m{i}", mentioned_users=["bot"], immediate=True,
                )
            assert sent == ["唔……听见啦。", "北京时间 02:48，日本时间 03:48。"]
            assert model_calls == 1
        finally:
            await scheduler.close()
            handle.dispose()
            store.close()

    asyncio.run(run())
