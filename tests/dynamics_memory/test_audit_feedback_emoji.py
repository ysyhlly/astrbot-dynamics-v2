"""M13/M14. Reaction scoring, undo and writes interleaved with evaluation."""

import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from itertools import permutations

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, ExpressionLesson, UtteranceFeedback
from dynamics_memory.services.feedback_emoji import compute_emoji_score
from dynamics_memory.services.feedback_scoring import contribution, judge_input, score_reactions
from dynamics_memory.services.feedback_utils import compute_reward

ROOM = "qq:GroupMessage:811"
MESSAGE = "receipt-1"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def create(rt, **changes):
    defaults = dict(umo=ROOM, persona_id="anan", reply_text="晚安", replied_at=time.time() - 500,
                    platform_msg_ids=[MESSAGE], trigger_text="先睡了", target_member_id="a")
    return rt.store.feedback.create_pending_utterance(UtteranceFeedback(**{**defaults, **changes}))


def lesson(rt):
    return rt.store.feedback.upsert_lesson(ExpressionLesson(
        umo=ROOM, persona_id="anan", lesson_key="short", guidance="说重点",
    ))[0]


def react(rt, emoji="128078", *, user="a", add=True):
    return rt.feedback_emoji.handle_notice_event({
        "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": ROOM,
        "user_id": user, "self_id": "bot", "message_id": MESSAGE, "is_add": add, "likes": [{"emoji_id": emoji}],
    })


def evaluate(rt, *, verdict="neutral", signal="natural_closure", hook=None):
    async def chat(prompt, **kwargs):
        item, = json.loads(prompt)["items"]
        if hook:
            await hook(item)
        return json.dumps({"evaluations": [{"feedback_id": item["feedback_id"], "verdict": verdict,
                                            "signal_type": signal, "confidence": .9}]})
    rt.handle.hub.llm.bind_chat(chat)
    result = asyncio.run(rt.feedback_eval.evaluate_matured_batch(ROOM))
    return result


def outcome(row):
    return (row.outcome_pos, row.outcome_neu, row.outcome_neg, row.outcome_cold,
            row.effectiveness_score, row.status)


def test_dislike_undo_restores_neutral_and_exact_case_and_lesson_scores_after_reload(rt):
    fb = rt.store.feedback
    source = create(rt, platform_msg_ids=[], window_status="evaluated", verdict="positive")
    strategy = lesson(rt)
    case = create(rt, injected_case_ids=[source.id], injected_lesson_ids=[strategy.id])
    assert evaluate(rt)["evaluated"] == 1
    original = fb.get_feedback(case.id)
    before = [outcome(fb.get_feedback(source.id)), outcome(fb.get_lesson(strategy.id))]
    assert before[0] == before[1] == (0, 0, 0, 0, .5, "active")
    added = asyncio.run(react(rt))
    assert added["verdict_changed"] and added["reward"] == pytest.approx(-.60)
    assert fb.get_feedback(case.id).verdict == "negative"
    assert fb.get_lesson(strategy.id).outcome_neg == fb.get_feedback(source.id).outcome_neg == 1
    assert not asyncio.run(react(rt))["verdict_changed"]
    rt.store.close()
    rt.store.init()
    removed = asyncio.run(react(rt, add=False))
    assert removed["reaction_count"] == 0 and removed["verdict_changed"]
    assert not asyncio.run(react(rt, add=False))["verdict_changed"]
    after = fb.get_feedback(case.id)
    assert (after.verdict, after.signal_type, after.is_cold_room, after.reward) == ("neutral", "natural_closure", False, 0)
    assert not after.emoji_reactions and not after.emoji_reaction_bonus
    assert after.confidence == original.confidence and after.human_verified == original.human_verified
    assert after.reward_breakdown["final"] == original.reward_breakdown["final"]
    assert [outcome(fb.get_feedback(source.id)), outcome(fb.get_lesson(strategy.id))] == before


@pytest.mark.parametrize("manual_status", [None, "archived", "disabled", "pending_review"])
def test_only_automation_owned_archive_can_be_reversed(rt, manual_status):
    fb = rt.store.feedback
    strategy = lesson(rt)
    for _ in range(3):
        fb.record_injection([], [strategy.id])
    for _ in range(2):
        fb.apply_closed_loop_outcome([], [strategy.id], verdict="negative", is_cold_room=False)
    before = outcome(fb.get_lesson(strategy.id))
    create(rt, window_status="evaluated", verdict="neutral", signal_type="natural_closure",
           injected_lesson_ids=[strategy.id])
    asyncio.run(react(rt))
    assert fb.get_lesson(strategy.id).status == "archived"
    if manual_status:
        fb.update_lesson(strategy.id, status=manual_status)
    asyncio.run(react(rt, add=False))
    assert outcome(fb.get_lesson(strategy.id)) == (*before[:-1], manual_status or "active")


