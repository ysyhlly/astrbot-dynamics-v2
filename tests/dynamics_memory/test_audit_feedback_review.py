"""L02/M16. Exercise both editing paths, the live decision reducer and the default exporter."""

import asyncio
import json

import pytest

from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services.room_rhythm import RoomBudgetTracker
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, UtteranceFeedback
from dynamics_memory.services.decision_context import compute_recent_timing_stats
from dynamics_memory.services.feedback_utils import classify_feedback_layer, is_timing_miss

ROOM = "qq:GroupMessage:885"
P = "anan"
FORMATS = ("dpo", "kto", "sft", "decision_timing")
FIELDS = ("rl_dpo_ready", "rl_kto_ready", "rl_sft_ready", "rl_decision_ready")


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def seed(rt, **kw):
    defaults = dict(umo=ROOM, persona_id=P, window_status="evaluated", verdict="neutral",
                    signal_type="natural_closure", confidence=.63, reward=0, trigger_text="在吗", reply_text="在呀")
    return rt.store.feedback.create_pending_utterance(UtteranceFeedback(**{**defaults, **kw}))


def request(rt, path, **data):
    if path == "stats":
        method, args = "GET", {"params": data}
    else:
        method, args = "POST", {"body": data}
    return asyncio.run(rt.handle.hub.panel.dispatch(method, f"{API_PREFIX}/feedback/{path}", **args))


def edit(rt, case, **data):
    return request(rt, "cases/override", feedback_id=case.id, **data)["item"]


def assert_counts(rt, expected):
    scope = {"umo": ROOM, "persona_id": P}
    stats = request(rt, "stats", **scope)
    exports = [request(rt, "export", format=fmt, **scope) for fmt in FORMATS]
    assert tuple(r["count"] for r in exports) == expected
    assert tuple(stats[k] for k in FIELDS) == expected
    return stats


def decision(rt):
    signal = compute_recent_timing_stats(rt.store, ROOM, persona_id=P)
    join, _, _ = RoomBudgetTracker().compute_homeostatic_adjustment(ROOM, timing_miss_rate=signal["timing_miss_rate"])
    return signal["timing_miss_rate"], join


def reload(rt):
    rt.store.close()
    rt.store.init()


def test_silence_then_ordinary_positive_and_restore_updates_decision_and_exports(rt):
    case = seed(rt)
    original = decision(rt)
    timing = edit(rt, case, manual_layer="timing", human_verdict="negative", human_rewrite="", rl_excluded=False)
    assert timing["reward"] == -1 and decision(rt)[0] == 1 and decision(rt)[1] > original[1]
    assert assert_counts(rt, (0, 0, 0, 1))["timing_miss"] == 1
    # A note, pin or exclusion alone is not a change in rating.
    edit(rt, case, pinned=True, human_note="保留时机分类")
    assert decision(rt)[0] == 1
    positive = edit(rt, case, human_verdict="positive", human_rewrite="", human_note="重新核实")
    reload(rt)
    assert positive["reward"] == 1 and not positive["reward_breakdown"].get("manual_layer")
    assert decision(rt) == original
    assert assert_counts(rt, (0, 1, 1, 0))["timing_miss_rate"] == 0
    edit(rt, case, manual_layer="timing", human_verdict="negative", rl_excluded=False)
    restored = edit(rt, case, human_verdict="")
    reload(rt)
    assert not restored["human_verified"] and not restored["reward_breakdown"].get("manual_layer")
    assert restored["confidence"] == case.confidence and restored["reward"] == 0
    assert decision(rt) == original and assert_counts(rt, (0, 0, 0, 0))["timing_miss"] == 0


def test_content_review_demo_only_disable_and_visibility_use_the_same_source_checks(rt):
    ev = rt.store.add_evidence(EvidenceTurn(umo=ROOM, persona_id=P, sender_id="a", text="在吗"))
    case = seed(rt, verdict="negative", signal_type="explicit_negative", tags=["不应插话"], evidence_ids=[ev.id])
    edit(rt, case, manual_layer="content", human_verdict="negative", human_rewrite="今天有空", rl_excluded=False)
    assert decision(rt)[0] == 0
    assert assert_counts(rt, (1, 1, 1, 0))["timing_miss"] == 0
    edit(rt, case, status="disabled")
    assert assert_counts(rt, (0, 0, 0, 0))["total"] == 1
    edit(rt, case, status="active")
    rt.chronicle_store.hide_target(ROOM, "member", "a")
    assert_counts(rt, (0, 0, 0, 0))
    assert compute_recent_timing_stats(rt.store, ROOM, persona_id=P)["evaluated_count"] == 0
    rt.chronicle_store.unhide_target(ROOM, "member", "a")
    assert_counts(rt, (1, 1, 1, 0))
    edit(rt, case, rl_excluded=True)
    demo = seed(rt, suggested_rewrite="不用的自动示范", confidence=.1)
    edit(rt, demo, human_rewrite="嗯，怎么了")
    assert_counts(rt, (1, 0, 1, 0))


def test_invalid_source_json_does_not_block_reviewed_export_or_decision(rt):
    broken = seed(rt)
    edit(rt, broken, manual_layer="timing", human_verdict="negative")
    rt.store.execute("UPDATE utterance_feedback SET evidence_ids_json='[null]' WHERE id=?", (broken.id,))
    edit(rt, seed(rt), human_verdict="positive")
    assert assert_counts(rt, (0, 1, 1, 0))["eligible_evaluated"] == 1
    assert decision(rt) == (0, 0)


