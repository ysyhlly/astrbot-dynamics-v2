"""M05/M06/M09 through the actual SQLite store, API, and synthetic model responses."""

import asyncio
import json
import time
from itertools import product

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import API_PREFIX, FEEDBACK_SIGNAL_TYPES, FEEDBACK_VERDICTS
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import ExpressionLesson, ReviewItem, UtteranceFeedback
from dynamics_memory.services.feedback_batches import select_batch
from dynamics_memory.services.feedback_emoji import compute_emoji_score
from dynamics_memory.services.feedback_scoring import contribution, judge_input, score_reactions
from dynamics_memory.services.feedback_utils import SIGNAL_TO_VERDICT, compute_reward

ROOM = "qq:GroupMessage:alpha:42"
OTHER = "qq:GroupMessage:beta:42"
DM = "qq:FriendMessage:user"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(feedback_eval_provider_id="synthetic", feedback_distill_min_cases=1)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def request(rt, route, *, post=False, **params):
    return asyncio.run(rt.handle.panel.dispatch("POST" if post else "GET", API_PREFIX + "/" + route,
                                                **{"body" if post else "params": params}))


def case(rt, member="a", **kw):
    args = dict(umo=ROOM, persona_id="p", target_member_id=member, window_status="evaluated",
                verdict="positive", signal_type="explicit_positive", reward=.8, confidence=.9,
                reply_text="正常回复", trigger_text="今天如何", replied_at=1000.)
    return rt.store.feedback.create_pending_utterance(UtteranceFeedback(**{**args, **kw}))


def lesson(rt, key, *ids, **kw):
    args = dict(umo=ROOM, persona_id="p", source_feedback_ids=list(ids), guidance="先简短回应", lesson_key=key)
    return rt.store.feedback.upsert_lesson(ExpressionLesson(**{**args, **kw}),
                                           reason="feedback_distill" if ids else "seed")[0]


def injection(rt, member="b", room=ROOM, persona="p"):
    return rt.feedback_eval.build_reply_feedback_block(room, sender_id=member, persona_id=persona, consume=False)


def health(rt, item, **args):
    data = request(rt, "feedback/health", umo=ROOM, **args)
    assert "私密" not in str(data) and "guidance" not in str(data) and DM not in str(data)
    return next(r for r in data["items"] if r["id"] == item.id)


def action(rt, row, name, **kw):
    body = dict(umo=ROOM, lesson_umo=row["umo"], lesson_id=row["id"], persona_id=row["persona_id"],
                revision=row["revision"], generation=row["generation"], action=name, confirm=True)
    return request(rt, "feedback/guard", post=True, **{**body, **kw})


@pytest.mark.parametrize(("verdict", "signal"), list(product(sorted(FEEDBACK_VERDICTS), sorted(FEEDBACK_SIGNAL_TYPES))))
def test_every_legal_pair_before_calibration(verdict, signal):
    fb = UtteranceFeedback(umo=ROOM, reply_text="我带了花", reaction_window=[{"attribution": "exact", "text": "很喜欢花"}])
    judge = judge_input(verdict, signal, False, .8, {})
    first = score_reactions(fb, compute_emoji_score([]), judge=judge)
    direct, breakdown = compute_reward(verdict, signal, False, .8)
    assert first.reward_breakdown["judge_input"] == judge
    if SIGNAL_TO_VERDICT[signal] == verdict:
        assert not first.reward_breakdown.get("rating_conflict")
        assert (direct > 0) - (direct < 0) == {"positive": 1, "negative": -1, "neutral": 0}[verdict]
    else:
        assert direct == first.reward == 0 and breakdown["rating_conflict"]
        assert first.verdict == "neutral" and first.reward_breakdown["rating_conflict"]
        assert contribution(first) == ("", False)
        for emoji in ("128077", "128078"):
            revised = score_reactions(first, compute_emoji_score([{"reactor_id": "a", "emoji_id": emoji}]))
            assert revised.reward == 0 and revised.reward_breakdown["judge_input"] == judge