def test_rescue_then_undo_restores_legacy_cold_and_mixed_reactions(rt):
    fb = rt.store.feedback
    strategy = lesson(rt)
    fb.apply_closed_loop_outcome([], [strategy.id], verdict="negative", is_cold_room=True)
    reward, bd = compute_reward("negative", "cold_room_ignored", True, .8)
    case = create(rt, window_status="evaluated", verdict="negative", signal_type="cold_room_ignored",
                  is_cold_room=True, confidence=.8, reward=reward, reward_breakdown=bd, injected_lesson_ids=[strategy.id])
    before = outcome(fb.get_lesson(strategy.id))
    assert asyncio.run(react(rt, "128077"))["verdict_changed"]
    assert fb.get_feedback(case.id).verdict == "positive"
    asyncio.run(react(rt, user="b"))
    assert fb.get_feedback(case.id).verdict == "negative"
    asyncio.run(react(rt, user="b", add=False))
    assert fb.get_feedback(case.id).verdict == "positive"
    asyncio.run(react(rt, "128077", add=False))
    saved = fb.get_feedback(case.id)
    assert (saved.verdict, saved.signal_type, saved.is_cold_room, saved.reward) == (
        "negative", "cold_room_ignored", True, reward,
    )
    assert outcome(fb.get_lesson(strategy.id)) == before


@pytest.mark.parametrize("change,expected_count", [("remove", 0), ("add", 2)])
def test_evaluation_calibrates_with_current_reactions_and_never_writes_old_snapshot(rt, change, expected_count):
    fb = rt.store.feedback
    strategy = lesson(rt)
    case = create(rt, injected_lesson_ids=[strategy.id])
    asyncio.run(react(rt, "128077"))

    async def during_request(item):
        assert len(item["emoji_reactions"]["items"]) == 1
        notice = await react(rt, "128077", user="a" if change == "remove" else "b", add=change == "add")
        assert notice["reaction_count"] == expected_count

    result = evaluate(rt, verdict="positive", signal="explicit_positive", hook=during_request)
    assert result["evaluated"] == 1
    saved = fb.get_feedback(case.id)
    assert len(saved.emoji_reactions) == expected_count
    assert saved.emoji_reaction_bonus == pytest.approx(.32 if expected_count else 0)
    if expected_count:
        assert {r["reactor_id"] for r in saved.emoji_reactions} == {"a", "b"}
        assert saved.verdict == "positive" and saved.reward == 1 and fb.get_lesson(strategy.id).outcome_pos == 1
        assert saved.reward_breakdown["emoji_reaction_bonus"] == .32
        for user in ("b", "a"):
            asyncio.run(react(rt, "128077", user=user, add=False))
        saved = fb.get_feedback(case.id)
    assert saved.verdict == "neutral" and saved.reward == 0 and saved.confidence <= .45
    assert outcome(fb.get_lesson(strategy.id)) == (0, 0, 0, 0, .5, "active")


def test_stale_notice_lookup_cannot_erase_reactor_or_manual_verdict(rt, monkeypatch):
    fb = rt.store.feedback
    case = create(rt, window_status="evaluated", verdict="neutral", signal_type="natural_closure")
    monkeypatch.setattr(fb, "find_by_platform_msg_id", lambda *_: case)
    asyncio.run(react(rt, "128077"))
    fb.manual_override(case.id, human_verdict="positive", human_rewrite="保留我的示范")
    asyncio.run(react(rt, user="b"))
    asyncio.run(react(rt, "128077", add=False))
    saved = fb.get_feedback(case.id)
    assert [e["reactor_id"] for e in saved.emoji_reactions] == ["b"]
    assert saved.verdict == "neutral" and saved.effective_verdict == "positive" and saved.reward == 1
    assert saved.human_verified and saved.human_rewrite == "保留我的示范"


def test_no_partial_write_if_outcome_update_fails(rt, monkeypatch):
    fb = rt.store.feedback
    strategy = lesson(rt)
    case = create(rt, window_status="evaluated", verdict="neutral", signal_type="natural_closure",
                  injected_lesson_ids=[strategy.id])
    before = fb.get_feedback(case.id)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("injected failure")

    monkeypatch.setattr(fb, "apply_closed_loop_delta", broken)
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(react(rt))
    assert fb.get_feedback(case.id) == before


def test_late_reactions_do_not_turn_a_soft_boundary_into_training(rt):
    case = create(rt)
    rt.store.add_evidence(EvidenceTurn(umo=ROOM, persona_id="anan", sender_id="a",
                                       timestamp=case.replied_at + 1, text="别这么说"))
    assert evaluate(rt, verdict="positive", signal="continued_engagement")["evaluated"] == 1
    for emoji in ("128077", "128078"):
        asyncio.run(react(rt, emoji))
        row = rt.store.feedback.get_feedback(case.id)
        assert row.reward_breakdown["soft_boundary"] and row.emoji_reaction_bonus == 0
        assert row.verdict == "neutral" and not row.reward


