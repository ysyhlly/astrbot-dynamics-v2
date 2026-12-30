"""Room pacing at decision boundaries, without provider, network or platform I/O."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_proactive_calibration import _make_input
from test_rhythm_pacing_and_batch import _jev_answers
from test_room_rhythm_integration import ROOM, message, session

from chat_dynamics.models import RoomTelemetrics, RoutingResult
from chat_dynamics.services.decider import BuiltinParticipationDecider
from chat_dynamics.services.decision_codec import build_decision_state, map_answers_to_decision
from chat_dynamics.services.decision_replay import run_turn_replay, summarize_plugin_decision_blocks
from chat_dynamics.services.room_rhythm import RoomBudgetTracker
from chat_dynamics.services.tuning_sync import apply_homeostatic_context

QUESTION = "大家知道这个报错怎么处理吗？"
SPARSE = RoomTelemetrics(mpm=1, sample_size=1, unique_speakers=1)
BUSY = RoomTelemetrics(mpm=18, sample_size=18, unique_speakers=6)


@pytest.mark.parametrize("backend", ["jev", "llm"])
@pytest.mark.parametrize("mode", ["lively", "sensible"])
def test_thresholds_monotonic_on_both_engines(mode, backend):
    async def run():
        inp = _make_input(QUESTION, presence_knob=mode)
        answers = _jev_answers(action="ignore", confidence=0.65, join=0.54)

        async def jev(_state, _questions):
            return answers

        async def llm(*args, **kwargs):
            return json.dumps({"answers": answers})

        decider = BuiltinParticipationDecider(SimpleNamespace(chat=llm), backend=backend, jev_evaluator=jev)
        assert (await decider(inp)).should_reply
        decider.configure(calibrated_ambient_lively_floor=0.95, calibrated_ambient_sensible_floor=0.95)
        answers["join"]["noul"] = 0.94
        assert not (await decider(inp)).should_reply
        answers["join"]["noul"] = 0.95
        assert (await decider(inp)).should_reply
        decider.configure(calibrated_ambient_lively_floor=0.23, calibrated_ambient_sensible_floor=0.36)
        for prob in (0.35, 0.55, 0.80, 0.99):
            answers["join"]["noul"] = prob
            for threshold in (70, 90, 95, 100):
                decider.configure(reply_probability_threshold=threshold)
                replies = []
                for pacing in (-0.04, 0.0, 0.08, 0.16, 0.20):
                    inp.homeostatic_join_delta = pacing
                    decision = await decider(inp)
                    assert "fallback" not in decision.backend
                    replies.append(decision.should_reply)
                assert replies == sorted(replies, reverse=True)
        inp.homeostatic_join_delta = 0.0
        decider.configure(reply_probability_threshold=70, min_confidence=0.95)
        answers = _jev_answers(join=0.50, action="reply", confidence=0.65)
        assert not (await decider(inp)).should_reply

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["other_recipient", "low_value_chatter", "boundary_or_sensitive",
                                    "ongoing_thread", "social_signal", "addressed_question"])
def test_non_public_ignore_never_becomes_reply(reason):
    inp = _make_input(QUESTION, homeostatic_join_delta=-0.12)
    vote = _jev_answers(join=0.99, action="ignore", confidence=0.8, reason=reason)
    assert not map_answers_to_decision(vote, inp, backend="test").should_reply


@pytest.mark.parametrize("guard", ["ongoing", "self", "missing", "all", "strong_ignore", "weak_reason", "ending", "noise"])
def test_ambiguous_and_disengaging_messages_stay_out_of_calibration(guard):
    inp = _make_input(QUESTION)
    vote = _jev_answers(action="ignore", join=0.65, confidence=0.8)
    if guard == "ongoing":
        inp.routing.ongoing_bot_thread = True
    if guard == "self":
        inp.routing.reason = "recipient_self"
    if guard == "missing":
        inp.metadata["reply_to_id"] = "unknown"
    if guard == "all":
        inp.metadata["at_all"] = True
    if guard == "strong_ignore":
        vote["action"]["confidence"] = 0.95
        vote["reason"]["confidence"] = 1.0
    if guard == "weak_reason":
        vote["reason"]["confidence"] = 0.45
    if guard == "ending":
        inp.text = "不用回复我了"
    if guard == "noise":
        inp.text = "[甲]: 哈哈\n[乙]: 收到\n[丙]: [图片]"
    assert not map_answers_to_decision(vote, inp, backend="test").should_reply


@pytest.mark.parametrize("reason", ["recipient_pair", "rule_recent_peer_exchange"])
def test_speaker_alternation_alone_does_not_disqualify_a_public_invitation(reason):
    inp = _make_input(QUESTION, routing=RoutingResult(reason=reason, addressee_ids=("peer",), addressee_confidence=0.6))
    vote = _jev_answers(join=0.41, action="reply")
    assert map_answers_to_decision(vote, inp, backend="test").should_reply
    inp.text = "我也觉得你讲得很有道理"
    assert not map_answers_to_decision(vote, inp, backend="test").should_reply


@pytest.mark.parametrize("interval", [75, 1799, 1801, 3600])
def test_slow_room_needs_real_opportunities_and_a_current_invitation(interval):
    tracker = RoomBudgetTracker()
    for i in range(3):
        tracker.record_human_turn(ROOM, now=i * interval)
    query = dict(now=3 * interval, telemetrics=SPARSE, invitation=True)
    assert tracker.compute_homeostatic_adjustment(ROOM, **query)[:2] == (-0.04, -0.02)
    for override in (dict(invitation=False), dict(telemetrics=BUSY), dict(is_direct=True),
                     dict(is_ongoing=True), dict(presence_knob="ghost"), dict(world_state={"state": "sleep"}),
                     dict(world_state={"dnd": True}), dict(world_state={"do_not_disturb": True})):
        assert tracker.compute_homeostatic_adjustment(ROOM, **(query | override))[:2] == (0.0, 0.0)
    assert tracker.compute_homeostatic_adjustment(ROOM, **query, world_state={"state": "awake", "activity": "说到睡觉"})[0] < 0
    tracker.configure(homeostatic_enabled=False)
    assert tracker.compute_homeostatic_adjustment(ROOM, **query)[:2] == (0, 0)
    tracker.configure(homeostatic_enabled=True)
    assert tracker.compute_homeostatic_adjustment(ROOM, now=86400, telemetrics=SPARSE, invitation=True)[:2] == (0, 0)


def test_rapid_chat_only_tightens_after_delivery_and_relaxes_over_time():
    tracker = RoomBudgetTracker()
    tracker.record_human_turn(ROOM, count=3, now=0)
    assert tracker.compute_homeostatic_adjustment(ROOM, now=360, telemetrics=SPARSE, invitation=True)[0] == 0
    assert tracker.compute_homeostatic_adjustment(ROOM, now=360, telemetrics=BUSY)[0] == 0
    tracker.record_bot_reply(ROOM, now=400)
    single = RoomTelemetrics(mpm=25, sample_size=25, unique_speakers=1)
    assert tracker.compute_homeostatic_adjustment(ROOM, now=420, telemetrics=single)[0] == 0.08
    assert tracker.compute_homeostatic_adjustment(ROOM, now=420, telemetrics=BUSY)[0] == 0.12
    tracker.record_bot_reply(ROOM, now=421)
    join, conf, ctx = tracker.compute_homeostatic_adjustment(ROOM, now=441, telemetrics=BUSY)
    assert join == ctx["join_delta"] == 0.16 and conf == ctx["conf_delta"] == 0.08
    assert ctx["ambient_replies_last_min"] == 2 and ctx["seconds_since_ambient_reply"] == 20
    assert tracker.compute_homeostatic_adjustment(ROOM, now=481, telemetrics=BUSY)[0] == 0


def test_reliable_feedback_is_bounded_decays_and_does_not_double_charge():
    tracker = RoomBudgetTracker()

    def measure(feedback, **kwargs):
        return tracker.compute_homeostatic_adjustment(ROOM, ambient_feedback=feedback, timing_miss_rate=1,
                                                      invitation=True, **kwargs)[0]

    bad = dict(samples=5, misses=3, engaged=1, age_seconds=0)
    good = dict(samples=5, misses=0, engaged=4, age_seconds=0)
    for invalid in ({}, "old", bad | {"samples": 1, "misses": 1, "engaged": 0}, bad | {"misses": -1},
                    bad | {"engaged": 3}, good | {"samples": True}, good | {"age_seconds": float("nan")}):
        assert measure(invalid) == 0
    assert 0 < measure(bad | {"age_seconds": 36 * 3600}) < measure(bad) < 0.14
    assert -0.05 < measure(good) < 0
    assert measure(good | {"age_seconds": 7 * 86400}) == 0
    assert measure(good, world_state={"state": "sleep"}) == measure(good, telemetrics=BUSY) == 0
    assert measure(bad, is_direct=True) == 0


def test_legacy_rates_do_not_reenter_the_prompt_or_overwrite_snapshot():
    inp = _make_input(QUESTION)
    inp.extra = {"timing_miss_rate": 1.0, "cold_room_rate": 1.0, "familiarity": {"score": 0.6}}
    inp.context_blocks["memory_signals"] = "近1次发言误插话/冷场率 100% (1/1)｜熟悉的成员"
    scheduler = SimpleNamespace(room_budget=RoomBudgetTracker(), hub=SimpleNamespace(), runtime_tuning={})
    args = dict(umo=inp.umo, presence_knob=inp.presence_knob, is_direct=False, is_ongoing=False, now=350)
    apply_homeostatic_context(scheduler, inp, **args)
    assert 0 < inp.homeostatic_join_delta <= 0.025
    inp.extra["ambient_feedback"] = {"samples": 0, "misses": 0, "engaged": 0, "age_seconds": 0}
    apply_homeostatic_context(scheduler, inp, **args)
    assert inp.homeostatic_join_delta == 0
    summary = summarize_plugin_decision_blocks(inp)
    original = deepcopy(summary)
    live = build_decision_state(inp)
    inp.context_blocks = summary
    assert build_decision_state(inp) == live and summary == original
    assert live["persona_context"]["familiarity"]["score"] == 0.6
    assert live["persona_context"]["memory_signals"] == "熟悉的成员"
    for stale in ("100%", "timing_miss_rate", "ambient_feedback", "cold_room_rate", "join_delta", "conf_delta"):
        assert stale not in str(live)


def test_sender_group_shares_only_ambient_limit_and_releases_cancelled_reservations():
    tracker = RoomBudgetTracker(ambient_cooldown_seconds=18, budget_sensible=1)
    a, b = "qq:GroupMessage:1_42", "qq:GroupMessage:2_42"
    other = ("alt:GroupMessage:1_42", "qq:GroupMessage:3_42", "qq:GroupMessage:4_42", "qq:GroupMessage:1_43")
    for umo in (a, b, *other):
        tracker.bind_split_session(umo, group_id="43" if umo == other[3] else "42",
                                   bot_id="alt" if umo == other[1] else "bot", persona_id="q" if umo == other[2] else "p")
    tracker.record_human_turn(a, count=4, now=1000)
    release = tracker.reserve_ambient(a)
    assert tracker.check_ambient_allowed(b, now=1001) == (False, "ambient_cooldown")
    assert tracker.check_ambient_allowed(b, now=1001, is_direct=True)[0]
    assert tracker.compute_homeostatic_adjustment(b, now=1001)[2]["turns_since_bot_reply"] == 0
    release()
    release()
    assert tracker.check_ambient_allowed(b, now=1001)[0]
    tracker.record_bot_reply(a, now=1002)
    assert tracker.check_ambient_allowed(b, now=1003) == (False, "ambient_cooldown")
    for umo in other:
        assert tracker.check_ambient_allowed(umo, now=1003)[0]
    assert tracker.check_ambient_allowed(b, now=1020) == (False, "ambient_rate_limit")
    assert tracker.check_ambient_allowed(b, now=1062)[0]


def test_concurrent_sender_group_turns_and_replay_respect_pending_delivery(tmp_path):
    async def run():
        async with session(tmp_path) as scene:
            started, finish = asyncio.Event(), asyncio.Event()
            scene.reply = True
            a, b = "qq:GroupMessage:1_42", "qq:GroupMessage:2_42"

            async def send_once(ctx, decision):
                if ctx.umo == a:
                    started.set()
                    await finish.wait()
                return "可以先看一下具体的报错"

            scene.scheduler._reply_generator = send_once
            task = asyncio.create_task(message(scene, "m1", umo=a))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await message(scene, "m2", umo=b, user_id="2")
                record = scene.scheduler.store.list_decision_snapshots(umo=b)[0]
                assert record["decision_json"]["reason"] == "ambient_cooldown"
                assert not scene.sent
            finally:
                finish.set()
                await task
            assert len(scene.sent) == 1
            result = await run_turn_replay(scene.scheduler, {"decision_id": record["decision_id"]})
            assert result["current"]["decision"]["reason"] == "ambient_cooldown"
            _, _, rhythm = scene.scheduler.room_budget.compute_homeostatic_adjustment(b)
            assert rhythm["ambient_replies_last_min"] == 1 and not rhythm.get("ambient_pending")

    asyncio.run(run())
