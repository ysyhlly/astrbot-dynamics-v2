"""Historical snapshots and replay must remain independent of live provider and routing state."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import (
    CoreConfig,
    DecisionInput,
    GroupChatMode,
    ParticipationDecision,
    RoomTelemetrics,
    RoutingResult,
)
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services import CoreDialogueScheduler, decision_replay
from chat_dynamics.services.admin_ops import save_group_profile
from chat_dynamics.services.decision_codec import directed_elsewhere
from chat_dynamics.services.decision_replay import capture_decision_snapshot, run_turn_replay
from chat_dynamics.services.jev_adapter import CURRENT_DECISION_UMO, bind_host_jev_evaluator
from chat_dynamics.store import CoreSessionStore

ROOM = "local:GroupMessage:42"
BOT = "9001"
TEXT = "你说的那家店还开着吗？"


@pytest.fixture
def scheduler(tmp_path):
    store = CoreSessionStore(tmp_path / "session.db")
    store.init()
    hub = DynamicsHub()
    handle = hub.register_extension("chat_dynamics", "2")
    scheduler = CoreDialogueScheduler(
        handle=handle, store=store,
        config=CoreConfig(takeover_all=True, bot_names=["安安"], decision_provider="A"),
    )
    scheduler._get_or_create_session(ROOM, group_id="42", bot_id=BOT, persona_id="p")
    try:
        yield scheduler
    finally:
        asyncio.run(scheduler.close())
        handle.dispose()
        store.close()


def record(scheduler, *, mentions=("a",), author="b", legacy=False, text=TEXT, ongoing=False, at_all=False,
           rhythm=None, speakers=None):
    ids = mentions or ((author,) if author else (BOT,) if ongoing else ())
    route = RoutingResult(
        topic_id="t", topic_confidence=0.93, addressee_ids=ids,
        addressee_confidence=1.0 if mentions else 0.95 if author else 0.68 if ongoing else 0,
        explicit_mention=BOT in mentions, explicit_reply_to_bot=author == BOT and (not mentions or BOT in mentions),
        bot_is_addressee=BOT in ids, ongoing_bot_thread=ongoing,
        reason="rule_explicit_mention" if mentions else "rule_explicit_quote" if author else "rule_ambient",
        trace={"at_all": True} if at_all else {},
    )
    meta = {"mentioned_ids": list(mentions), "at_all": at_all}
    if speakers:
        meta["speaker_ids"] = speakers
    if author:
        meta.update(reply_to_id="quoted", reply_to_sender_id=author, reply_to_text="原文", reply_to_sender_name="原作者")
    if legacy:
        meta.pop("at_all")
        return scheduler.store.record_decision_snapshot(
            umo=ROOM, user_id="u", sender_name="甲", msg_id="m", trigger_text=text, **meta,
            explicit_mention=route.explicit_mention, explicit_reply_to_bot=route.explicit_reply_to_bot,
        )
    inp = DecisionInput(
        umo=ROOM, group_id="42", user_id="u", sender_name="甲", text=text, msg_id="m", persona_id="p",
        vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(), routing=route,
        explicit_mention=route.explicit_mention, explicit_reply_to_bot=route.explicit_reply_to_bot,
        ongoing_bot_thread=ongoing, metadata=meta,
        context_blocks={"rhythm_state": rhythm} if rhythm is not None else {},
    )
    decision = ParticipationDecision(False, "ignore", "observing", "brief", "other_recipient", 1, 0, "m", "test")
    return capture_decision_snapshot(scheduler, inp, decision, force=True)


def replay(scheduler, did, **kwargs):
    return asyncio.run(run_turn_replay(scheduler, {"decision_id": did, **kwargs}))


@pytest.fixture
def seen(monkeypatch):
    """Observe reconstructed inputs even when an explicit recipient preempts the decider slot."""
    inputs = []
    original = decision_replay.peer_decision

    def observe(inp):
        inputs.append(deepcopy(inp))
        return original(inp)

    monkeypatch.setattr(decision_replay, "peer_decision", observe)
    return inputs


@pytest.mark.parametrize("author", ["b", "", BOT])
@pytest.mark.parametrize("override", [
    {"override_reply_to_text": "原文"}, {"override_reply_to_text": "改过的原文"},
    {"override_reply_to_sender_name": "新昵称"}, {"override_explicit_mention": False},
    {"override_explicit_reply_to_bot": False},
    {"draft_config": {"name_reply_threshold": 95}}, {"override_vibe_mode": "fast_banter"},
])
def test_l10_non_target_edits_keep_the_exact_stored_route(scheduler, author, override):
    did = record(scheduler, author=author)
    before = scheduler.store.get_decision_snapshot(did)
    rep = replay(scheduler, did, **override)
    assert rep["current"]["routing"] == rep["draft"]["routing"] == before["decision_json"]["routing"]
    assert rep["draft"]["routing"]["addressee_ids"] == ["a"] and not rep["draft"]["decision"]["should_reply"]
    assert rep["draft"]["decision"]["reason"] == "other_recipient"
    assert scheduler.store.get_decision_snapshot(did) == before


@pytest.mark.parametrize("legacy", [True, False])
def test_l10_replacing_or_clearing_quote_never_erases_a_real_mention(scheduler, legacy):
    did = record(scheduler, legacy=legacy)
    for author in ("c", "", BOT):
        result = replay(scheduler, did, override_reply_to_sender_id=author)
        for side in ("current", "draft"):
            route = result[side]["routing"]
            assert route["addressee_ids"] == ["a"]
            assert route["reason"] == "rule_explicit_mention"
            assert not route["explicit_reply_to_bot"] and not route["bot_is_addressee"]
            assert not route["ongoing_bot_thread"] and not result[side]["decision"]["should_reply"]


@pytest.mark.parametrize(("mentions", "author", "flag", "expected", "reply_bot"), [
    (("a",), "b", True, ["a", BOT], False),
    (("a", BOT), "b", False, ["a"], False),
    ((BOT,), "b", False, ["b"], False),
    ((BOT,), BOT, False, [BOT], True),
    ((BOT,), "", False, [], False),
    (("a",), BOT, True, ["a", BOT], True),
])
def test_l10_bot_toggle_updates_route_and_middleware_metadata_after_eviction(
    scheduler, seen, mentions, author, flag, expected, reply_bot,
):
    did = record(scheduler, mentions=mentions, author=author)
    scheduler._sessions.clear()
    rep = replay(scheduler, did, override_explicit_mention=flag)
    cur, draft = seen
    assert cur.metadata["mentioned_ids"] == list(mentions)
    assert draft.metadata["mentioned_ids"] == ([*mentions, BOT] if flag else [uid for uid in mentions if uid != BOT])
    assert draft.metadata["reply_to_sender_id"] == author
    assert draft.explicit_mention is draft.routing.explicit_mention is flag
    assert draft.explicit_reply_to_bot is draft.routing.explicit_reply_to_bot is reply_bot
    assert rep["draft"]["routing"]["addressee_ids"] == expected
    assert draft.routing.bot_is_addressee is (flag or reply_bot)
    assert not draft.ongoing_bot_thread and not draft.routing.ongoing_bot_thread


def test_l10_rebuilt_quote_has_no_stale_id_name_or_continuity(scheduler, seen):
    did = record(scheduler, mentions=(), author=BOT)
    replay(scheduler, did, override_reply_to_sender_id="other")
    cur, draft = seen
    assert cur.metadata["reply_to_id"] == "quoted" and cur.explicit_reply_to_bot
    assert draft.metadata["reply_to_sender_id"] == draft.metadata["reply_sender_id"] == "other"
    assert not draft.metadata.get("reply_to_id") and not draft.metadata.get("reply_sender_name")
    assert not draft.explicit_reply_to_bot and draft.routing.addressee_ids == ("other",)
    replay(scheduler, did, override_explicit_reply_to_bot=False)
    assert not seen[-1].routing.addressee_ids
    assert not any(v for k, v in seen[-1].metadata.items() if k.startswith("reply_"))
    did = record(scheduler, mentions=(), author="", ongoing=True)
    replay(scheduler, did, override_reply_to_text="")
    assert seen[-1].ongoing_bot_thread
    replay(scheduler, did, override_reply_to_sender_id="b")
    assert seen[-1].routing.addressee_ids == ("b",) and not seen[-1].ongoing_bot_thread


def test_l10_broadcast_survives_capture_and_mention_removal(scheduler, seen):
    did = record(scheduler, mentions=(BOT,), author="", at_all=True, text="安安，明天停电！")
    replay(scheduler, did, override_explicit_mention=False)
    assert all(inp.metadata.get("at_all") for inp in seen)
    assert not seen[-1].routing.bot_is_addressee and not seen[-1].vocative_mention


def bind_providers(scheduler):
    calls, usage = [], []

    def provider(pid):
        async def evaluate(*, state, questions):
            calls.append((pid, state, CURRENT_DECISION_UMO.get()))
            await asyncio.sleep(0)
            choices = dict(action="reply", state="casual", length="normal", reason="open_group_topic")
            return {
                "join": {"type": "noul", "noul": 0.92 if pid == "A" else 0.21},
                **{
                    k: dict(type="choice", choice=v, confidence=1.0,
                            probabilities={opt: float(opt == v) for opt in questions[k]["criteria"]})
                    for k, v in choices.items()
                },
            }

        return NS(id=pid, systemone_evaluate=evaluate)

    providers = {pid: provider(pid) for pid in ("A", "B", "C")}
    context = NS(
        get_provider_by_id=providers.get,
        provider_manager=NS(curr_decision_provider_inst=providers["A"], decision_provider_insts=list(providers.values())),
    )
    bind_host_jev_evaluator(context, scheduler.decider, lambda: scheduler.config, usage_recorder=usage.append)
    return calls, usage


@pytest.mark.parametrize("evicted", [False, True])
def test_l11_scope_overrides_and_draft_patch_do_not_touch_live_or_other_rooms(scheduler, evicted):
    calls, _ = bind_providers(scheduler)
    save_group_profile(scheduler, "42", debounce_seconds=4.25)
    save_group_profile(scheduler, "42", umo=ROOM, presence_knob="ghost", shadow_mode=True)
    did = record(scheduler, mentions=(), author="")
    if evicted:
        scheduler._sessions.clear()
    out = replay(scheduler, did, draft_config={"presence_knob": "sensible", "decision_provider": "B"})
    assert out["current"]["decision"]["backend"] == "builtin:ghost"
    assert out["draft"]["decision"]["backend"] == "builtin:jev"
    assert out["current"]["debounce_ms"] == out["draft"]["debounce_ms"] == 4250
    assert [pid for pid, _, _ in calls] == ["B"]
    direct = record(scheduler, mentions=(BOT,), author="")
    result = replay(scheduler, direct, draft_config={"shadow_mode": False})
    assert result["current"]["shadow_blocked"] and not result["current"]["timeline"]
    assert not result["draft"]["shadow_blocked"] and result["draft"]["timeline"]
    other = asyncio.run(run_turn_replay(scheduler, {"text": TEXT, "umo": "second:GroupMessage:42"}))
    assert other["current"]["decision"]["should_reply"] and not other["current"]["shadow_blocked"]
    assert scheduler.config.presence_knob == "sensible" and scheduler.config.decision_provider == "A"
    assert scheduler.get_group_profiles()[ROOM]["presence_knob"] == "ghost"


def test_l11_jev_providers_are_isolated_and_metered_even_for_concurrent_replays(scheduler):
    calls, usage = bind_providers(scheduler)
    did = record(scheduler, mentions=(), author="")
    original = scheduler.decider._jev_evaluator

    async def run():
        return await asyncio.gather(*(
            run_turn_replay(scheduler, {"decision_id": did, "draft_config": {"decision_provider": pid}})
            for pid in ("B", "C")
        ))

    outcomes = asyncio.run(run())
    assert sorted(pid for pid, _, _ in calls) == ["A", "A", "B", "C"]
    assert sorted(row["provider_id"] for row in usage) == ["A", "A", "B", "C"]
    assert all(umo == ROOM for _, _, umo in calls)
    assert all(row["umo"] == ROOM and row["ok"] for row in usage)
    for outcome in outcomes:
        assert outcome["current"]["decision"]["should_reply"] and not outcome["draft"]["decision"]["should_reply"]
        assert outcome["draft"]["decision"]["join_probability"] == 0.21
    assert scheduler.decider._jev_evaluator is original and scheduler.decider.decision_provider == "A"
    assert not CURRENT_DECISION_UMO.get()


def test_l11_missing_draft_provider_never_grades_with_active_provider(scheduler):
    calls, _ = bind_providers(scheduler)
    did = record(scheduler, mentions=(), author="")
    out = replay(scheduler, did, draft_config={"decision_provider": "not-configured"})
    assert [pid for pid, _, _ in calls] == ["A"]
    assert out["draft"]["decision"]["backend"] == "builtin:fallback"
    assert not out["draft"]["decision"]["should_reply"]


def test_l11_private_replay_cannot_use_group_profile(scheduler):
    save_group_profile(scheduler, "42", shadow_mode=True, presence_knob="ghost")
    out = asyncio.run(run_turn_replay(scheduler, {"text": TEXT, "umo": "local:FriendMessage:42"}))
    assert out["current"]["decision"]["backend"] == "builtin:direct"
    assert not out["current"]["shadow_blocked"] and out["current"]["timeline"]


def test_l11_unspecified_sandbox_is_a_group_simulation_with_no_live_profile(scheduler):
    calls, _ = bind_providers(scheduler)
    result = asyncio.run(run_turn_replay(scheduler, {"text": TEXT, "draft_config": {"decision_provider": "B"}}))
    assert [pid for pid, _, _ in calls] == ["A", "B"]
    assert result["current"]["decision"]["should_reply"] and not result["draft"]["decision"]["should_reply"]
    assert "replay:sandbox" not in scheduler._sessions


def test_l10_early_snapshot_reconstructs_bot_from_a_unique_history_author_without_current_session(scheduler):
    scheduler._sessions.clear()
    did = scheduler.store.record_decision_snapshot(
        umo=ROOM, msg_id="m", user_id="u", sender_name="甲", trigger_text=TEXT, explicit_mention=True,
        mentioned_ids=[BOT, "peer"], reply_to_id="quoted", reply_to_sender_id="other",
        history_window=[dict(user_id=BOT, is_bot=True, text="我去看看")],
    )
    out = replay(scheduler, did, override_explicit_mention=False)
    assert out["current"]["routing"]["addressee_ids"] == [BOT, "peer"]
    assert out["draft"]["routing"]["addressee_ids"] == ["peer"]
    assert not out["draft"]["decision"]["should_reply"]
    assert not out["historical_routing"]


def test_l10_shadowed_bot_quote_stays_when_reapplying_the_existing_flag(scheduler, seen):
    did = record(scheduler, mentions=("a",), author=BOT)
    replay(scheduler, did, override_explicit_reply_to_bot=False)
    assert seen[0].metadata == seen[1].metadata
    assert seen[1].metadata["reply_to_sender_id"] == BOT
    assert seen[1].routing.addressee_ids == ("a",) and not seen[1].explicit_reply_to_bot


def test_l10_ambiguous_old_multi_mention_does_not_invent_or_delete_a_member(scheduler):
    did = record(scheduler, legacy=True, mentions=("a", BOT))
    scheduler._sessions.clear()
    result = replay(scheduler, did, override_reply_to_text="同一处引用")
    for side in ("current", "draft"):
        assert result[side]["routing"]["addressee_ids"] == ["a", BOT]
        assert result[side]["routing"]["explicit_mention"]
    with pytest.raises(ValueError, match="机器人 ID"):
        replay(scheduler, did, override_explicit_mention=False)


def test_l10_changed_quote_body_reaches_only_the_draft_provider(scheduler):
    calls, _ = bind_providers(scheduler)
    did = record(scheduler, mentions=(), author=BOT)
    result = replay(scheduler, did, override_reply_to_text="修改后的原文")
    assert result["current"]["routing"] == result["draft"]["routing"]
    assert [state["conversation"]["quote"]["text"] for _, state, _ in calls] == ["原文", "修改后的原文"]
    assert all(state["conversation"]["quote"]["to_id"] == BOT for _, state, _ in calls)
    assert all(state["routing"]["reply_bot"] for _, state, _ in calls)
    assert result["input"]["reply_to_text"] == ""
    assert scheduler.store.get_decision_snapshot(did)["reply_to_text"] == "原文"


def test_l11_custom_slot_failure_falls_back_to_the_correct_side(scheduler):
    calls, _ = bind_providers(scheduler)
    custom = scheduler.hub.register_extension("test-slot", "2")
    inputs = []

    def unavailable(inp):
        inputs.append(inp.metadata["reply_to_text"])
        inp.metadata["reply_to_text"] = "已改"
        raise ValueError("unavailable")

    custom.register_slot("chat.decider", "custom", unavailable, label="custom")
    scheduler.hub.slots.set_active("chat.decider", "custom")
    did = record(scheduler, mentions=(), author=BOT)
    try:
        out = replay(scheduler, did, draft_config={"decision_provider": "B"})
        assert inputs == ["原文", "原文"]
        assert [pid for pid, _, _ in calls] == ["A", "B"]
        assert all(state["conversation"]["quote"]["text"] == "原文" for _, state, _ in calls)
        assert out["snapshot"]["reply_to_text"] == "" and out["snapshot"]["content_hidden"]
        assert scheduler.store.get_decision_snapshot(did)["reply_to_text"] == "原文"
    finally:
        custom.dispose()


@pytest.fixture
def replying_slot(scheduler):
    custom = scheduler.hub.register_extension("replay-slot", "2")
    inputs = []
    answer = ParticipationDecision(True, "reply", "casual", reason="open_group_topic", backend="test")

    def decide(inp):
        inputs.append(inp)
        return answer

    custom.register_slot("chat.decider", "replay", decide, label="replay")
    scheduler.hub.slots.set_active("chat.decider", "replay")
    try:
        yield inputs
        assert answer.should_reply and answer.action == "reply"
    finally:
        custom.dispose()


def test_replay_uses_snapshot_rhythm_per_side_without_live_budget(scheduler, replying_slot):
    rhythm = dict(join_delta=-0.12, conf_delta=0.10, ambient_replies_last_min=1, seconds_since_ambient_reply=0)
    did = record(scheduler, mentions=(), author="", rhythm=rhythm, speakers=["u", "b"])
    original = scheduler.store.get_decision_snapshot(did)
    scheduler.room_budget.record_bot_reply(ROOM)
    live = deepcopy(scheduler.room_budget._states)
    out = replay(scheduler, did, draft_config={"homeostatic_pacing_enabled": False, "ambient_cooldown_seconds": 0})
    cur, draft = replying_slot
    assert (cur.homeostatic_join_delta, cur.homeostatic_conf_delta) == (-0.12, 0.10)
    assert (draft.homeostatic_join_delta, draft.homeostatic_conf_delta) == (0, 0)
    assert cur.context_blocks["rhythm_state"] == rhythm
    assert "join_delta" not in draft.context_blocks["rhythm_state"] and "conf_delta" not in draft.extra["rhythm_state"]
    assert cur.metadata["speaker_ids"] == draft.metadata["speaker_ids"] == ["u", "b"]
    assert out["current"]["decision"]["reason"] == "ambient_cooldown" and not out["current"]["timeline"]
    assert out["draft"]["decision"]["should_reply"] and out["draft"]["timeline"]
    assert scheduler.room_budget._states == live and scheduler.store.get_decision_snapshot(did) == original


@pytest.mark.parametrize("rhythm", [None, "old", {"seconds_since_bot_reply": 0},
    {"join_delta": True, "conf_delta": "0.10", "ambient_replies_last_min": -1, "seconds_since_ambient_reply": -5},
    {"join_delta": 0.21, "conf_delta": -0.09, "ambient_replies_last_min": "bad", "seconds_since_ambient_reply": False},
])
def test_replay_missing_or_invalid_rhythm_does_not_borrow_live_values(scheduler, replying_slot, rhythm):
    scheduler.room_budget.record_bot_reply(ROOM)
    did = record(scheduler, mentions=(), author="", rhythm=rhythm)
    out = replay(scheduler, did, draft_config={"ambient_budget_per_minute_sensible": 0})
    assert all((i.homeostatic_join_delta, i.homeostatic_conf_delta) == (0, 0) for i in replying_slot)
    assert out["current"]["decision"]["should_reply"]
    assert out["draft"]["decision"]["reason"] == "ambient_rate_limit" and not out["draft"]["timeline"]


def test_replay_uses_historical_count_and_the_draft_tier(scheduler, replying_slot):
    did = record(scheduler, mentions=(), author="", rhythm={"ambient_replies_last_min": 2})
    out = replay(scheduler, did, draft_config={"presence_knob": "lively", "ambient_budget_per_minute_lively": 3})
    assert out["current"]["decision"]["reason"] == "ambient_rate_limit"
    assert out["draft"]["decision"]["should_reply"] and out["changed"]
    assert not scheduler.room_budget._states


@pytest.mark.parametrize("route", [dict(mentions=(BOT,), author=""), dict(mentions=(), author=BOT),
                                   dict(mentions=(), author="", ongoing=True)])
def test_replay_direct_and_ongoing_ignore_ambient_limits(scheduler, replying_slot, route):
    did = record(scheduler, **route, rhythm=dict(join_delta=0.2, conf_delta=-0.08, ambient_replies_last_min=7,
                                                 seconds_since_ambient_reply=1))
    out = replay(scheduler, did, draft_config={"ambient_budget_per_minute_sensible": 0})
    assert all((i.homeostatic_join_delta, i.homeostatic_conf_delta) == (0, 0) for i in replying_slot)
    assert out["current"]["timeline"] and out["draft"]["timeline"]


def test_replay_custom_slot_respects_recipient_and_rebuilt_mention(scheduler, replying_slot):
    did = record(scheduler, author="", rhythm={"ambient_replies_last_min": 5})
    out = replay(scheduler, did, override_explicit_mention=True)
    assert out["current"]["decision"]["reason"] == "other_recipient"
    assert out["current"]["decision"]["action"] == "ignore" and not out["current"]["timeline"]
    assert out["draft"]["timeline"] and out["draft"]["routing"]["explicit_mention"]


def test_replay_ambient_counterfactual_restores_only_applicable_history(scheduler, replying_slot):
    did = record(scheduler, mentions=(), author="", rhythm={"seconds_since_ambient_reply": 10, "join_delta": 0.05})
    result = replay(scheduler, did, override_explicit_mention=True)
    assert result["current"]["decision"]["reason"] == "ambient_cooldown"
    assert result["draft"]["timeline"] and "join_delta" not in replying_slot[1].context_blocks["rhythm_state"]
    at_boundary = replay(scheduler, did, draft_config={"ambient_cooldown_seconds": 10, "shadow_mode": True})
    assert at_boundary["draft"]["decision"]["should_reply"] and at_boundary["draft"]["shadow_blocked"]
    assert not at_boundary["draft"]["timeline"]


def test_replay_ghost_draft_does_not_restore_deltas(scheduler, replying_slot):
    did = record(scheduler, mentions=(), author="", rhythm={"join_delta": 0.2, "conf_delta": -0.08})
    out = replay(scheduler, did, draft_config={"presence_knob": "ghost"})
    cur, draft = replying_slot
    assert (cur.homeostatic_join_delta, cur.homeostatic_conf_delta) == (0.2, -0.08)
    assert (draft.homeostatic_join_delta, draft.homeostatic_conf_delta) == (0, 0)
    assert out["draft"]["decision"]["reason"] == "ghost_mode" and not out["draft"]["timeline"]


@pytest.mark.parametrize(("source", "evidence", "blocked"), [
    ("answer", ["q1"], True), ("exchange", ["q1", "q2"], True),
    ("answer", [], False), ("exchange", [], False), ("pair", ["q1", "q2"], False), ("room", [], False),
])
def test_replay_recipient_evidence_only_applies_to_original_route(scheduler, replying_slot, seen, source, evidence, blocked):
    route = RoutingResult(
        reason=f"recipient_{source}", addressee_confidence=0.81, addressee_ids=("peer",) if source != "room" else (),
        trace={"recipient": {"source": source, "evidence": evidence, "shortlist": [{"ref": "private-diagnostic"}]}},
    )
    inp = DecisionInput(
        umo=ROOM, group_id="42", user_id="u", sender_name="甲", text=TEXT, msg_id="m", persona_id="p",
        vibe_mode=GroupChatMode.CHILL_FADE, telemetrics=RoomTelemetrics(), routing=route,
        recent_history=[{"id": str(i), "user_id": uid, "text": "聊天"} for i, uid in enumerate(("u", "peer") * 3)],
    )
    assert directed_elsewhere(inp) is blocked
    did = capture_decision_snapshot(scheduler, inp, ParticipationDecision(False), force=True)
    original = scheduler.store.get_decision_snapshot(did)
    scheduler._sessions.clear()
    result = replay(scheduler, did, override_explicit_mention=True)
    current, draft = seen
    assert len(replying_slot) == (1 if blocked else 2)
    assert directed_elsewhere(current) is blocked
    assert result["current"]["decision"]["should_reply"] is not blocked
    assert result["draft"]["decision"]["should_reply"] and not draft.routing.trace.get("recipient")
    assert "private-diagnostic" not in repr(current) and "private-diagnostic" not in repr(current.routing.trace)
    assert "recipient" not in result["current"]["routing"] and "private-diagnostic" not in repr(result)
    changed = replay(scheduler, did, text="换一个完全不同的公开话题")
    assert changed["current"]["timeline"] and not replying_slot[-1].routing.trace.get("recipient")
    assert scheduler.store.get_decision_snapshot(did) == original


def test_replay_peer_never_reaches_waiting_slot(scheduler, monkeypatch):
    calls = []

    async def wait(*args):
        calls.append(args[0])
        return ParticipationDecision(False, "wait", wait_for_completion=True)

    monkeypatch.setattr(scheduler, "_invoke_slot", wait)
    out = replay(scheduler, record(scheduler), override_explicit_mention=True)
    assert calls == ["chat.decider"]
    assert out["current"]["decision"]["reason"] == "other_recipient"
    assert not out["current"]["decision"]["wait_for_completion"]
    assert out["draft"]["decision"]["action"] == "wait" and out["draft"]["decision"]["wait_for_completion"]


@pytest.mark.parametrize(("patch", "reason"), [
    ({"presence_knob": "ghost"}, "ghost_mode"),
    ({"ambient_budget_per_minute_sensible": 0}, "ambient_rate_limit"),
])
def test_synthetic_replay_obeys_static_limits_without_live_timers(scheduler, replying_slot, patch, reason):
    scheduler.room_budget.record_bot_reply(ROOM)
    before = deepcopy(scheduler.room_budget._states)
    for room in (ROOM, "replay:sandbox"):
        out = asyncio.run(run_turn_replay(scheduler, {"text": TEXT, "umo": room, "draft_config": patch}))
        assert out["current"]["decision"]["should_reply"] and out["current"]["timeline"]
        assert out["draft"]["decision"]["reason"] == reason and not out["draft"]["timeline"]
    assert scheduler.room_budget._states == before


@pytest.mark.parametrize("persona", ["historical", ""])
def test_replay_quiet_uses_saved_identity_and_draft_natural_dialogue(scheduler, monkeypatch, persona):
    async def calibrated(*args):
        return ParticipationDecision(True, "reply", backend="builtin:jev:ambient_calibrated")

    monkeypatch.setattr(scheduler, "_invoke_slot", calibrated)
    did = scheduler.store.record_decision_snapshot(
        umo=ROOM, user_id="u", sender_name="甲", msg_id="m", trigger_text="新游戏今天上线了",
        plugin_decision_blocks={"world_state": {"state": "sleep"}},
        decision_json={"graph": {"persona_id": persona, "bot_id": BOT}},
    )
    patch = {"natural_dialogue_personas": ["historical", "p"]}
    out = replay(scheduler, did, draft_config=patch)
    assert out["current"]["timeline"]
    assert out["draft"]["decision"]["should_reply"] is (not persona)
    if persona:
        assert out["draft"]["decision"]["reason"] == "ambient_asleep" and not out["draft"]["timeline"]
    mention = replay(scheduler, did, draft_config=patch, override_explicit_mention=True)
    assert mention["draft"]["timeline"]