def test_conflicting_timing_and_positive_rating_fail_atomically(rt):
    case = seed(rt)
    with pytest.raises(ValueError):
        edit(rt, case, human_verdict="positive", manual_layer="timing", human_rewrite="保留")
    assert rt.store.feedback.get_feedback(case.id) == case
    edit(rt, case, human_verdict="negative", manual_layer="timing", selected=["候选"])
    assert decision(rt)[0] == 1
    edit(rt, case, human_verdict="negative", human_note="补充备注")
    assert decision(rt)[0] == 1
    edit(rt, case, human_verdict="", human_rewrite="更好的内容")
    assert decision(rt)[0] == 0
    assert_counts(rt, (1, 0, 1, 0))


def test_stats_count_default_reviewed_anonymized_unique_samples_only(rt):
    seed(rt, verdict="negative", signal_type="explicit_negative", suggested_rewrite="普通建议")
    seed(rt, verdict="positive", signal_type="explicit_positive", reply_text="自动正向")
    for _ in range(2):
        edit(rt, seed(rt), human_verdict="negative", human_rewrite="正在听")
    edit(rt, seed(rt, reply_text="手机 13800000001"), human_verdict="negative", human_rewrite="手机 13800000002")
    for overrides in ({"trigger_text": ""}, {"user_prompt": "[Recent Conversation] 缺当前发言"},
                      {"reply_text": "[图片]"}, {"injected_lesson_ids": [999]}, {"is_private": True}):
        edit(rt, seed(rt, **overrides), human_verdict="negative", human_rewrite="你说")
    stats = assert_counts(rt, (1, 2, 2, 0))
    assert stats["total"] == stats["evaluated"] == 10


@pytest.mark.parametrize("human_verdict", ["positive", "neutral", ""])
def test_historic_stale_timing_label_cannot_override_effective_verdict(rt, human_verdict):
    case = seed(rt, verdict="positive", signal_type="explicit_positive", human_verdict=human_verdict,
                human_verified=bool(human_verdict), reward_breakdown={"manual_layer": "timing"})
    assert not is_timing_miss(case)
    assert classify_feedback_layer(case) == (human_verdict or "positive")
    assert decision(rt) == (0, 0)
    assert_counts(rt, (0, 1, 1, 0) if human_verdict == "positive" else (0, 0, 0, 0))


def test_restore_real_auto_timing_and_custom_reward_after_content_override(rt):
    case = seed(rt, verdict="negative", signal_type="topic_shift", is_cold_room=True, reward=-.2942)
    assert decision(rt)[0] == 1
    edit(rt, case, human_verdict="positive", manual_layer="content")
    assert decision(rt)[0] == 0
    restored = edit(rt, case, human_verdict="")
    assert restored["reward"] == case.reward and restored["is_cold_room"]
    assert decision(rt)[0] == 1
    assert assert_counts(rt, (0, 0, 0, 0))["timing_miss_rate"] == 1


def test_undo_pending_manual_rating_reopens_window_without_losing_demo(rt):
    case = seed(rt, window_status="pending", signal_type="", verdict="", confidence=0)
    edit(rt, case, human_verdict="negative", manual_layer="timing")
    assert not rt.store.feedback.find_matured_pending(ROOM, force_all=True)
    undo = edit(rt, case, human_verdict="", human_rewrite="保留")
    assert undo["window_status"] == "pending" and undo["human_verified"]
    assert rt.store.feedback.find_matured_pending(ROOM, force_all=True)[0]["feedback"].id == case.id
    assert decision(rt) == (0, 0)


def test_persona_visibility_and_hidden_records_do_not_dilute_timing_rate(rt):
    case = seed(rt)
    edit(rt, case, manual_layer="timing", human_verdict="negative", rl_excluded=True)
    for _ in range(23):
        seed(rt, target_member_id="hidden")
    rt.chronicle_store.hide_target(ROOM, "member", "hidden")
    seed(rt, persona_id="other")
    stats = assert_counts(rt, (0, 0, 0, 0))
    assert stats["total"] == 24 and stats["timing_miss_rate"] == 1
    assert decision(rt)[0] == 1
    assert compute_recent_timing_stats(rt.store, ROOM, persona_id="other")["timing_miss_count"] == 0
    # The classifier must also be correct when read from a stored pre-fix row.
    rt.store.execute("UPDATE utterance_feedback SET human_verdict='',reward_breakdown_json=? WHERE id=?",
                     (json.dumps({"manual_layer": "timing"}), case.id))
    assert decision(rt)[0] == 0


def test_panel_default_scan_cap_precedes_review_and_source_filtering(rt):
    # Cheap, compact rows keep the boundary test independent of FTS indexing throughput.
    with rt.store.transaction() as conn:
        conn.execute("""WITH digits(n) AS (VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9))
            INSERT INTO utterance_feedback(umo, persona_id, reply_text, replied_at, window_status,
                status, confidence, created_at, updated_at)
            SELECT ?, ?, 'old', 1, 'evaluated', 'disabled', .8, 1, 1
            FROM digits a, digits b, digits c, digits d LIMIT 5000""", (ROOM, P))
    case = seed(rt)
    edit(rt, case, human_verdict="positive")
    assert assert_counts(rt, (0, 0, 0, 0))["eligible_evaluated"] == 1
    rt.store.execute("UPDATE utterance_feedback SET rl_excluded=1 WHERE id=1")
    assert assert_counts(rt, (0, 1, 1, 0))["total"] == 5001
