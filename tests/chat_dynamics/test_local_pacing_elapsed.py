from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import GroupChatMode
from chat_dynamics.services.delivery_control import _pacing_elapsed
from chat_dynamics.services.local_tasks import GEMMA_MODEL, QWEN
from chat_dynamics.services.pacer import BuiltinPacer


def elapsed(last=100.0, flushed=102.0, private=False, short=False, model=GEMMA_MODEL, pid=QWEN):
    ctx = NS(group_id="demo", extra={"_rl_rollout": {"model_name": model, "provider_id": pid}})
    tr = NS(last_msg_mono=last, flush_mono=flushed)
    return _pacing_elapsed(ctx, tr, 102.5, 103.75, is_private=private, short_close=short)


def test_local_group_pacing():
    assert elapsed() == 3.75
    assert elapsed(last=101.5) == 2.25
    assert elapsed(last=102.0) == 1.75
    assert elapsed(last=1) == 1.75


@pytest.mark.parametrize("changes", [
    dict(last=None), dict(last=float("nan")), dict(last=True), dict(last=0), dict(last=103),
    dict(flushed=104.5), dict(flushed=None), dict(private=True), dict(short=True),
    dict(model="other"), dict(pid="external"),
])
def test_unaffected_paths(changes):
    assert elapsed(**changes) == 1.25


def test_preserve_inter_bubble_rhythm():
    p = BuiltinPacer()
    args = dict(text="第一句已经写好了。\n\n第二句也发出来。", input_text="好了吗", mode=GroupChatMode.CHILL_FADE,
                mpm=1, delay_scale=1, target_length="normal", jitter_seed="demo")
    a = p(**args, elapsed_gen_seconds=1.25)
    b = p(**args, elapsed_gen_seconds=elapsed())
    assert len(a.segments) > 1 and [i.text for i in a.segments] == [i.text for i in b.segments]
    assert b.segments[0].delay_seconds == 0.0 < a.segments[0].delay_seconds
    assert [i.delay_seconds for i in a.segments[1:]] == [i.delay_seconds for i in b.segments[1:]]


def test_scheduler_credits_preparation_only_for_local_group(tmp_path, monkeypatch):
    import asyncio

    from chat_dynamics.models import CoreConfig
    from chat_dynamics.sdk import register_extension, reset_hub
    from chat_dynamics.services import CoreDialogueScheduler, latency_trace
    from chat_dynamics.store import CoreSessionStore

    real_init = latency_trace.init_turn_trace

    def timestamp(*args, **kwargs):
        trace = real_init(*args, **kwargs)
        trace.flush_mono -= 1.5
        trace.last_msg_mono = trace.flush_mono - 2.0
        return trace

    monkeypatch.setattr(latency_trace, "init_turn_trace", timestamp)

    async def run():
        reset_hub()
        store = CoreSessionStore(tmp_path / "paced.db")
        store.init()
        handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
        observed, sent = [], []

        async def generate(ctx, _dec):
            ctx.extra["_rl_rollout"] = {"provider_id": QWEN, "model_name": GEMMA_MODEL if ctx.group_id == "one" else "other"}
            return "明天见。"

        async def send(umo, gid, text, meta):
            sent.append(gid)

        core = CoreDialogueScheduler(
            handle=handle, store=store, config=CoreConfig(enable=True, takeover_all=True),
            reply_generator=generate, segment_sender=send, sleep_fn=lambda _: asyncio.sleep(0),
        )
        original = core._invoke_pacer

        async def capture(**kwargs):
            observed.append(kwargs["elapsed_gen_seconds"])
            return await original(**kwargs)

        monkeypatch.setattr(core, "_invoke_pacer", capture)
        try:
            for gid in ("one", "two"):
                await core.ingest_message(
                    umo="qq:group:" + gid, group_id=gid, user_id="u", sender_name="小雪",
                    text="安安，明天几点到呀？", msg_id="m" + gid, mentioned_users=["bot"], bot_id="bot", immediate=True,
                )
            assert sent == ["one", "two"]
            assert observed[0] >= 3.5 and 0 <= observed[1] < 3.5
        finally:
            await core.close()
            store.close()

    asyncio.run(run())