def test_undo_rating_reconciles_a_dislike_retracted_while_locked(rt):
    fb = rt.store.feedback
    strategy = lesson(rt)
    case = create(rt, injected_lesson_ids=[strategy.id])
    assert evaluate(rt)["evaluated"] == 1
    before = outcome(fb.get_lesson(strategy.id))
    asyncio.run(react(rt))
    assert fb.get_lesson(strategy.id).outcome_neg == 1
    fb.manual_override(case.id, human_verdict="positive")
    asyncio.run(react(rt, add=False))
    assert fb.get_feedback(case.id).effective_verdict == "positive"
    restored = fb.manual_override(case.id, human_verdict="")
    assert restored.verdict == "neutral" and restored.reward == 0
    assert outcome(fb.get_lesson(strategy.id)) == before


def test_manual_rating_while_model_waits_wins_and_does_not_score(rt):
    fb = rt.store.feedback
    strategy = lesson(rt)
    case = create(rt, injected_lesson_ids=[strategy.id])

    async def during_request(_):
        fb.manual_override(case.id, human_verdict="positive", human_rewrite="保留")
        await react(rt)

    assert not evaluate(rt, hook=during_request)["evaluated"]
    saved = fb.get_feedback(case.id)
    assert saved.human_verified and saved.effective_verdict == "positive" and saved.reward == 1
    assert saved.effective_rewrite == "保留" and len(saved.emoji_reactions) == 1
    assert outcome(fb.get_lesson(strategy.id)) == (0, 0, 0, 0, .5, "active")


def test_eval_privacy_change_while_waiting_prohibits_score(rt):
    fb = rt.store.feedback
    strategy = lesson(rt)
    case = create(rt, injected_lesson_ids=[strategy.id])
    asyncio.run(react(rt, "128077", user="b"))

    async def during_request(_):
        rt.chronicle_store.hide_target(ROOM, "member", "b")

    assert not evaluate(rt, verdict="positive", signal="explicit_positive", hook=during_request)["evaluated"]
    assert fb.get_feedback(case.id).window_status == "pending"
    assert not fb.find_matured_pending(ROOM, force_all=True)
    assert outcome(fb.get_lesson(strategy.id)) == (0, 0, 0, 0, .5, "active")


@pytest.mark.parametrize(("verdict", "signal", "cold"), [
    ("positive", "explicit_positive", False), ("neutral", "natural_closure", False),
    ("negative", "cold_room_ignored", True), ("negative", "explicit_negative", False),
])
@pytest.mark.parametrize("followup", ["", "我是说那一条记录", "别这么说"])
def test_scoring_is_independent_of_reaction_history(verdict, signal, cold, followup):
    reactions = [
        {"reactor_id": who, "emoji_id": what}
        for who, what in (("a", "128077"), ("a", "128078"), ("b", "128077"), ("c", "128078"))
    ]
    rows = [{"text": followup, "attribution": "exact"}] if followup else []
    case = UtteranceFeedback(umo=ROOM, reply_text="我刚回家", reaction_window=rows)
    judge = judge_input(verdict, signal, cold, .9, {"dimensions": {"engagement": 1, "ignored": 4}})
    original = score_reactions(case, compute_emoji_score([]), judge=judge)
    for sequence in permutations(reactions):
        fb = original
        current = []
        for update in (current.append, current.remove):
            for change in sequence:
                update(change)
                emoji = compute_emoji_score(current)
                fb = score_reactions(replace(fb, emoji_reactions=current.copy()), emoji)
                fresh = score_reactions(replace(case, emoji_reactions=current.copy()), emoji, judge=judge)
                assert fb == fresh
        assert fb == original and contribution(fb) == contribution(original)


def test_unlike_after_upgrade_recovers_old_pre_override_fields(rt):
    fb = rt.store.feedback
    strategy = lesson(rt)
    fb.apply_closed_loop_outcome([], [strategy.id], verdict="negative", is_cold_room=False)
    _, old = compute_reward("neutral", "natural_closure", False, .8)
    old.update(base_reward_before_emoji=-.35, emoji_reaction_bonus=-.25, final=-.60)
    case = create(rt, window_status="evaluated", verdict="negative", signal_type="explicit_negative",
                  reward=-.60, confidence=.8, reward_breakdown=old, injected_lesson_ids=[strategy.id],
                  emoji_reaction_bonus=-.25, emoji_reactions=[{"reactor_id": "a", "emoji_id": "128078"}])
    asyncio.run(react(rt, add=False))
    restored = fb.get_feedback(case.id)
    assert (restored.verdict, restored.reward, restored.signal_type) == ("neutral", 0, "natural_closure")
    assert outcome(fb.get_lesson(strategy.id)) == (0, 0, 0, 0, .5, "active")
