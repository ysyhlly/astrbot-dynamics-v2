"""Regression tests for anti-sycophancy guardrails, context slimming, and ambient skip."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from steam_monitor.models import ActiveSession
from steam_monitor.runtime import SteamMonitorRuntime

from chat_dynamics.models import CoreConfig, ParticipationDecision
from chat_dynamics.sdk import ReplyContext, ReplySentEvent, get_hub, reset_hub
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.services.tuning_sync import build_reply_goal_block, is_ambient_skip_reply
from chat_dynamics.store import CoreSessionStore
from dynamics_memory.models import EvidenceTurn, ExpressionLesson
from dynamics_memory.services.feedback_eval import FeedbackEvalService, find_redline_violation
from dynamics_memory.services.learning import LearningService
from dynamics_memory.store import UnifiedMemoryStore


def test_build_reply_inputs_only_deduplicates_complete_world_card() -> None:
    persona = (
        "你是夏目安安（夏目アンアン，囚犯编号 #660），《魔法少女的魔女审判》中的家里蹲少女，梦想成为作家。"
        "语感与自称：中文文字承接笔谈文气，第一人称稳定自称「吾辈」。平时直白随性、自带敏锐吐槽欲，"
        "碰上得意的小成果或写故事时会一本正经地摆出文豪派头。喜欢游戏、解谜、小说和写自己的故事，有自己的口味与主见。"
    )
    stale_card = (
        "【角色卡：夏目安安（群聊）】\n"
        "你是夏目安安（夏目アンアン，囚犯编号 #660），《魔法少女的魔女审判》中的家里蹲少女，梦想成为作家。"
        "语感与自称：中文文字承接笔谈质感，第一人称稳定自称「吾辈」。她怕麻烦、常犯困，喜欢省力的日子。"
        "喜欢游戏、解谜、小说和写自己的故事。"
    )
    ctx = ReplyContext(umo="bot:GroupMessage:1", group_id="1", persona_id="anan", trigger_text="你好")
    ctx.add_block("world_card", stale_card)
    sys_prompt, _ = build_reply_inputs(ctx, persona_prompt=persona)
    assert stale_card in sys_prompt
    assert "她怕麻烦、常犯困" in sys_prompt

    duplicate, _ = build_reply_inputs(ctx, persona_prompt=stale_card)
    assert duplicate == stale_card

    sys_short, _ = build_reply_inputs(ctx, persona_prompt="基础人设")
    assert "[world_card]" in sys_short


def test_ambient_skip_prompt_and_parser() -> None:
    dec = ParticipationDecision(True, "reply", "casual", "normal", "open_group_topic", 0.8, 0.8, "m1", "builtin:jev", "实质回复")
    ambient_goal = build_reply_goal_block(dec, allow_ambient_skip=True)
    direct_goal = build_reply_goal_block(dec, allow_ambient_skip=False)
    assert "[SKIP]" in ambient_goal
    assert "[SKIP]" not in direct_goal
    for goal_text in (ambient_goal, direct_goal):
        assert "复读" in goal_text
        assert "自己正在干什么" in goal_text

    for raw in ("[SKIP]", " [skip] ", "SKIP.", "【沉默】", "<silent>"):
        assert is_ambient_skip_reply(raw) is True
    for raw in ("这卡组纯靠胡", "[SKIP] 其实我想说点别的", ""):
        assert is_ambient_skip_reply(raw) is False


def test_scheduler_suppresses_ambient_skip_silently(tmp_path: Path) -> None:
    reset_hub()
    hub = get_hub()
    handle = hub.register_extension("chat_dynamics", version="2.0.0", title="core")
    store = CoreSessionStore(tmp_path / "cd.db")
    store.init()
    sent: list[str] = []

    async def fake_reply(ctx: ReplyContext, decision: ParticipationDecision) -> str:
        return "[SKIP]"

    async def fake_send(umo: str, group_id: str, text: str, meta: dict[str, Any]) -> None:
        sent.append(text)

    async def fast_sleep(_sec: float) -> None:
        return None

    sched = CoreDialogueScheduler(
        handle=handle,
        config=CoreConfig(enable=True, takeover_all=True, debounce_seconds=0.05, presence_knob="lively"),
        store=store,
        reply_generator=fake_reply,
        segment_sender=fake_send,
        sleep_fn=fast_sleep,
    )

    async def fake_jev(_state: dict[str, Any], _qs: dict[str, Any]) -> dict[str, Any]:
        return {
            "completion": {"type": "choice", "choice": "complete", "confidence": 0.9, "probabilities": {"complete": 0.9, "wait": 0.1}},
            "join": {"type": "noul", "noul": 0.9},
            "action": {"type": "choice", "choice": "reply", "confidence": 0.9, "probabilities": {"ignore": 0.05, "acknowledge": 0.02, "clarify": 0.01, "reply": 0.9, "close": 0.02}},
            "state": {"type": "choice", "choice": "casual", "confidence": 0.9, "probabilities": {"observing": 0.02, "casual": 0.9, "focused": 0.02, "supportive": 0.02, "playful": 0.02, "disengaging": 0.02}},
            "length": {"type": "choice", "choice": "brief", "confidence": 0.9, "probabilities": {"brief": 0.9, "normal": 0.05, "detailed": 0.05}},
            "reason": {"type": "choice", "choice": "open_group_topic", "confidence": 0.9, "probabilities": {"addressed_request": 0.01, "addressed_question": 0.01, "ongoing_thread": 0.01, "open_group_topic": 0.9, "social_signal": 0.02, "other_recipient": 0.02, "boundary_or_sensitive": 0.01, "low_value_chatter": 0.02}},
        }

    sched.decider.bind_jev_evaluator(fake_jev)

    async def _run() -> None:
        await sched.ingest_message(
            umo="bot:GroupMessage:99", group_id="99", user_id="u1", sender_name="Alice",
            text="还给寂灭上了保留", msg_id="m_amb", persona_id="anan",
        )
        await asyncio.sleep(0.3)
        assert sent == []
        logs = sched.store.fetchall("SELECT reason, backend FROM decision_log WHERE umo = ?", ("bot:GroupMessage:99",))
        assert any(r["reason"] == "ambient_self_skip" and r["backend"] == "reply_gate" for r in logs)
        await sched.close()

    asyncio.run(_run())
    store.close()
    handle.dispose()


def test_scheduler_closes_addressed_exchange_and_answers_new_requests(tmp_path: Path) -> None:
    reset_hub()
    hub = get_hub()
    handle = hub.register_extension("chat_dynamics", version="2.0.0", title="core")
    store = CoreSessionStore(tmp_path / "close.db")
    store.init()
    turns = [
        ("行，我去试试，谢啦", "close", "去吧"),
        ("好嘞那我先睡了，明早起来再改", "close", "[SKIP]"),
        ("搞定了", "close", "试完记得回来告诉我"),
        ("晚安", "close", "几点再来"),
        ("晚安，顺便问下明早几点集合？", "reply", "明早九点"),
        ("搞定了，不过第二段还请你看一下", "reply", "把第二段发来"),
        ("今天这饭挺咸的", "reply", "[SKIP]"),
        ("成了，东西已经拿到了，多亏你", "close", "好嘞"),
        ("我先撤了，最后确认一下集合是九点还是十点", "reply", "九点"),
    ]
    sent: list[str] = []
    seen: list[str] = []

    async def fake_reply(ctx: ReplyContext, decision: ParticipationDecision) -> str:
        _, expected_action, output = turns[len(seen)]
        seen.append(decision.action)
        assert decision.action == expected_action
        _, user_prompt = build_reply_inputs(ctx)
        assert ("1–5 字" in user_prompt) == (expected_action == "close")
        return output

    async def fake_send(umo: str, group_id: str, text: str, meta: dict[str, Any]) -> None:
        sent.append(text)

    async def fast_sleep(_seconds: float) -> None:
        return None

    sched = CoreDialogueScheduler(
        handle=handle,
        config=CoreConfig(enable=True, takeover_all=True),
        store=store,
        reply_generator=fake_reply,
        segment_sender=fake_send,
        sleep_fn=fast_sleep,
    )
    sched.decider.configure(semantic_completion_enabled=False)
    jev_calls: list[str] = []

    async def fake_close(text: str) -> bool:
        jev_calls.append(text)
        return text == "成了，东西已经拿到了，多亏你"

    sched.decider.bind_closure_jev_evaluator(fake_close)

    async def run() -> None:
        try:
            for index, (text, _, _) in enumerate(turns):
                await sched.ingest_message(
                    umo="bot:GroupMessage:99", group_id="99", user_id="u1", sender_name="Alice",
                    text=text, msg_id=f"m{index}", mentioned_users=["bot"], immediate=True,
                )
            assert seen == [action for _, action, _ in turns]
            assert sent == ["去吧", "明早九点", "把第二段发来", "好嘞", "九点"]
            assert "成了，东西已经拿到了，多亏你" in jev_calls
            assert "我先撤了，最后确认一下集合是九点还是十点" in jev_calls
            assert "晚安，顺便问下明早几点集合？" not in jev_calls
            reasons = store.fetchall("SELECT reason FROM decision_log WHERE backend = 'reply_gate'")
            assert [row["reason"] for row in reasons].count("closure_skip") == 1
            assert [row["reason"] for row in reasons].count("closure_invalid") == 2
        finally:
            await sched.close()

    try:
        asyncio.run(run())
    finally:
        store.close()
        handle.dispose()


def test_steam_monitor_context_on_demand(tmp_path: Path) -> None:
    reset_hub()
    rt = SteamMonitorRuntime(data_dir=tmp_path, config={"enabled": True, "enable_context_injection": True})
    rt.start(start_poller=False)
    try:
        rt.store.upsert_binding(group_id="bot1:GroupMessage:8888", steam_id="76561198000000001", nickname="神成绘理")
        rt.store.upsert_active_session(
            ActiveSession(
                steam_id="76561198000000001", game_id="12345", game_name="酒鬼女神的酒诡",
                started_at=time.time() - 300, state="playing", last_seen_at=time.time(), player_name="神成绘理",
            )
        )
        ctx_irrel = ReplyContext(umo="bot1:GroupMessage:8888", group_id="8888", persona_id="p1", trigger_text="今天晚饭吃什么好")
        out_irrel = asyncio.run(rt.before_reply_context(ctx_irrel))
        assert not any("[steam_playing]" in b for b in out_irrel.system_blocks)

        ctx_game = ReplyContext(umo="bot1:GroupMessage:8888", group_id="8888", persona_id="p1", trigger_text="神成绘理还在打酒鬼女神吗")
        out_game = asyncio.run(rt.before_reply_context(ctx_game))
        assert any("[steam_playing]" in b for b in out_game.system_blocks)
    finally:
        asyncio.run(rt.astop())


def test_feedback_blocks_sycophancy_lessons_and_separates_timing_cold_room(tmp_path: Path) -> None:
    assert find_redline_violation("可仅围绕对方流露的体感情绪简短附和") == "简短附和"

    reset_hub()
    hub = get_hub()
    store = UnifiedMemoryStore(tmp_path / "mem.db")
    store.init()
    handle = hub.register_extension("dynamics_memory", version="2.0.0", title="mem")
    learning = LearningService(store)
    fb_eval = FeedbackEvalService(store, learning, handle, {"feedback_window_min_seconds": 0, "feedback_window_max_seconds": 0})

    bad_ls, _ = store.feedback.upsert_lesson(
        ExpressionLesson(
            scope_type="persona_global", umo="", persona_id="anan", lesson_key="poison_echo",
            kind="avoid", situation="讨论机制时", guidance="可仅围绕对方情绪简短附和即可", confidence=0.9, status="active",
        ),
        reason="legacy", actor="system",
    )
    good_ls, _ = store.feedback.upsert_lesson(
        ExpressionLesson(
            scope_type="persona_global", umo="", persona_id="anan", lesson_key="anti_echo",
            kind="do", situation="讨论游戏时", guidance="避免换词复读，尽量给出新视角或具体吐槽", confidence=0.85, status="active",
        ),
        reason="seed", actor="system",
    )

    block, _, injected_lids = fb_eval.build_reply_feedback_block("bot:GroupMessage:1", persona_id="anan", query="游戏机制")
    assert bad_ls.id not in injected_lids
    assert good_ls.id in injected_lids
    assert "简短附和" not in block

    before_score = store.feedback.list_active_lessons("bot:GroupMessage:1", persona_id="anan", include_global=True)
    good_before = next(x for x in before_score if x.id == good_ls.id)

    ev = store.add_evidence(
        EvidenceTurn(umo="bot:GroupMessage:1", group_id="1", persona_id="anan", sender_id="bot", sender_name="Bot", role="assistant", text="这手太狠了", timestamp=100.0)
    )
    rec = fb_eval.record_bot_reply(
        ReplySentEvent(
            umo="bot:GroupMessage:1", group_id="1", persona_id="anan", reply_text="这手太狠了",
            timestamp=100.0, metadata={"is_direct": False, "is_ongoing": False, "feedback_injected_lesson_ids": [good_ls.id]},
        ),
        ev.id,
    )
    assert rec is not None

    async def fake_llm_chat(prompt: str, **_kw: Any) -> str:
        return json.dumps({
            "evaluations": [{
                "feedback_id": rec.id, "verdict": "negative", "signal_type": "topic_shift",
                "is_cold_room": True, "confidence": 0.8, "tags": ["不应插话", "话题绕开"],
                "diagnosis": "双人机制聊得正欢，Bot不该插话", "suggested_rewrite": "",
            }]
        }, ensure_ascii=False)

    handle.llm.bind_chat(fake_llm_chat)
    res = asyncio.run(fb_eval.evaluate_matured_batch("bot:GroupMessage:1", force_all=True))
    assert res["evaluated"] == 1
    after_list = store.feedback.list_active_lessons("bot:GroupMessage:1", persona_id="anan", include_global=True)
    good_after = next(x for x in after_list if x.id == good_ls.id)
    assert good_after.outcome_neg == good_before.outcome_neg
    assert good_after.effectiveness_score == good_before.effectiveness_score
    store.close()
    handle.dispose()