def test_contradiction_isolated_until_rating_and_reconciled_once(rt):
    policy = lesson(rt, "general")
    pending = case(rt, window_status="pending", signal_type="", verdict="", reward=0,
                   replied_at=time.time()-500, injected_lesson_ids=[policy.id])

    async def fake_chat(*args, **kwargs):
        return json.dumps(dict(evaluations=[dict(feedback_id=pending.id, verdict="negative",
                                                 signal_type="explicit_positive", confidence=.8)]))
    rt.handle.hub.llm.bind_chat(fake_chat)
    result = asyncio.run(rt.feedback_eval.evaluate_matured_batch(ROOM, force_all=True))
    assert result["evaluated"] == 1
    fb = rt.store.feedback
    saved = fb.get_feedback(pending.id)
    assert saved.reward == 0 and saved.reward_breakdown["original_signal"] == "explicit_positive"
    assert request(rt, "feedback/queue", umo=ROOM)["items"][0]["rating_conflict"]
    assert not select_batch(rt.store, ROOM, "p", 1).content
    assert not injection(rt, "a")[1]
    assert fb.get_lesson(policy.id).outcome_pos == fb.get_lesson(policy.id).outcome_neg == 0
    fb.manual_override(saved.id, human_rewrite="示范不等于评级")
    for fmt in ("dpo", "rl_trajectory", "decision_timing", "kto", "sft"):
        assert not rt.feedback_export.export_dataset(fmt=fmt, reviewed_only=False, min_confidence=0)["count"]
    for _ in range(2):
        fb.manual_override(saved.id, human_verdict="negative", manual_layer="content")
        rt.store.close()
        rt.store.init()
        assert fb.get_lesson(policy.id).outcome_neg == 1
    assert select_batch(rt.store, ROOM, "p", 1).content[0].effective_verdict == "negative"
    data = json.loads(rt.feedback_export.export_dataset(fmt="kto")["jsonl"])
    assert data["reward"] == -1 and not data["label"] and data["meta"]["signal_type"] == "explicit_negative"
    fb.manual_override(saved.id, human_verdict="positive")
    assert fb.get_lesson(policy.id).outcome_pos == 1 and fb.get_lesson(policy.id).outcome_neg == 0
    fb.manual_override(saved.id, human_verdict="")
    assert fb.get_lesson(policy.id).outcome_pos == 0 and not fb.query_rl_records(min_confidence=0)
    assert fb.get_feedback(saved.id).reward_breakdown["rating_conflict"]


def test_legacy_inverted_reward_and_neutral_emoji(rt):
    invalid = case(rt, verdict="negative")
    case(rt, signal_type="natural_closure", verdict="neutral", reward=.1, human_rewrite="示范")
    case(rt, verdict="positive", reward=-.1)
    bad = lesson(rt, "old", invalid.id)
    assert not rt.store.feedback.query_rl_records(min_confidence=0)
    assert injection(rt, "a")[1:] == ([], [])
    assert health(rt, bad)["reason"] == "rating_conflict"
    neutral = UtteranceFeedback(umo=ROOM, verdict="neutral", signal_type="natural_closure", window_status="evaluated")
    scored = score_reactions(neutral, compute_emoji_score([{"emoji_id": "128077", "reactor_id": "a"}]))
    assert scored.emoji_reaction_bonus > 0 and scored.reward == 0 and scored.verdict == "neutral"


@pytest.mark.parametrize("bucket", ["group_lessons", "persona_global_lessons"])
def test_ten_repeats_and_subset_do_not_become_a_group_preference(rt, bucket):
    sources = [case(rt, replied_at=1000+i*3600) for i in range(10)]
    case(rt, "b", replied_at=90000)
    ids = [c.id for c in sources]

    async def chat(*args, **kwargs):
        return json.dumps({bucket: [dict(lesson_key="short", guidance="说重点", source_feedback_ids=ids)]})
    rt.handle.hub.llm.bind_chat(chat)
    out = asyncio.run(rt.feedback_distill.distill_lessons(ROOM, force=True))
    assert out["group_lessons"] == 1 and out["global_lessons"] == 0
    saved, = rt.store.feedback.list_active_lessons(ROOM, member_id="a")
    assert saved.member_id == "a" and saved.source_feedback_ids == ids
    assert saved.id in injection(rt, "a")[2] and not injection(rt, "b")[2]
    assert not injection(rt, "")[2] and not injection(rt, "a", OTHER)[2]
    assert not set(ids).intersection(injection(rt, "b")[1])
    assert not injection(rt, "a", persona="other")[2]


