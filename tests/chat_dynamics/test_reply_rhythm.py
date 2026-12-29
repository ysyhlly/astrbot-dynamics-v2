"""Per-reply timing, including the real delivery, settings and replay paths."""

import asyncio

import pytest
from test_rhythm_pacing_and_batch import _make_scheduler

from chat_dynamics.models import DecisionInput, GroupChatMode, ParticipationDecision, RoomTelemetrics, RoutingResult
from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
from chat_dynamics.services.decision_replay import run_turn_replay
from chat_dynamics.services.pacer import BuiltinPacer, ReplyRhythm, reply_rhythm

ROOM = "qq:GroupMessage:42"
TEXT = "我今天去看海了。\n\n浪花都拍到鞋上了。"


def rhythm(*, direct=False, ongoing=False, familiar=False, busy=False, fast=False, multi=False,
           state="casual", action="reply", text="后来呢", private=False):
    inp = DecisionInput(
        umo=ROOM, group_id="42", user_id="u", sender_name="小杨", text=text, msg_id="1", persona_id="p",
        vibe_mode=GroupChatMode.FAST_BANTER if fast else GroupChatMode.CHILL_FADE,
        telemetrics=RoomTelemetrics(), routing=RoutingResult(), explicit_mention=direct,
        ongoing_bot_thread=ongoing, is_private=private,
        context_blocks={"world_state": {"state": "busy"}} if busy else {},
        extra={"familiarity": {"level": "high"}} if familiar else {},
    )
    return reply_rhythm(inp, ParticipationDecision(True, action, state), multi=multi)


def test_pace_is_scoped_to_recipient_and_preserves_the_reading_pause():
    assert rhythm(familiar=True) == rhythm(ongoing=True) == ReplyRhythm()
    assert rhythm(familiar=True, ongoing=True, multi=True) == ReplyRhythm()
    assert rhythm(familiar=True, ongoing=True, busy=True) == ReplyRhythm()
    familiar = rhythm(familiar=True, ongoing=True)
    direct = rhythm(direct=True)
    help_request = rhythm(direct=True, busy=True, text="帮我找回存档")
    assert help_request.opening < familiar.opening < direct.opening < 1
    assert rhythm(direct=True, state="supportive").followup == 1
    assert rhythm(direct=True, fast=True, state="playful").followup < direct.followup
    assert rhythm(direct=True, private=True) == rhythm(direct=True, action="close") == ReplyRhythm()


@pytest.mark.parametrize("mode", list(GroupChatMode))
@pytest.mark.parametrize("scale", [0.0, 0.5, 1.0, 2.5])
def test_alignment_never_adds_bubbles_or_waits(mode, scale):
    pacer = BuiltinPacer()
    kwargs = dict(text=TEXT, mode=mode, input_text="帮我看看", jitter_seed="fixed", delay_scale=scale)
    pace = rhythm(direct=True, text="帮我看看")
    regular = pacer(**kwargs)
    quick = pacer(**kwargs, rhythm=pace)
    assert [s.text for s in quick.segments] == [s.text for s in regular.segments] == TEXT.split("\n\n")
    assert all(0 <= a.delay_seconds <= b.delay_seconds for a, b in zip(quick.segments, regular.segments, strict=True))
    assert quick.total_delay_seconds == round(sum(s.delay_seconds for s in quick.segments), 3)
    assert pacer(**kwargs, rhythm=pace, elapsed_gen_seconds=60).segments[0].delay_seconds == 0
    assert pacer(**kwargs, rhythm=pace, is_private=True) == pacer(**kwargs, is_private=True)
    assert BuiltinPacer(inter_burst_interval=0)(**kwargs, rhythm=pace).segments[1].delay_seconds == 0
    assert len(BuiltinPacer(max_fragments=1)(**kwargs, rhythm=pace).segments) == 1


def test_real_delivery_respects_switch_and_hides_context_from_third_party_pacer(tmp_path):
    async def run():
        sent, observed = [], []

        async def generate(ctx, decision):
            return TEXT

        hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=generate, sent_records=sent)
        original = scheduler._invoke_pacer

        async def capture(**kwargs):
            plan = await original(**kwargs)
            observed.append((kwargs, plan))
            return plan

        scheduler._invoke_pacer = capture

        async def ask(gid):
            await scheduler.ingest_message(umo=f"qq:GroupMessage:{gid}", group_id=gid, user_id="u", sender_name="小杨",
                                           text="帮我看看这个？", msg_id="msg" + gid, mentioned_users=["bot"],
                                           bot_id="bot", immediate=True)

        try:
            await ask("42")
            args, actual = observed[0]
            base = scheduler.pacer(**{k: v for k, v in args.items() if k != "rhythm"})
            assert actual.total_delay_seconds < base.total_delay_seconds
            assert [row[2] for row in sent] == TEXT.split("\n\n")
            comparison = await run_turn_replay(scheduler, {
                "umo": ROOM, "text": "帮我看看这个？", "explicit_mention": True, "sample_reply": TEXT,
                "draft_config": {"pace_align_enabled": False},
            })
            assert comparison["current"]["total_ms"] < comparison["draft"]["total_ms"]
            assert comparison["current"]["debounce_ms"] == comparison["draft"]["debounce_ms"]
            save_full_core_config(scheduler, {"pace_align_enabled": False})
            assert not load_full_core_config(scheduler)["pace_align_enabled"]
            await ask("43")
            assert observed[-1][0]["rhythm"] is None

            save_full_core_config(scheduler, {"pace_align_enabled": True})
            extension = hub.register_extension("third_party_pacer", "1")
            seen = []

            def custom(**kwargs):
                seen.append(kwargs)
                return ["自定义回复"]

            extension.register_slot("chat.pacer", "third", custom)
            hub.slots.set_active("chat.pacer", "third")
            await ask("44")
            assert len(seen) == 1 and "rhythm" not in seen[0]
            assert sent[-1][2] == "自定义回复"
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())
