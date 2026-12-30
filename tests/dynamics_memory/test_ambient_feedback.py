"""Ordinary ambient follow-ups must belong to the original delivered turn."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplySentEvent, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, UtteranceFeedback
from dynamics_memory.services.decision_context import DecisionContextService, compute_recent_timing_stats
from dynamics_memory.store import UnifiedMemoryStore

ROOM = "qq:GroupMessage:42"
PERSONA = "p"
NOW = 1_800_000_000.0
EMPTY = {"samples": 0, "misses": 0, "engaged": 0, "age_seconds": 0.0}


@pytest.fixture
def store():
    db = UnifiedMemoryStore(":memory:")
    try:
        yield db
    finally:
        db.close()


def seed(store, serial=1, *, room=ROOM, persona=PERSONA, age=120, flags=None, kind="exact", anchor=None,
         text="下次一起去看吗？", reaction_persona=None, **changes):
    stamp = NOW - age
    bot = f"b_{serial}"
    platform = f"platform_{serial}"
    trigger = f"trigger_{serial}"
    meta = dict(is_direct=False, is_ongoing=False, is_private=False, trigger_sender_id="a", bot_msg_id=bot,
                trigger_msg_id=trigger, platform_msg_ids=[platform])
    meta.update(flags or {})
    original = store.add_evidence(EvidenceTurn(room, "a", "好看的电影", group_id="42", persona_id=persona,
                                              timestamp=stamp-1, message_id=trigger))
    sent = store.add_evidence(EvidenceTurn(room, "bot", "这一部我也喜欢", role="assistant", group_id="42",
                                          persona_id=persona, timestamp=stamp, metadata=meta))
    ids = [original.id, sent.id]
    window = []
    if kind:
        recipient = {"kind": kind, "message_id": anchor or (platform if kind == "exact" else bot)}
        reply = store.add_evidence(EvidenceTurn(
            room, "a", text, group_id="42", timestamp=stamp+1,
            persona_id=persona if reaction_persona is None else reaction_persona,
            metadata={"feedback_target": recipient, "reply_to_id": platform if kind == "exact" else ""},
        ))
        window.append(dict(evidence_id=reply.id, attribution=kind, sender_id="a", text=text))
        ids.append(reply.id)
    data = dict(umo=room, persona_id=persona, group_id="42", bot_msg_id=bot, platform_msg_ids=[platform],
                bot_evidence_id=sent.id, target_member_id="a", trigger_msg_id=trigger, replied_at=stamp,
                window_status="evaluated", window_closed_at=stamp+2, reply_text=sent.text, reaction_window=window,
                evidence_ids=ids, verdict="positive", signal_type="continued_engagement", confidence=0.9)
    data.update(changes)
    return store.feedback.create_pending_utterance(UtteranceFeedback(**data))


def read(store, persona=PERSONA, room=ROOM, **config):
    service = DecisionContextService(store, config)
    signals = service.build_signals(room, persona_id=persona, now=NOW)
    ctx = SimpleNamespace(extra={}, context_blocks={})
    result = service.apply_to_decision_input(ctx, signals)
    assert "ambient_feedback" not in result.context_blocks
    return result.extra["ambient_feedback"]


def test_ordinary_samples_conserve_neutral_observations_and_legacy_contract(store):
    seed(store, 1, age=50)
    seed(store, 2, kind="target")
    seed(store, 3, verdict="neutral", signal_type="natural_closure", text="好，明天再说")
    seed(store, 4, verdict="negative", signal_type="explicit_negative", tags=["误插话"])
    seed(store, 5, verdict="negative", signal_type="explicit_correction", tags=["事实错误"])
    seed(store, 6, kind=None, human_verified=True, human_verdict="negative", reward_breakdown={"manual_layer": "timing"})
    seed(store, 7, age=10, verdict="negative", signal_type="cold_room_ignored", is_cold_room=True)
    assert read(store) == {"samples": 6, "misses": 2, "engaged": 2, "age_seconds": 50.0}
    assert read(store, feedback_learning_enabled=False) == EMPTY
    prior = compute_recent_timing_stats(store, ROOM, persona_id=PERSONA, now=NOW)
    assert prior["evaluated_count"] == 7 and prior["timing_miss_count"] == 3
    assert "ambient_feedback" not in prior


@pytest.mark.parametrize("learning", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_feedback_off_omits_history_without_disabling_familiarity(store, learning, legacy):
    seed(store, verdict="negative", signal_type="cold_room_ignored", is_cold_room=True)
    config = {"learning_enabled": learning, "feedback_learning_enabled": True}
    service = DecisionContextService(store, config)
    ctx = SimpleNamespace(extra=None if legacy else {}, context_blocks={"world_state": "awake"})
    active = service.build_signals(ROOM, user_id="a", persona_id=PERSONA, now=NOW)
    service.apply_to_decision_input(ctx, active)
    target = ctx.context_blocks if legacy else ctx.extra
    assert target["timing_miss_rate"] == 1 and "100%" in ctx.context_blocks["memory_signals"]

    config["feedback_learning_enabled"] = False
    sql = []
    store._ensure().set_trace_callback(sql.append)
    disabled = service.build_signals(ROOM, user_id="a", persona_id=PERSONA, now=NOW)
    assert not any("utterance_feedback" in statement for statement in sql)
    assert disabled["ambient_feedback"] == EMPTY
    assert not {"timing_miss_rate", "timing_miss_count", "cold_room_rate", "evaluated_count"}.intersection(disabled)
    # A result from a worker started before the switch must also be ignored.
    for signals in (active, disabled):
        service.apply_to_decision_input(ctx, signals)
        assert not {"timing_miss_rate", "timing_miss_count", "cold_room_rate"}.intersection(target)
        assert bool(target["familiarity"]["message_count"]) is learning
        assert ctx.context_blocks.get("memory_signals", "") == target["familiarity"]["summary"]
        assert ctx.context_blocks["world_state"] == "awake"
        if not legacy:
            assert target["ambient_feedback"] == EMPTY
    config["feedback_learning_enabled"] = True
    assert service.build_signals(ROOM, persona_id=PERSONA, now=NOW)["timing_miss_count"] == 1


def test_group_learning_off_does_not_disable_feedback(store):
    seed(store)
    service = DecisionContextService(store, {"learning_enabled": False, "feedback_learning_enabled": True})
    signals = service.build_signals(ROOM, user_id="a", persona_id=PERSONA, now=NOW)
    assert signals["ambient_feedback"]["engaged"] == 1
    assert not signals["familiarity"]["summary"]


@pytest.mark.parametrize("options", [
    {"flags": {"is_direct": True}}, {"flags": {"is_ongoing": True}}, {"flags": {"is_private": True}},
    {"flags": {"is_ongoing": None}}, {"flags": {"autonomy": True}}, {"flags": {"proactive": True}},
    {"flags": {"no_learning": True}}, {"flags": {"bot_msg_id": "wrong"}}, {"flags": {"peek_mode": True}},
    {"flags": {"platform_msg_ids": None}}, {"flags": {"platform_msg_ids": ["other"]}},
    {"flags": {"trigger_sender_id": "other"}}, {"flags": {"trigger_msg_id": "wrong"}},
    {"persona": ""}, {"persona": "other"}, {"room": "qq:GroupMessage:41"}, {"group_id": "41"},
    {"reaction_persona": ""}, {"is_direct": True}, {"is_ongoing": True}, {"is_private": True},
    {"age": 7*86400+1}, {"age": -120}, {"window_closed_at": NOW+1}, {"rl_excluded": True},
    {"window_status": "pending"}, {"status": "disabled"}, {"reward_breakdown": {"insufficient": True}},
    {"kind": None}, {"kind": "background"}, {"kind": "direct"}, {"anchor": "other"}, {"text": "嗯"},
    {"kind": None, "human_verdict": "positive", "human_verified": True},
    {"kind": None, "human_verdict": "negative", "reward_breakdown": {"manual_layer": "timing"}},
    {"verdict": "negative", "signal_type": "topic_shift"}, {"confidence": .2},
    {"verdict": "negative", "signal_type": "explicit_negative", "tags": ["误插话"], "kind": None},
])
def test_uncertain_or_wrong_scope_is_empty(store, options):
    seed(store, **options)
    assert read(store) == EMPTY


def test_no_cross_room_or_wildcard_persona_and_recheck_changed_evidence(store):
    case = seed(store)
    assert read(store)["samples"] == 1
    assert read(store, persona="") == EMPTY
    private = "qq:FriendMessage:42"
    seed(store, 2, room=private)
    assert read(store, room=private) == EMPTY
    store.update_evidence(case.evidence_ids[-1], text="更正")
    assert read(store) == EMPTY
    store.update_evidence(case.evidence_ids[-1], text="下次一起去看吗？")
    assert read(store) == EMPTY


def test_existing_window_is_not_rescanned_and_extra_queries_are_batched(store):
    for serial in range(30):
        seed(store, serial, age=60+serial)
    sql = []
    store._ensure().set_trace_callback(sql.append)
    assert read(store) == {"samples": 20, "misses": 0, "engaged": 20, "age_seconds": 60.0}
    assert sum("SELECT * FROM utterance_feedback WHERE" in q for q in sql) == 1
    assert sum("SELECT * FROM evidence WHERE" in q for q in sql) == 1
    assert all("id IN (" in q for q in sql if "SELECT * FROM evidence WHERE" in q)


def test_one_delivery_counts_once_and_manual_content_never_becomes_a_timing_miss(store):
    row = seed(store, verdict="negative", signal_type="cold_room_ignored", tags=["误插话"],
               human_verdict="negative", human_verified=True, reward_breakdown={"manual_layer": "content"})
    store.feedback.create_pending_utterance(row)
    assert read(store) == {"samples": 1, "misses": 0, "engaged": 0, "age_seconds": 120.0}
    assert compute_recent_timing_stats(store, ROOM, persona_id=PERSONA, now=NOW)["evaluated_count"] == 2


def test_middleware_uses_real_delivery_and_window_attribution(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    rt = plugin.runtime
    now = time.time()
    try:
        event = TurnEvent(umo=ROOM, group_id="42", sender_id="a", sender_name="A", text="好看的电影",
                          persona_id=PERSONA, timestamp=now-402, message_id="in")
        asyncio.run(rt._on_turn_ingested(event))
        delivered = ReplySentEvent(ROOM, "42", "这一部我也喜欢", persona_id=PERSONA, timestamp=now-400, metadata={
            "is_private": False, "is_direct": False, "is_ongoing": False, "bot_msg_id": "b_1",
            "platform_msg_ids": ["p1", "p2"], "trigger_msg_id": "in", "trigger_sender_id": "a",
        })
        asyncio.run(rt._on_reply_sent(delivered))
        later = TurnEvent(umo=ROOM, group_id="42", sender_id="a", sender_name="A", text="下次一起去看吗？",
                          persona_id=PERSONA, timestamp=now-390, message_id="out", metadata={
                              "feedback_target": {"kind": "exact", "message_id": "p2"}, "reply_to_id": "p2",
                          })
        asyncio.run(rt._on_turn_ingested(later))
        row, = rt.store.feedback.find_matured_pending(ROOM, persona_id=PERSONA, now=now)
        assert row["followups"][0]["attribution"] == "exact"
        rt.store.feedback.save_evaluation(
            row["feedback"].id, verdict="positive", signal_type="continued_engagement", is_cold_room=False,
            confidence=.9, reward=.5, reward_breakdown={}, tags=[], diagnosis="", suggested_rewrite="", eval_model="test",
            followup_count=1, reaction_summary="", reaction_window=row["followups"],
            evidence_ids=[row["followups"][0]["evidence_id"]], window_closed_at=now,
        )
        ctx = SimpleNamespace(umo=ROOM, group_id="42", persona_id=PERSONA, user_id="a", extra={}, context_blocks={})
        asyncio.run(rt._before_decision_context(ctx))
        assert ctx.extra["ambient_feedback"]["engaged"] == 1
        rt.chronicle_store.hide_target(ROOM, "member", "a")
        asyncio.run(rt._before_decision_context(ctx))
        assert ctx.extra["ambient_feedback"] == EMPTY
    finally:
        plugin.dispose()