def test_old_lessons_and_derivatives_use_live_recipient_guard(rt):
    a = case(rt, pinned=True)
    old = lesson(rt, "single", a.id)
    child = case(rt, "b", injected_lesson_ids=[old.id], reply_text="不能跨人复用")
    assert injection(rt, "b") == ("", [], [])
    assert injection(rt, "a")[2] == [old.id]
    assert child.id not in [r.id for r in rt.store.feedback.query_rl_records()]
    row = health(rt, old)
    assert row["source_members"] == 1 and row["restricted"] and row["audience"] == "sole_source"
    for wrong in ({"confirm": False}, {"umo": OTHER}, {"persona_id": "q"}, {"revision": 8}):
        with pytest.raises(ValueError):
            action(rt, row, "promote", **wrong)
    approved = action(rt, row, "promote")
    assert approved["audience"] == "universal" and old.id in injection(rt)[2]
    assert not injection(rt, room=OTHER)[2]
    with pytest.raises(ValueError):
        action(rt, row, "quarantine")
    action(rt, approved, "revoke")
    assert not injection(rt)[2]
    action(rt, health(rt, old), "promote")
    rt.store.feedback.update_lesson(old.id, guidance="改写后的建议")
    assert not injection(rt)[2]
    rt.store.feedback.rollback_lesson(old.id, target_revision=1)
    assert not injection(rt)[2]


def test_multiple_members_need_independent_times_and_actual_review(rt):
    a, b = case(rt), case(rt, "b", replied_at=1100)
    narrow = lesson(rt, "close", a.id, b.id)
    assert not injection(rt, "c")[2] and health(rt, narrow)["reason"] == "insufficient_support"
    c = case(rt, "b", replied_at=5000, verdict="negative", signal_type="explicit_negative", reward=-.8)
    review = rt.store.enqueue_review(ReviewItem(umo=ROOM, persona_id="p", domain="learning", kind="expression_lesson",
        title="复核", payload=dict(lesson_key="wide", guidance="说重点", source_feedback_ids=[a.id, c.id])))
    approved = rt.feedback_distill.apply_review(review)
    wide = rt.store.feedback.get_lesson(approved["lesson"]["id"])
    assert injection(rt, "c")[2] == [wide.id]
    assert health(rt, wide)["negative"] == health(rt, wide)["positive"] == 1
    rt.store.feedback.update_lesson(wide.id, guidance="人工修正")
    with pytest.raises(ValueError):
        rt.feedback_distill.rollback_review(rt.store.get_review(review.id))


def test_private_chain_is_read_only_redacted_and_remains_blocked_on_release(rt):
    raw = case(rt, umo=DM, reply_text="私密原文")
    old = lesson(rt, "私密键", raw.id, scope_type="persona_global", umo="", guidance="私密正文")
    child = case(rt, injected_lesson_ids=[old.id], reply_text="私密派生")
    derived = lesson(rt, "derived", child.id, guidance="私密二次")
    clean = case(rt, reply_text="正常同群")
    good = lesson(rt, "clean", clean.id)
    before = rt.store.fetchone("SELECT total_changes() AS n")
    assert health(rt, old)["source_reason"] == "private_source"
    assert health(rt, derived)["depth"] > 1 and not health(rt, derived)["injectable"]
    for path in ("feedback/lessons", "feedback/cases", "feedback/queue", "feedback/health"):
        assert "私密" not in str(request(rt, path, umo=ROOM))
    with pytest.raises(ValueError):
        request(rt, "feedback/lessons/revisions", lesson_id=old.id)
    assert rt.store.fetchone("SELECT total_changes() AS n") == before
    assert injection(rt, "a")[2] == [good.id]
    isolated = action(rt, health(rt, old), "quarantine")
    assert isolated["quarantined"] and health(rt, old, isolated=True)["id"] == old.id
    assert not action(rt, isolated, "release")["injectable"]
    assert rt.store.feedback.get_lesson(old.id) == old
    assert not rt.store.feedback.get_feedback(child.id).distilled
    for anon in (True, False):
        data = rt.feedback_export.export_dataset(umo=ROOM, fmt="rl_trajectory", reviewed_only=False, anonymize=anon)
        assert data["count"] == 1 and "私密" not in data["jsonl"]
    paused = action(rt, health(rt, good), "quarantine")
    rt.store.close()
    rt.store.init()
    assert not injection(rt, "a")[2]
    rt.store.feedback.update_lesson(good.id, status="disabled")
    assert not action(rt, paused, "release")["injectable"]
    assert rt.store.feedback.get_lesson(good.id).status == "disabled"
