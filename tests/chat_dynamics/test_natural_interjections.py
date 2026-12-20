"""Weak conversational turns should not become uninvited commentary."""

from __future__ import annotations

import asyncio

import pytest
from test_proactive_calibration import _make_input
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.models import ParticipationDecision
from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import conversation as cv
from chat_dynamics.services.decision_codec import map_answers_to_decision
from chat_dynamics.services.host_adapter import build_reply_inputs

TUNING = {"natural_dialogue_personas": ["anan"]}
FRAGMENT = "钟楼的门……开……了……"


def weak(text=FRAGMENT, state="sleep", **kwargs):
    inp = _make_input(text, **kwargs)
    inp.context_blocks["world_state"] = {"state": state}
    dec = map_answers_to_decision(
        _jev_answers(action="ignore", join=0.3605), inp, backend="builtin:jev", calibrated_ambient_lively_floor=0.29
    )
    assert dec.should_reply and dec.backend.endswith(":ambient_calibrated")
    return inp, dec


def test_sleeping_only_checks_the_structured_state_for_weak_promotions():
    inp, dec = weak("我在这里看电影")
    assert cv.keep_quiet(inp, dec, TUNING) == "ambient_asleep"
    assert cv.keep_quiet(inp, dec, {}) == ""
    assert cv.keep_quiet(inp, dec, {"natural_dialogue_personas": ["other"]}) == ""
    for ws in [None, "sleep", {}, {"state": "awake", "activity": "有人说要去睡觉"}, {"state": "busy"}]:
        inp.context_blocks["world_state"] = ws
        assert not cv.keep_quiet(inp, dec, TUNING)
    inp, dec = weak()
    assert not cv.keep_quiet(inp, ParticipationDecision(True, "reply", backend="builtin:jev"), TUNING)
    assert not cv.keep_quiet(inp, ParticipationDecision(True, "reply", backend="builtin:direct"), TUNING)
    inp.routing.bot_is_addressee = True
    assert not cv.keep_quiet(inp, dec, TUNING)
    inp.routing.bot_is_addressee = False
    inp.umo = "qq:FriendMessage:620537488"
    assert not cv.keep_quiet(inp, dec, TUNING)


@pytest.mark.parametrize(
    "attr", ["is_private", "explicit_mention", "vocative_mention", "explicit_reply_to_bot", "ongoing_bot_thread"]
)
def test_direct_and_ongoing_turns_survive(attr):
    inp, dec = weak()
    setattr(inp, attr, True)
    assert not cv.keep_quiet(inp, dec, TUNING)


@pytest.mark.parametrize(
    "text", ["能不能帮我个忙", "大家有推荐吗？", "有点撑不住了", "别再叫我这个名字", "我只想吐槽一下", "安安安安"]
)
def test_sleep_gate_preserves_help_and_calls(text):
    inp, dec = weak(text)
    assert not cv.keep_quiet(inp, dec, TUNING)


def test_awake_ellipsis_requires_sparse_context_and_a_weak_interjection():
    inp, dec = weak(state="awake")
    inp.recent_history = [{"user_id": "other", "text": "聊点别的吧"}, {"user_id": "u1", "text": "[图片]"}]
    assert cv.keep_quiet(inp, dec, TUNING) == "ambient_fragment"
    inp.recent_history.append({"user_id": "u1", "text": "刚在读很喜欢的那一段"})
    assert not cv.keep_quiet(inp, dec, TUNING)
    inp.recent_history.clear()
    inp.metadata["reply_to_text"] = "你再来一次那个梗"
    assert not cv.keep_quiet(inp, dec, TUNING)
    inp.metadata.clear()
    inp.context_blocks["agency"] = {"interest": "合唱"}
    assert not cv.keep_quiet(inp, dec, TUNING)
    inp.context_blocks.clear()
    for text in (
        "[图片]" + FRAGMENT,
        "今天……我终于……做完了",
        "这是一段普通的分享",
        "到底……该怎么……做？",
        "我明明一直在……",
    ):
        inp.text = text
        assert not cv.keep_quiet(inp, dec, TUNING)


@pytest.mark.parametrize(
    "profile,enable,inspect",
    [("lean", True, False), ("wiki", True, False), ("full", True, True), ("lean", False, True)],
)
def test_dont_promise_unavailable_history_images(profile, enable, inspect):
    ctx = ReplyContext(
        "test:GroupMessage:710",
        "710",
        "anan",
        FRAGMENT,
        "u1",
        "小禾",
        history=[{"text": "[图片]", "sender_name": "小禾", "id": "m0"}],
    )
    cv.configure(ctx, TUNING if enable else {})
    image_info = {
        "has_inspectable": True,
        "available_by_msg": {"m0": ["img_not_loaded"]},
        "attached_count": 1,
        "current_anchors": ["#1"],
        "cold_handles": [{"sender_name": "某人", "image_id": "img_cold"}],
    }
    ctx.extra.update(tool_profile=profile, _image_context=image_info)
    cv.prepare(ctx, direct=True, ongoing=False, multi=False, quiet=False, mode="casual")
    _, prompt = build_reply_inputs(ctx, persona_prompt="Anan")
    assert ("inspect_recent_images" in prompt) == inspect
    assert ("img_not_loaded" in prompt) == inspect
    assert ("img_cold" in prompt) == inspect
    assert "[图片#1]" in prompt
    assert ("不猜出处" in prompt) == enable
    assert image_info["has_inspectable"] and image_info["available_by_msg"]


@pytest.mark.parametrize(
    "enabled,state,direct,want_reply",
    [
        (True, "sleep", False, False),
        (True, "awake", False, True),
        (True, "sleep", True, True),
        (False, "sleep", False, True),
    ],
)
def test_scheduler_records_one_consistent_decision_before_generation(tmp_path, enabled, state, direct, want_reply):
    async def run():
        sent = []
        seen = []
        hub, sched, store = _make_scheduler(tmp_path, sent_records=sent, seen_contexts=seen)
        world = hub.register_extension("dynamics_world", "2.0.0", official=True)

        def inject(inp):
            inp.context_blocks["world_state"] = {"state": state}
            return inp

        world.use("before_decision_context", inject, priority=30)

        async def vote(*args):
            return _jev_answers(action="reply" if direct else "ignore", join=0.95 if direct else 0.3605)

        sched.decider.bind_jev_evaluator(vote)
        sched.decider.calibrated_ambient_enabled = True
        sched.decider.calibrated_ambient_sensible_floor = 0.25
        sched.runtime_tuning["natural_dialogue_personas"] = ["anan"] if enabled else []
        umo = "qq:GroupMessage:710"
        try:
            await sched.ingest_message(
                umo=umo,
                group_id="710",
                persona_id="anan",
                user_id="writer",
                sender_name="甲",
                msg_id="hello",
                text="我刚在看这本小说",
                bot_id="bot",
                mentioned_users=["bot"] if direct else [],
                immediate=True,
            )
            rows = store.fetchall("select should_reply, action, reason, backend from decision_log where msg_id='hello'")
            assert len(rows) == 1
            assert bool(rows[0]["should_reply"]) == want_reply, dict(rows[0])
            assert bool(seen) == bool(sent) == want_reply
            if not want_reply:
                assert rows[0]["reason"] == "ambient_asleep"
                assert rows[0]["backend"].endswith(":ambient_calibrated")
                assert sched._sessions[umo].last_decision.action == "ignore"
                assert (
                    store.fetchone("select action from decision_snapshots where msg_id='hello'")["action"] == "ignore"
                )
        finally:
            await sched.close()
            store.close()

    asyncio.run(run())
