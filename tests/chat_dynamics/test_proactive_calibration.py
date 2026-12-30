"""Tests for proactive/ambient reply calibration, state key ordering, and homeostatic anti-deadlock."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from chat_dynamics.defaults import (
    DEFAULT_AMBIENT_COOLDOWN_SECONDS,
    DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR,
    DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY,
    DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR,
)
from chat_dynamics.models import (
    CoreConfig,
    DecisionInput,
    GroupChatMode,
    ParticipationDecision,
    RoomTelemetrics,
    RoutingResult,
)
from chat_dynamics.sdk import LLMGateway, ReplyContext, register_extension, reset_hub
from chat_dynamics.services import BuiltinParticipationDecider, CoreDialogueScheduler
from chat_dynamics.services.decision_codec import build_decision_state, map_answers_to_decision
from chat_dynamics.services.room_rhythm import RoomBudgetTracker
from chat_dynamics.store import CoreSessionStore


def _jev_ignore(join: float, *, reason: str = "open_group_topic", conf: float = 0.80) -> dict[str, Any]:
    return {
        "join": {"type": "noul", "noul": join},
        "action": {
            "type": "choice",
            "choice": "ignore",
            "confidence": conf,
            "probabilities": {"ignore": 0.85, "acknowledge": 0.03, "clarify": 0.02, "reply": 0.08, "close": 0.02},
        },
        "state": {
            "type": "choice",
            "choice": "observing",
            "confidence": 0.85,
            "probabilities": {"observing": 0.85, "casual": 0.05, "focused": 0.02, "supportive": 0.02, "playful": 0.04, "disengaging": 0.02},
        },
        "length": {"type": "choice", "choice": "brief", "confidence": 0.80, "probabilities": {"brief": 0.80, "normal": 0.15, "detailed": 0.05}},
        "reason": {
            "type": "choice",
            "choice": reason,
            "confidence": 0.85,
            "probabilities": {
                k: (0.85 if k == reason else 0.02)
                for k in (
                    "addressed_request", "addressed_question", "ongoing_thread", "open_group_topic",
                    "social_signal", "other_recipient", "boundary_or_sensitive", "low_value_chatter",
                )
            },
        },
    }


def _make_input(
    text: str,
    *,
    presence_knob: str = "lively",
    routing: RoutingResult | None = None,
    homeostatic_join_delta: float = 0.0,
    is_private: bool = False,
    explicit_mention: bool = False,
    explicit_reply_to_bot: bool = False,
) -> DecisionInput:
    return DecisionInput(
        umo="qq:GroupMessage:620537488",
        group_id="620537488",
        user_id="u1",
        sender_name="Alice",
        text=text,
        msg_id="m1",
        persona_id="anan",
        vibe_mode=GroupChatMode.CHILL_FADE,
        telemetrics=RoomTelemetrics(mpm=4.0),
        routing=routing or RoutingResult(),
        presence_knob=presence_knob,
        homeostatic_join_delta=homeostatic_join_delta,
        is_private=is_private,
        explicit_mention=explicit_mention,
        explicit_reply_to_bot=explicit_reply_to_bot,
    )


def test_a_build_decision_state_places_conversation_and_routing_first() -> None:
    inp = _make_input("大家觉得新版本强度怎么样？")
    inp.context_blocks["world_state"] = {"activity": "散步"}
    state = build_decision_state(inp)
    keys = list(state.keys())
    assert keys[0] == "conversation"
    assert keys[1] == "routing"
    assert keys[-1] == "decision_prompt"
    assert keys.index("conversation") < keys.index("policy") < keys.index("decision_prompt")
    assert keys.index("routing") < keys.index("policy") < keys.index("decision_prompt")


def test_b_calibrated_ambient_promotes_lively_and_sensible_with_delta() -> None:
    assert DEFAULT_AMBIENT_COOLDOWN_SECONDS == 45.0
    assert DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR == 0.23
    assert DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR == 0.36
    assert DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY == 0.04

    # Lively >= 0.23 promotes even when Jev picked action=ignore
    inp_lively = _make_input("这把新卡组强度真的离谱", presence_knob="lively")
    dec_lively = map_answers_to_decision(_jev_ignore(0.24), inp_lively, backend="builtin:jev")
    assert dec_lively.should_reply is True
    assert dec_lively.action == "reply"
    assert dec_lively.reason == "open_group_topic"
    assert dec_lively.confidence == 0.24
    assert dec_lively.backend == "builtin:jev:ambient_calibrated"

    # Below lively floor stays silent
    dec_low = map_answers_to_decision(_jev_ignore(0.21), inp_lively, backend="builtin:jev")
    assert dec_low.should_reply is False

    # Silence relaxation (-0.08) lowers effective lively floor to 0.15 (clamped)
    inp_relaxed = _make_input("这把新卡组强度真的离谱", presence_knob="lively", homeostatic_join_delta=-0.08)
    dec_relaxed = map_answers_to_decision(_jev_ignore(0.16), inp_relaxed, backend="builtin:jev")
    assert dec_relaxed.should_reply is True
    assert dec_relaxed.backend == "builtin:jev:ambient_calibrated"

    # Sensible uses 0.36 floor
    inp_sens = _make_input("今晚吃火锅还是烧烤好呢", presence_knob="sensible")
    assert map_answers_to_decision(_jev_ignore(0.30), inp_sens, backend="builtin:jev").should_reply is False
    dec_sens = map_answers_to_decision(_jev_ignore(0.37), inp_sens, backend="builtin:jev")
    assert dec_sens.should_reply is True
    assert dec_sens.backend == "builtin:jev:ambient_calibrated"

    # Disabling calibrated_ambient_enabled restores strict ignore
    dec_off = map_answers_to_decision(
        _jev_ignore(0.50), inp_lively, backend="builtin:jev", calibrated_ambient_enabled=False
    )
    assert dec_off.should_reply is False


def test_c_calibrated_ambient_excludes_images_trivial_at_other_and_sensitive() -> None:
    # Bare [图片] / prefixed [图片] excluded
    for img_txt in ("[图片]", "[图片 id=img_1]", "[Alice]: [图片]"):
        dec = map_answers_to_decision(_jev_ignore(0.65), _make_input(img_txt, presence_knob="lively"), backend="builtin:jev")
        assert dec.should_reply is False

    # Trivial chatter / too short excluded
    for short_txt in ("哈哈", "666", "确实", "哦哦哦"):
        dec = map_answers_to_decision(_jev_ignore(0.65), _make_input(short_txt, presence_knob="lively"), backend="builtin:jev")
        assert dec.should_reply is False

    # Explicit @other excluded even with high join_prob
    rt_at = RoutingResult(addressee_ids=("u2",), bot_is_addressee=False, addressee_confidence=0.95, reason="rule_explicit_mention")
    dec_at = map_answers_to_decision(_jev_ignore(0.80), _make_input("@Bob 你帮我看看这个", routing=rt_at), backend="builtin:jev")
    assert dec_at.should_reply is False

    # boundary_or_sensitive excluded even with high join_prob
    dec_sens = map_answers_to_decision(
        _jev_ignore(0.80, reason="boundary_or_sensitive"),
        _make_input("大家别吵了冷静一下吧"),
        backend="builtin:jev",
    )
    assert dec_sens.should_reply is False

    # Ghost mode excluded
    dec_ghost = map_answers_to_decision(_jev_ignore(0.80), _make_input("这游戏真好玩呀", presence_knob="ghost"), backend="builtin:jev")
    assert dec_ghost.should_reply is False


def test_d_verified_peer_quote_is_blocked_before_model_in_both_modes() -> None:
    async def _run() -> None:
        gw = LLMGateway()
        decider = BuiltinParticipationDecider(gw, backend="jev")
        jev_calls: list[str] = []

        async def _mock_jev(state: dict[str, Any], _qs: dict[str, Any]) -> dict[str, Any]:
            txt = str(state["conversation"]["text"])
            jev_calls.append(txt)
            jp = 0.25 if "边界值" in txt else 0.28
            return _jev_ignore(jp, reason="other_recipient")

        decider.bind_jev_evaluator(_mock_jev)
        rt_quote = RoutingResult(addressee_ids=("u2",), bot_is_addressee=False, addressee_confidence=0.95, reason="rule_explicit_quote")
        rt_at = RoutingResult(addressee_ids=("u2",), bot_is_addressee=False, addressee_confidence=0.95, reason="rule_explicit_mention")

        # 1. Sensible quote is hard-blocked by rule without calling Jev
        r_sens = await decider.decide(_make_input("这梗太好笑了真的顶不住", presence_knob="sensible", routing=rt_quote))
        assert r_sens.should_reply is False and r_sens.backend == "builtin:rule" and jev_calls == []

        # 2. Lively short/image quote (<6 chars) stays hard-blocked by rule
        r_short = await decider.decide(_make_input("太离谱了", presence_knob="lively", routing=rt_quote))
        assert r_short.should_reply is False and r_short.backend == "builtin:rule" and jev_calls == []
        r_img = await decider.decide(_make_input("[图片]", presence_knob="lively", routing=rt_quote))
        assert r_img.should_reply is False and r_img.backend == "builtin:rule" and jev_calls == []

        # 3. Explicit @other in lively is STILL hard-blocked by rule
        r_at = await decider.decide(_make_input("@Bob 你看这个真的笑死我了", presence_knob="lively", routing=rt_at))
        assert r_at.should_reply is False and r_at.backend == "builtin:rule" and jev_calls == []

        # A longer quote cannot convert an explicit recipient into a public audience.
        r_border = await decider.decide(_make_input("边界值测试这条刚好不够分", presence_knob="lively", routing=rt_quote))
        assert r_border.should_reply is False and r_border.backend == "builtin:rule"
        r_pass = await decider.decide(_make_input("这梗真的太离谱了我笑晕过去", presence_knob="lively", routing=rt_quote))
        assert r_pass.should_reply is False and r_pass.reason == "other_recipient"
        assert not jev_calls

    asyncio.run(_run())


def test_e_false_barge_in_not_recorded_during_pre_decision_judging(tmp_path: Path) -> None:
    async def _run() -> None:
        reset_hub()
        store = CoreSessionStore(tmp_path / "barge.db")
        store.init()
        handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
        in_decider = asyncio.Event()
        release_decider = asyncio.Event()
        in_reply_gen = asyncio.Event()
        release_reply_gen = asyncio.Event()
        mode = {"step": "pre_decision"}

        async def _slow_gen(_ctx: ReplyContext, _dec: ParticipationDecision) -> str:
            in_reply_gen.set()
            await release_reply_gen.wait()
            return "回复内容"

        sched = CoreDialogueScheduler(
            handle=handle,
            config=CoreConfig(enable=True, takeover_all=True, debounce_seconds=0.05, presence_knob="lively"),
            store=store,
            reply_generator=_slow_gen,
            segment_sender=lambda *_a: asyncio.sleep(0),
            sleep_fn=lambda _s: asyncio.sleep(0),
        )
        sched.debounce.configure(base_cooldown=0.05, extended_cooldown=0.10, direct_tail_seconds=0.05, direct_complete_tail_seconds=0.04)

        async def _custom_decide(inp: DecisionInput) -> ParticipationDecision:
            if mode["step"] == "pre_decision":
                in_decider.set()
                await release_decider.wait()
                return ParticipationDecision(False, "ignore", "observing", "brief", "low_value_chatter", 0.9, 0.1, inp.msg_id, "test")
            return ParticipationDecision(True, "reply", "casual", "brief", "addressed_request", 0.95, 0.95, inp.msg_id, "test")

        sched.decider.decide = _custom_decide  # type: ignore[method-assign]
        try:
            # 1. Interrupt during pre-decision judging -> MUST NOT increment barge_ins_recent!
            t1 = asyncio.create_task(
                sched.ingest_message(
                    umo="qq:g_b", group_id="g_b", user_id="u1", sender_name="Alice",
                    text="第一句还在决策中", msg_id="b1", bot_id="bot", immediate=True,
                )
            )
            await asyncio.wait_for(in_decider.wait(), timeout=1.0)
            await sched.ingest_message(
                umo="qq:g_b", group_id="g_b", user_id="u1", sender_name="Alice",
                text="补充一句打断决策", msg_id="b2", bot_id="bot",
            )
            release_decider.set()
            await t1
            _, _, rctx1 = sched.room_budget.compute_homeostatic_adjustment("qq:g_b")
            assert rctx1["barge_ins_recent"] == 0

            # 2. Interrupt AFTER decision.should_reply=True (during reply generation) -> DOES record barge-in!
            await sched.debounce.reset_session("qq:g_b")
            mode["step"] = "post_decision"
            t2 = asyncio.create_task(
                sched.ingest_message(
                    umo="qq:g_b", group_id="g_b", user_id="u1", sender_name="Alice",
                    text="帮我写个东西吧", msg_id="b3", mentioned_users=["bot"], bot_id="bot", immediate=True,
                )
            )
            await asyncio.wait_for(in_reply_gen.wait(), timeout=1.0)
            await sched.ingest_message(
                umo="qq:g_b", group_id="g_b", user_id="u1", sender_name="Alice",
                text="算了换一个需求", msg_id="b4", bot_id="bot",
            )
            release_reply_gen.set()
            await t2
            _, _, rctx2 = sched.room_budget.compute_homeostatic_adjustment("qq:g_b")
            assert rctx2["barge_ins_recent"] == 1
        finally:
            await sched.close()
            store.close()

    asyncio.run(_run())


def test_f_and_g_timing_miss_rate_silence_decay_and_world_walking_vs_sleep() -> None:
    tracker = RoomBudgetTracker()
    t0 = 10000.0
    tracker.record_bot_reply("qq:g_decay", now=t0, is_ambient=True)
    tracker.record_human_turn("qq:g_decay", now=t0 + 100.0, count=15)

    # At 10 min (600s <= 900s): full timing_miss_rate penalty applies
    j_10m, _, ctx_10m = tracker.compute_homeostatic_adjustment(
        "qq:g_decay", presence_knob="lively", timing_miss_rate=0.45, world_state="正在外出散步/赶路", now=t0 + 600.0
    )
    assert ctx_10m["adaptive_join_delta"] == 0.075

    # At 22.5 min (1350s): timing_miss_rate decays to 50% (0.0375)
    j_22m, _, ctx_22m = tracker.compute_homeostatic_adjustment(
        "qq:g_decay", presence_knob="lively", timing_miss_rate=0.45, world_state="正在外出散步/赶路", now=t0 + 1350.0
    )
    assert 0.035 <= ctx_22m["adaptive_join_delta"] <= 0.040
    assert j_22m < j_10m

    # At 30+ min (1800s): timing_miss_rate decays completely to 0.0, so silence_relax works fully!
    j_30m, c_30m, ctx_30m = tracker.compute_homeostatic_adjustment(
        "qq:g_decay", presence_knob="lively", timing_miss_rate=0.45, world_state="正在外出散步/赶路", now=t0 + 1800.0
    )
    assert "adaptive_join_delta" not in ctx_30m
    assert j_30m < 0.0 and c_30m < 0.0

    # Meanwhile, true sleep ("熟睡") STILL blocks silence_relax cleanly!
    j_sleep, c_sleep, _ = tracker.compute_homeostatic_adjustment(
        "qq:g_decay", presence_knob="lively", timing_miss_rate=0.45, world_state="深夜熟睡中", now=t0 + 1800.0
    )
    assert (j_sleep, c_sleep) == (0.0, 0.0)
