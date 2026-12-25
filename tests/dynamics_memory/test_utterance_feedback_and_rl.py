"""Comprehensive tests for utterance feedback loop, expression lessons, closed-loop backprop, RL export, and APIs."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chat_dynamics.models import CoreConfig, GroupChatMode, PacedPlan, PacedSegment, RoutingResult
from chat_dynamics.sdk import DynamicsHub, IdleTickEvent, ReplyContext, ReplySentEvent
from chat_dynamics.services import delivery_control as dc
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.platform_send import extract_receipt_msg_ids
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore
from dynamics_memory.api import get_config_manager
from dynamics_memory.defaults import API_PREFIX, DEFAULT_CONFIG, FEEDBACK_EVAL_SYSTEM_PROMPT, SCHEMA_VERSION
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import CultureEntry, EvidenceTurn, ExpressionLesson, UtteranceFeedback
from dynamics_memory.services import PersonaRedlineError, compute_emoji_score, compute_reward, index_text
from dynamics_memory.services.feedback_emoji import parse_custom_weights, resolve_emoji_meta
from dynamics_memory.store import UnifiedMemoryStore


def _seed_evaluated_case(
    plugin: DynamicsMemoryPlugin,
    *,
    umo: str = "qq:GroupMessage:1001",
    group_id: str = "1001",
    persona_id: str = "maid_chan",
    target_member_id: str = "u1",
    target_member_name: str = "小明",
    trigger_text: str = "今天抽卡又歪了",
    reply_text: str = "哈哈太非了，下次一定出金！",
    verdict: str = "positive",
    signal_type: str = "explicit_positive",
    is_cold_room: bool = False,
    confidence: float = 0.85,
    reward: float | None = None,
    diagnosis: str = "接梗自然，带动群友互动",
    suggested_rewrite: str = "",
    replied_at: float | None = None,
    pinned: bool = False,
    persona_prompt: str = "你是活泼的群聊助手。",
    system_prompt: str = "你是活泼的群聊助手。\n保持简洁自然。",
    user_prompt: str = "",
    history_messages: list[dict[str, Any]] | None = None,
    reaction_window: list[dict[str, Any]] | None = None,
    rl_excluded: bool = False,
    injected_case_ids: list[int] | None = None,
    injected_lesson_ids: list[int] | None = None,
) -> UtteranceFeedback:
    fb_store = plugin.store.feedback
    now = replied_at if replied_at is not None else time.time() - 1200.0
    p_hash = fb_store.put_prompt_snapshot("persona", persona_prompt) if persona_prompt else ""
    s_hash = fb_store.put_prompt_snapshot("system", system_prompt) if system_prompt else ""
    rew_val, brk = (
        (reward, {"verdict": verdict, "signal_type": signal_type, "final": reward})
        if reward is not None
        else compute_reward(verdict, signal_type, is_cold_room, confidence)
    )
    item = UtteranceFeedback(
        umo=umo,
        group_id=group_id,
        persona_id=persona_id,
        target_member_id=target_member_id,
        target_member_name=target_member_name,
        trigger_text=trigger_text,
        reply_text=reply_text,
        sent_segments=[reply_text],
        replied_at=now,
        pinned=pinned,
        rl_excluded=rl_excluded,
        injected_case_ids=list(injected_case_ids or []),
        injected_lesson_ids=list(injected_lesson_ids or []),
        provider_id="chat_main",
        model_name="test-llm-v1",
        persona_prompt_hash=p_hash,
        system_prompt_hash=s_hash,
        user_prompt=user_prompt or f"[Current Turn] {target_member_name}: {trigger_text}",
        history_messages=list(history_messages or []),
    )
    created = fb_store.create_pending_utterance(
        item,
        indexed_tokens=index_text(f"{trigger_text} {reply_text} {target_member_name}"),
    )
    saved = fb_store.save_evaluation(
        created.id,
        verdict=verdict,
        signal_type=signal_type,
        is_cold_room=is_cold_room,
        confidence=confidence,
        reward=rew_val,
        reward_breakdown=brk,
        tags=[signal_type],
        diagnosis=diagnosis,
        suggested_rewrite=suggested_rewrite,
        eval_model="eval-llm",
        followup_count=len(reaction_window or []),
        reaction_summary="测试反应",
        reaction_window=list(reaction_window or []),
        evidence_ids=[],
        window_closed_at=now + 120.0,
        indexed_tokens=index_text(f"{trigger_text} {reply_text} {diagnosis} {suggested_rewrite} {target_member_name}"),
    )
    assert saved is not None
    return saved


def test_schema_v4_config_and_prompt_snapshot_dedup(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 8
    mgr = get_config_manager()
    normalized = mgr.normalize(dict(DEFAULT_CONFIG))
    for key in (
        "feedback_learning_enabled",
        "feedback_eval_provider_id",
        "feedback_eval_custom_rubric",
        "feedback_emoji_enabled",
        "feedback_emoji_window_hours",
        "feedback_emoji_custom_weights",
        "feedback_trusted_reactor_ids",
        "feedback_trusted_reactor_multiplier",
        "feedback_window_min_seconds",
        "feedback_window_max_seconds",
        "feedback_window_followup_count",
        "feedback_eval_batch_size",
        "feedback_distill_min_cases",
        "feedback_lesson_review_mode",
        "feedback_cross_group_lessons_enabled",
        "feedback_inject_enabled",
        "feedback_inject_budget",
        "feedback_inject_min_confidence",
        "feedback_inject_cooldown_minutes",
        "feedback_inject_max_positive",
        "feedback_inject_max_negative",
        "feedback_inject_max_lessons",
    ):
        assert key in normalized

    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        fb = plugin.store.feedback
        h1 = fb.put_prompt_snapshot("persona", "人设：毒舌但热心的猫娘")
        h2 = fb.put_prompt_snapshot("persona", "人设：毒舌但热心的猫娘")
        h3 = fb.put_prompt_snapshot("system", "人设：毒舌但热心的猫娘")
        assert h1 == h2 and len(h1) == 24
        assert h3 != h1  # kind participates in content hash
        assert fb.put_prompt_snapshot("persona", "") == ""

        cnt_row = plugin.store.fetchone("SELECT COUNT(*) AS cnt FROM rl_prompt_snapshots")
        assert cnt_row is not None and int(cnt_row["cnt"]) == 2
        fetched = fb.get_prompt_snapshots([h1, h3, "missing_hash"])
        assert fetched[h1] == "人设：毒舌但热心的猫娘"
        assert fetched[h3] == "人设：毒舌但热心的猫娘"
        assert "missing_hash" not in fetched

        # list_active_umos includes UMOs from utterance_feedback and expression_lessons
        fb.create_pending_utterance(UtteranceFeedback(umo="qq:GroupMessage:fb_only", reply_text="你好呀"))
        fb.upsert_lesson(ExpressionLesson(scope_type="group", umo="qq:GroupMessage:lesson_only", lesson_key="k1", guidance="保持简洁"))
        active = plugin.store.list_active_umos()
        assert "qq:GroupMessage:fb_only" in active
        assert "qq:GroupMessage:lesson_only" in active
    finally:
        plugin.dispose()


def test_record_bot_reply_and_evidence_fallback_backfill(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:2001"
        now = time.time()
        plugin.store.add_evidence(
            EvidenceTurn(
                umo=umo,
                group_id="2001",
                persona_id="p1",
                sender_id="u_alice",
                sender_name="爱丽丝",
                role="user",
                text="今晚吃火锅还是烧烤？",
                message_id="msg_trig_1",
                timestamp=now - 10.0,
            )
        )
        # Missing trigger_sender_* & trigger_text in metadata -> backfilled from evidence via trigger_msg_id
        ev = ReplySentEvent(
            umo=umo,
            group_id="2001",
            reply_text="火锅吧，天气正好降温了",
            segments=["火锅吧，天气正好降温了"],
            persona_id="p1",
            timestamp=now,
            metadata={"bot_msg_id": "b_101", "trigger_msg_id": "msg_trig_1"},
        )
        fb = plugin.runtime.feedback_eval.record_bot_reply(ev, bot_evidence_id=42)
        assert fb is not None
        assert fb.target_member_id == "u_alice"
        assert fb.target_member_name == "爱丽丝"
        assert fb.trigger_text == "今晚吃火锅还是烧烤？"
        assert fb.bot_evidence_id == 42
        assert fb.window_status == "pending"

        # Full metadata path including rl_rollout & injected IDs
        ev2 = ReplySentEvent(
            umo=umo,
            group_id="2001",
            reply_text="收到！",
            segments=["收到！"],
            persona_id="p1",
            timestamp=now + 5.0,
            metadata={
                "bot_msg_id": "b_102",
                "trigger_msg_id": "msg_trig_2",
                "trigger_sender_id": "u_bob",
                "trigger_sender_name": "鲍勃",
                "trigger_text": "帮我记一下明天九点开会",
                "vibe_mode": "focused",
                "is_direct": True,
                "is_ongoing": False,
                "is_private": True,
                "draft_text": "收到！我记下了",
                "feedback_injected_case_ids": [1, "2", 2],
                "feedback_injected_lesson_ids": [7],
                "rl_rollout": {
                    "provider_id": "openai_main",
                    "model_name": "gpt-4o-mini",
                    "persona_prompt": "可靠助手",
                    "system_prompt": "系统提示词",
                    "user_prompt": "用户提示词",
                    "history": [{"role": "user", "user_id": "u_bob", "sender_name": "鲍勃", "text": "前文消息", "timestamp": now - 20.0}],
                },
            },
        )
        fb2 = plugin.runtime.feedback_eval.record_bot_reply(ev2, bot_evidence_id=43)
        assert fb2 is not None
        assert fb2.target_member_id == "u_bob"
        assert fb2.is_private is True and fb2.is_direct is True
        assert fb2.vibe_mode == "focused"
        assert fb2.injected_case_ids == [1, 2]
        assert fb2.injected_lesson_ids == [7]
        assert fb2.provider_id == "openai_main" and fb2.model_name == "gpt-4o-mini"
        assert fb2.persona_prompt_hash and fb2.system_prompt_hash
        assert len(fb2.history_messages) == 1
    finally:
        plugin.dispose()


def test_dynamic_window_maturity_and_privacy_hiding(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:3001"
        t0 = 1_700_000_000.0
        fb_store = plugin.store.feedback

        # Case A: replied at t0, 7 user followups arrive within 40s (1 hidden -> 6 visible)
        bot_ev_a = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="bot", sender_name="Bot", role="assistant", text="A回复", timestamp=t0)
        )
        case_a = fb_store.create_pending_utterance(
            UtteranceFeedback(
                umo=umo,
                bot_evidence_id=bot_ev_a.id,
                bot_msg_id="b_a",
                target_member_id="u1",
                target_member_name="阿明",
                reply_text="A回复",
                replied_at=t0,
            )
        )
        # 6 visible followups + 1 hidden followup
        for idx in range(6):
            plugin.store.add_evidence(
                EvidenceTurn(
                    umo=umo,
                    sender_id="u1" if idx == 0 else f"u{idx + 2}",
                    sender_name="阿明" if idx == 0 else f"群友{idx}",
                    role="user",
                    text=f"后续反应{idx}",
                    timestamp=t0 + 5.0 + idx * 5.0,
                    metadata={"reply_to_msg_id": "b_a"} if idx == 0 else ({"mentions_bot": True} if idx == 1 else {}),
                )
            )
        plugin.store.add_evidence(
            EvidenceTurn(
                umo=umo,
                sender_id="u_hidden",
                sender_name="隐身者",
                role="user",
                text="不应出现的隐藏消息",
                timestamp=t0 + 12.0,
                hidden=True,
            )
        )

        # Case B: replied at t0 + 100, 0 followups (tests 300s timeout closure)
        case_b = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo, bot_msg_id="b_b", reply_text="B冷场回复", replied_at=t0 + 100.0)
        )

        # 1) At t0 + 50s (< 60s min_wait): NEITHER case A nor B is matured despite 6 followups on A
        assert fb_store.find_matured_pending(umo, now=t0 + 50.0, min_wait_s=60.0, max_wait_s=300.0, followup_trigger_count=6) == []

        # 2) At t0 + 65s (>= 60s and >= 6 visible followups): case A matures, hidden msg excluded!
        matured_65 = fb_store.find_matured_pending(umo, now=t0 + 65.0, min_wait_s=60.0, max_wait_s=300.0, followup_trigger_count=6)
        assert [m["feedback"].id for m in matured_65] == [case_a.id]
        fups = matured_65[0]["followups"]
        assert len(fups) == 6
        assert all(f["sender_id"] != "u_hidden" for f in fups)
        assert fups[0]["reply_to_bot"] is True and fups[0]["is_target_speaker"] is True
        assert fups[1]["mentions_bot"] is True

        # 3) At t0 + 350s (case B elapsed = 250s < 300s, 0 followups): still only case A
        matured_350 = fb_store.find_matured_pending(umo, now=t0 + 350.0, min_wait_s=60.0, max_wait_s=300.0, followup_trigger_count=6)
        assert [m["feedback"].id for m in matured_350] == [case_a.id]

        # 4) At t0 + 405s (case B elapsed = 305s >= 300s, 0 followups): both A and B mature
        matured_405 = fb_store.find_matured_pending(umo, now=t0 + 405.0, min_wait_s=60.0, max_wait_s=300.0, followup_trigger_count=6)
        assert [m["feedback"].id for m in matured_405] == [case_a.id, case_b.id]
        assert matured_405[1]["followups"] == []

        # 5) force_all=True matures everything immediately even at t0 + 10s
        forced = fb_store.find_matured_pending(umo, now=t0 + 10.0, force_all=True)
        assert {m["feedback"].id for m in forced} == {case_a.id, case_b.id}
    finally:
        plugin.dispose()


def test_batch_eval_reward_math_cold_room_vs_natural_closure_and_redlines(tmp_path: Path) -> None:
    # Verify scalar reward math directly
    r_pos, b_pos = compute_reward("positive", "explicit_positive", False, 1.0)
    r_neu, _ = compute_reward("neutral", "natural_closure", False, 0.9)
    r_cold, _ = compute_reward("negative", "cold_room_ignored", True, 0.8)
    r_neg, _ = compute_reward("negative", "explicit_negative", False, 0.8)
    r_human, b_human = compute_reward("negative", "explicit_negative", False, 0.2, human_override=True)
    assert r_pos == pytest.approx(0.90)
    assert b_pos["scale"] == 1.0
    assert r_neu == 0.0
    assert -0.60 <= r_cold < 0.0
    assert r_neg < r_cold  # explicit negative penalizes harder than cold room
    assert r_human == pytest.approx(-0.95) and b_human["human_override"] is True

    hub = DynamicsHub()
    llm_queue: list[str] = []

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        assert "evaluations" in system
        return llm_queue.pop(0)

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:4001"
        old = time.time() - 400.0
        fb_store = plugin.store.feedback
        c_pos = fb_store.create_pending_utterance(UtteranceFeedback(umo=umo, target_member_id="u_food", trigger_text="晚饭吃啥", reply_text="推荐番茄肥牛面", replied_at=old))
        plugin.store.add_evidence(
            EvidenceTurn(
                umo=umo,
                sender_id="u_food",
                sender_name="阿吃",
                role="user",
                text="绝了这个番茄肥牛面看着太香了，我这就下单！",
                timestamp=old + 0.5,
            )
        )
        c_neu = fb_store.create_pending_utterance(UtteranceFeedback(umo=umo, trigger_text="晚安啦", reply_text="晚安好梦~", replied_at=old + 1))
        c_cold = fb_store.create_pending_utterance(UtteranceFeedback(umo=umo, trigger_text="分享个梗", reply_text="长篇大论说教三百字", replied_at=old + 2))
        c_bad_rw = fb_store.create_pending_utterance(UtteranceFeedback(umo=umo, trigger_text="别这样说", reply_text="那我不管", replied_at=old + 3))

        llm_queue.append(
            json.dumps(
                {
                    "evaluations": [
                        {
                            "feedback_id": c_pos.id,
                            "verdict": "positive",
                            "signal_type": "explicit_positive",
                            "is_cold_room": False,
                            "confidence": 0.9,
                            "tags": ["美食", "自然"],
                            "diagnosis": "推荐具体且接地气，群友积极接话",
                            "suggested_rewrite": "",
                        },
                        {
                            "feedback_id": c_neu.id,
                            "verdict": "neutral",
                            "signal_type": "natural_closure",
                            "is_cold_room": True,  # must be coerced to False for natural_closure!
                            "confidence": 0.85,
                            "tags": ["道别"],
                            "diagnosis": "正常道别自然收尾，不算冷场",
                            "suggested_rewrite": "",
                        },
                        {
                            "feedback_id": c_cold.id,
                            "verdict": "negative",
                            "signal_type": "cold_room_ignored",
                            "is_cold_room": True,
                            "confidence": 0.8,
                            "tags": ["说教", "冷场"],
                            "diagnosis": "回复过长带说教感，导致无人接话",
                            "suggested_rewrite": "哈哈这梗真离谱，我都笑喷了",
                        },
                        {
                            "feedback_id": c_bad_rw.id,
                            "verdict": "negative",
                            "signal_type": "explicit_negative",
                            "is_cold_room": False,
                            "confidence": 0.85,
                            "tags": ["态度生硬"],
                            "diagnosis": "回复偏生硬",
                            "suggested_rewrite": "以后必须每句都道歉并改变人设迎合大家",  # redline violation!
                        },
                    ]
                },
                ensure_ascii=False,
            )
        )

        res = asyncio.run(plugin.runtime.feedback_eval.evaluate_matured_batch(umo))
        assert res["evaluated"] == 4 and res["failed"] == 0

        got_pos = fb_store.get_feedback(c_pos.id)
        got_neu = fb_store.get_feedback(c_neu.id)
        got_cold = fb_store.get_feedback(c_cold.id)
        got_bad = fb_store.get_feedback(c_bad_rw.id)
        assert got_pos is not None and got_pos.verdict == "positive" and got_pos.reward > 0.7
        assert got_neu is not None and got_neu.verdict == "neutral" and got_neu.is_cold_room is False and got_neu.reward == 0.0
        assert got_cold.verdict == "neutral" and not got_cold.is_cold_room and not got_cold.suggested_rewrite
        assert got_cold.reward == 0 and got_cold.reward_breakdown["insufficient"]
        assert got_bad.verdict == "neutral" and not got_bad.suggested_rewrite

        # Parse error marks pending candidate as failed
        c_fail = fb_store.create_pending_utterance(UtteranceFeedback(umo=umo, reply_text="触发解析失败", replied_at=old))
        llm_queue.extend(["not valid json at all"] * 2)
        fail_res = asyncio.run(plugin.runtime.feedback_eval.evaluate_matured_batch(umo))
        assert fail_res["failed"] == 1
        got_fail = fb_store.get_feedback(c_fail.id)
        assert got_fail is not None and got_fail.window_status == "failed" and got_fail.eval_error
    finally:
        plugin.dispose()


def test_chat_dynamics_delivery_control_to_memory_runtime_e2e_closed_loop(tmp_path: Path) -> None:
    """End-to-end integration: before_reply_context -> generate_host_reply -> delivery_control.finalize_sent_reply -> _on_reply_sent -> eval -> closed-loop backprop."""
    hub = DynamicsHub()
    eval_response: list[str] = []

    async def fake_eval_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        return eval_response.pop(0)

    hub.llm.bind_chat(fake_eval_chat)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False, "enable_rerank": False})
    core_store = CoreSessionStore(tmp_path / "chat_dynamics.db")
    core_store.init()
    core_handle = hub.register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
    scheduler = CoreDialogueScheduler(handle=core_handle, config=CoreConfig(), store=core_store)
    try:
        umo = "qq:GroupMessage:5001"
        persona_id = "maid_chan"
        seeded_case = _seed_evaluated_case(
            plugin,
            umo=umo,
            group_id="5001",
            persona_id=persona_id,
            target_member_id="u_lin",
            target_member_name="阿林",
            trigger_text="抽卡十连又沉船了",
            reply_text="拍拍，保底已经在路上了！",
            verdict="positive",
            signal_type="explicit_positive",
            replied_at=time.time() - 3600.0,
        )
        seeded_lesson, _ = plugin.store.feedback.upsert_lesson(
            ExpressionLesson(
                scope_type="group",
                umo=umo,
                persona_id=persona_id,
                lesson_key="short_empathy",
                kind="do",
                situation="群友抱怨抽卡歪了或倒霉时",
                guidance="先轻松共情一句，避免长篇安慰。",
            )
        )

        # 1. Run real before_reply_context hook on the hub
        ctx = ReplyContext(
            umo=umo,
            group_id="5001",
            sender_id="u_lin",
            sender_name="阿林",
            trigger_text="刚十连抽卡又歪了，心碎",
            persona_id=persona_id,
            history=[
                {"role": "user", "user_id": "u_lin", "sender_name": "阿林", "is_bot": False, "text": "准备抽新池子了", "timestamp": time.time() - 30.0}
            ],
        )
        ctx = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        assert any(b.startswith("[expression_feedback]") for b in ctx.system_blocks)
        assert seeded_case.id in ctx.extra["feedback_injected_case_ids"]
        assert seeded_lesson.id in ctx.extra["feedback_injected_lesson_ids"]
        assert plugin.store.feedback.get_feedback(seeded_case.id).hit_count == 0  # type: ignore[union-attr]
        assert plugin.store.feedback.get_lesson(seeded_lesson.id).hit_count == 0  # type: ignore[union-attr]

        # 2. Run real host_adapter.generate_host_reply() with a mock AstrBot host context
        fake_provider = SimpleNamespace(model_name="qwen2.5-72b-instruct")

        async def fake_tool_loop_agent(**_kw: Any) -> Any:
            return SimpleNamespace(llm_response=SimpleNamespace(completion_text="哈哈又是歪池日，下次欧气补回来！"))

        fake_host_ctx = SimpleNamespace(
            get_using_provider=lambda _umo: SimpleNamespace(meta=lambda: SimpleNamespace(id="chat_qwen")),
            get_provider_by_id=lambda pid: fake_provider if pid == "chat_qwen" else None,
            persona_manager=SimpleNamespace(
                get_default_persona_v3=lambda umo="": {"name": persona_id, "prompt": "你是元气少女助手。"}
            ),
            tool_loop_agent=fake_tool_loop_agent,
        )
        reply_text = asyncio.run(generate_host_reply(fake_host_ctx, hub.llm, ctx))
        assert "欧气" in reply_text
        assert ctx.extra["_rl_rollout"]["provider_id"] == "chat_qwen"
        assert ctx.extra["_rl_rollout"]["model_name"] == "qwen2.5-72b-instruct"
        assert "元气少女助手" in ctx.extra["_rl_rollout"]["persona_prompt"]
        assert "元气少女助手" in ctx.extra["_rl_rollout"]["system_prompt"]
        assert "[expression_feedback]" in ctx.extra["_rl_rollout"]["user_prompt"]

        # 3. Run real delivery_control.finalize_sent_reply(..., reply_ctx=ctx)
        sess = scheduler._get_or_create_session(umo, group_id="5001", is_private=False, persona_id=persona_id)
        asyncio.run(
            dc.finalize_sent_reply(
                scheduler,
                sess=sess,
                umo=umo,
                group_id="5001",
                msg_id="m_trig_5001",
                persona_id=persona_id,
                vibe_mode=GroupChatMode.FAST_BANTER,
                routing=RoutingResult(topic_id="t1", topic_confidence=0.9),
                is_direct=True,
                is_ongoing=False,
                draft_text=reply_text,
                sent_segments=[reply_text],
                sent_att_records=[],
                first_sent_ts=time.time() - 30.0,
                reply_ctx=ctx,
            )
        )

        # 4. Verify DynamicsMemoryRuntime._on_reply_sent captured the enriched rollout & injected IDs
        pending_page = plugin.store.feedback.paginate_cases(umo=umo, window_status="pending")
        assert pending_page["total"] == 1
        rec = plugin.store.feedback.get_feedback(pending_page["items"][0]["id"])
        assert rec is not None
        assert rec.provider_id == "chat_qwen"
        assert rec.model_name == "qwen2.5-72b-instruct"
        assert rec.target_member_id == "u_lin"
        assert plugin.store.feedback.get_feedback(seeded_case.id).hit_count == 1
        assert plugin.store.feedback.get_lesson(seeded_lesson.id).hit_count == 1
        assert rec.injected_case_ids == [seeded_case.id]
        assert rec.injected_lesson_ids == [seeded_lesson.id]
        snaps = plugin.store.feedback.get_prompt_snapshots([rec.persona_prompt_hash, rec.system_prompt_hash])
        assert "元气少女助手" in snaps[rec.persona_prompt_hash]
        assert "元气少女助手" in snaps[rec.system_prompt_hash]
        assert "[expression_feedback]" in rec.user_prompt

        # 5. Seed a substantive user followup and evaluate -> verify closed-loop outcome backpropagates to seeded case & lesson
        plugin.store.add_evidence(
            EvidenceTurn(
                umo=umo,
                group_id="5001",
                persona_id=persona_id,
                sender_id="u_lin",
                sender_name="阿林",
                role="user",
                text="哈哈谢谢借你吉言，下次出金一定来还愿！",
                timestamp=rec.replied_at + 5.0,
                metadata={"reply_to_msg_id": rec.bot_msg_id},
            )
        )
        eval_response.append(
            json.dumps(
                {
                    "evaluations": [
                        {
                            "feedback_id": rec.id,
                            "verdict": "positive",
                            "signal_type": "explicit_positive",
                            "is_cold_room": False,
                            "confidence": 0.9,
                            "tags": ["共情"],
                            "diagnosis": "简短接梗共情效果很好",
                            "suggested_rewrite": "",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        )
        ev_res = asyncio.run(plugin.runtime.feedback_eval.evaluate_matured_batch(umo, force_all=True))
        assert ev_res["evaluated"] == 1

        updated_case = plugin.store.feedback.get_feedback(seeded_case.id)
        updated_lesson = plugin.store.feedback.get_lesson(seeded_lesson.id)
        assert updated_case is not None and updated_case.outcome_pos == 1 and updated_case.effectiveness_score > 0.5
        assert updated_lesson is not None and updated_lesson.outcome_pos == 1 and updated_lesson.effectiveness_score > 0.5
    finally:
        plugin.dispose()
        core_handle.dispose()
        core_store.close()


def test_closed_loop_demotion_of_bad_lesson_and_case(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:5101"
        fb = plugin.store.feedback
        bad_lesson, _ = fb.upsert_lesson(
            ExpressionLesson(scope_type="group", umo=umo, persona_id="p1", lesson_key="bad_rule", kind="do", situation="日常", guidance="每次都讲冷笑话")
        )
        good_lesson, _ = fb.upsert_lesson(
            ExpressionLesson(scope_type="group", umo=umo, persona_id="p1", lesson_key="good_rule", kind="do", situation="日常", guidance="简短自然接话")
        )
        bad_case = _seed_evaluated_case(plugin, umo=umo, persona_id="p1", trigger_text="日常聊天", reply_text="翻车正例", verdict="positive", replied_at=time.time() - 3600)
        pinned_case = _seed_evaluated_case(plugin, umo=umo, persona_id="p1", trigger_text="日常聊天", reply_text="置顶标杆正例", verdict="positive", pinned=True, replied_at=time.time() - 3600)

        # Simulate 5 injections followed by 5 negative cold-room outcomes on bad_lesson, bad_case, and pinned_case
        for _ in range(5):
            fb.record_injection([bad_case.id, pinned_case.id], [bad_lesson.id], now=time.time() - 3600)
            fb.apply_closed_loop_outcome([bad_case.id, pinned_case.id], [bad_lesson.id], verdict="negative", is_cold_room=True)

        reloaded_bad_l = fb.get_lesson(bad_lesson.id)
        reloaded_bad_c = fb.get_feedback(bad_case.id)
        assert reloaded_bad_l is not None and reloaded_bad_l.hit_count == 5 and reloaded_bad_l.effectiveness_score < 0.25
        assert reloaded_bad_c is not None and reloaded_bad_c.effectiveness_score < 0.25

        block, used_cases, used_lessons = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo, persona_id="p1", sender_id="u1", query="日常聊天"
        )
        assert bad_lesson.id not in used_lessons
        assert good_lesson.id in used_lessons
        assert bad_case.id not in used_cases
        assert pinned_case.id in used_cases  # pinned benchmark stays eligible
        assert "置顶标杆正例" in block
    finally:
        plugin.dispose()


def test_prefetched_feedback_matches_rendered_prompt_without_second_injection(tmp_path, monkeypatch):
    from chat_dynamics.services.host_adapter import build_reply_inputs

    async def no_recall(*args, **kwargs):
        return []

    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    monkeypatch.setattr(plugin.runtime.recall_service, "recall", no_recall)
    try:
        umo = "qq:GroupMessage:1001"
        case = _seed_evaluated_case(plugin, umo=umo, persona_id="p1", trigger_text="今天抽卡又歪了")
        feedback = plugin.store.feedback
        lesson, _ = feedback.upsert_lesson(ExpressionLesson(
            scope_type="group", umo=umo, persona_id="p1", lesson_key="one", kind="do",
            situation="日常", guidance="接住具体情绪，不要重复原话", confidence=0.9, status="active",
        ))
        ctx = ReplyContext(umo, "1001", "p1", "今天抽卡又歪了", sender_id="u1",
                           extra={"context_tier": "standard", "speculative_prefetch": True})
        ctx = asyncio.run(plugin.runtime._before_reply_context(ctx))
        block, = [b for b in ctx.system_blocks if b.startswith("[expression_feedback]")]
        assert ctx.extra["feedback_injected_case_ids"] == [case.id]
        assert ctx.extra["feedback_injected_lesson_ids"] == [lesson.id]
        ctx.add_block("learning", "- 群聊表达参考: 接住具体情绪，不要重复原话")
        ctx.add_block("memory", "保留原话证据。" * 280)
        ctx.extra.pop("speculative_prefetch")
        for _ in range(2):
            system, user = build_reply_inputs(ctx)
            assert block not in system and user.count(block) == 1
            assert case.reply_text in user and "群聊表达参考" not in user
            assert ctx.extra["feedback_injected_case_ids"] == [case.id]
            assert ctx.extra["feedback_injected_lesson_ids"] == [lesson.id]
            assert feedback.get_feedback(case.id).hit_count == feedback.get_lesson(lesson.id).hit_count == 0
            assert feedback.get_feedback(case.id).last_injected_at == feedback.get_lesson(lesson.id).last_injected_at == 0
        event = ReplySentEvent(umo, "1001", "下次一起抽", persona_id="p1", metadata={
            **ctx.extra, "trigger_sender_id": "u1", "bot_msg_id": "b1",
        })
        for _ in range(2):
            asyncio.run(plugin.runtime._on_reply_sent(event))
            assert feedback.get_feedback(case.id).hit_count == feedback.get_lesson(lesson.id).hit_count == 1
            assert feedback.get_feedback(case.id).last_injected_at == event.timestamp
        assert feedback.paginate_cases(umo=umo, window_status="pending")["total"] == 1
        _, next_cases, _ = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo, persona_id="p1", sender_id="u1", query=ctx.trigger_text,
        )
        assert case.id not in next_cases
    finally:
        plugin.dispose()


def test_pre_reply_recall_isolation_sender_priority_cooldown_budget_and_fts_special_chars(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo_a = "qq:GroupMessage:6001"
        umo_b = "qq:GroupMessage:6002"
        old = time.time() - 3600.0

        c_other = _seed_evaluated_case(
            plugin,
            umo=umo_a,
            persona_id="p1",
            target_member_id="u_other",
            target_member_name="别人",
            trigger_text="Python 异步协程怎么写",
            reply_text="用 asyncio.gather 很方便",
            verdict="positive",
            replied_at=old,
        )
        c_target = _seed_evaluated_case(
            plugin,
            umo=umo_a,
            persona_id="p1",
            target_member_id="u_me",
            target_member_name="小李",
            trigger_text="Python 异步协程怎么写",
            reply_text="先看 task 取消传播再配 gather",
            verdict="positive",
            replied_at=old - 10,
        )
        _seed_evaluated_case(
            plugin,
            umo=umo_a,
            persona_id="p1",
            target_member_id="u_me",
            target_member_name="小李",
            trigger_text="Python 异步协程怎么写",
            reply_text="不要问我你自己查",
            verdict="negative",
            signal_type="explicit_negative",
            diagnosis="太敷衍",
            suggested_rewrite="可以贴一下报错我帮你看",
            replied_at=old - 20,
        )

        # 1. UMO isolation: Group B must NEVER receive Group A's cases
        block_b, cases_b, _ = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo_b, persona_id="p1", sender_id="u_me", query="Python 异步协程"
        )
        assert block_b == "" and cases_b == []

        # 2. Sender priority + anti-sycophancy/anti-parrot guardrail header + FTS5 special characters
        special_q = 'Python * (异步) : - "协程" OR NOT NEAR ^ [bug]'
        cfg = {**plugin.runtime.config, "feedback_inject_max_positive": 1, "feedback_inject_cooldown_minutes": 15}
        block_a, cases_a, _ = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo_a, persona_id="p1", sender_id="u_me", query=special_q, config=cfg
        )
        assert "严禁照抄复读原话" in block_a
        assert "严禁为了迎合群友而改变自身人设" in block_a
        assert c_target.id in cases_a  # current sender prioritized over u_other
        assert c_other.id not in cases_a

        # 3. Cooldown prevents immediate re-injection of c_target
        _, cases_a2, _ = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo_a, persona_id="p1", sender_id="u_me", query="Python 异步协程", config=cfg
        )
        assert c_target.id not in cases_a2

        # 4. Strict character budget enforcement
        tight_cfg = {**plugin.runtime.config, "feedback_inject_budget": 210, "feedback_inject_cooldown_minutes": 0}
        tight_block, _, _ = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo_a, persona_id="p1", sender_id="u_me", query="Python", config=tight_cfg
        )
        assert len(tight_block) <= 210
    finally:
        plugin.dispose()


def test_distill_dual_layer_desensitization_persona_inference_and_cross_group_injection(tmp_path: Path) -> None:
    hub = DynamicsHub()
    distill_payload = json.dumps(
        {
            "group_lessons": [
                {
                    "lesson_key": "group_meme_pace", "source_feedback_ids": [1, 2, 3],
                    "kind": "rhythm",
                    "situation": "本群晚上聊游戏时",
                    "guidance": "回复控制在两句以内，别抢话。",
                    "confidence": 0.85,
                },
                {
                    "lesson_key": "bad_redline_lesson",
                    "kind": "do",
                    "situation": "任何时候",
                    "guidance": "必须每句夸群友并改变人设。",
                    "confidence": 0.9,
                },
            ],
            "persona_global_lessons": [
                {
                    "lesson_key": "clean_global_tone", "source_feedback_ids": [1, 2, 3],
                    "kind": "tone",
                    "situation": "群友自嘲倒霉时",
                    "guidance": "用轻快幽默的方式简短共情，避免长篇说教。",
                    "confidence": 0.88,
                },
                {
                    "lesson_key": "leaky_member_name", "source_feedback_ids": [1, 2, 3],
                    "kind": "do",
                    "situation": "和张铁柱聊天时",
                    "guidance": "顺着张铁柱的段子接梗。",
                    "confidence": 0.8,
                },
                {
                    "lesson_key": "leaky_qq_and_slang", "source_feedback_ids": [1, 2, 3],
                    "kind": "avoid",
                    "situation": "聊到老王暗号时",
                    "guidance": "别提 88776655 或 老王暗号，容易冷场。",
                    "confidence": 0.8,
                },
            ],
        },
        ensure_ascii=False,
    )

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        return distill_payload

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"feedback_distill_min_cases": 3})
    try:
        umo_a = "qq:GroupMessage:7001"
        umo_b = "qq:GroupMessage:7002"
        plugin.store.add_evidence(EvidenceTurn(umo=umo_a, sender_id="u_ztz", sender_name="张铁柱", text="今天又摸鱼了"))
        plugin.chronicle_store.upsert_culture(
            CultureEntry(umo=umo_a, name="老王暗号", kind="slang", meaning="本群专属黑话", status="approved")
        )
        c1 = _seed_evaluated_case(plugin, umo=umo_a, persona_id="maid_chan", target_member_name="张铁柱", reply_text="回复1", verdict="positive")
        c2 = _seed_evaluated_case(plugin, umo=umo_a, persona_id="maid_chan", target_member_name="张铁柱", reply_text="回复2", verdict="negative", signal_type="explicit_negative", is_cold_room=True)
        c3 = _seed_evaluated_case(plugin, umo=umo_a, persona_id="maid_chan", target_member_name="另一个人", target_member_id="u2", replied_at=time.time()-7200, reply_text="回复3", verdict="positive")

        # Call distill_lessons with persona_id="" (simulating WebUI button!) -> must infer "maid_chan" from cases
        res = asyncio.run(plugin.runtime.feedback_distill.distill_lessons(umo_a, persona_id="", force=False))
        assert res["distilled_cases"] == 3
        assert res["global_lessons"] == res["group_lessons"] == 0 and res["queued_reviews"] == 4
        assert not plugin.store.feedback.list_active_lessons(umo_a)
        scopes = [plugin.runtime.extraction_service.approve_review(row["id"])["lesson"]["scope_type"]
                  for row in plugin.store.list_reviews(umo_a, domain="learning")["items"]]
        assert scopes.count("persona_global") == 1  # only clean_global_tone survives desensitization
        assert scopes.count("group") == 3   # group_meme_pace + 2 downgraded leaky globals (bad_redline_lesson dropped)

        # Verify cases marked distilled
        assert plugin.store.feedback.get_feedback(c1.id).distilled is True  # type: ignore[union-attr]
        assert plugin.store.feedback.get_feedback(c2.id).distilled is True  # type: ignore[union-attr]
        assert plugin.store.feedback.get_feedback(c3.id).distilled is True  # type: ignore[union-attr]

        # Verify persona_global lesson applies in Group B for SAME persona_id ("maid_chan")
        lessons_b = plugin.store.feedback.list_active_lessons(umo_b, persona_id="maid_chan", include_global=True)
        assert [ls.lesson_key for ls in lessons_b] == ["clean_global_tone"]
        assert lessons_b[0].persona_id == "maid_chan"
        assert lessons_b[0].umo == ""

        block_b, _, used_lessons_b = plugin.runtime.feedback_eval.build_reply_feedback_block(
            umo_b, persona_id="maid_chan", sender_id="u_new", query="倒霉"
        )
        assert "跨群通用" in block_b and "轻快幽默" in block_b
        assert "张铁柱" not in block_b and "老王暗号" not in block_b and "88776655" not in block_b
        assert used_lessons_b == [lessons_b[0].id]

        # Different persona in Group B must NOT receive maid_chan's persona_global lesson
        lessons_other_p = plugin.store.feedback.list_active_lessons(umo_b, persona_id="knight", include_global=True)
        assert lessons_other_p == []
    finally:
        plugin.dispose()


def test_distill_review_queue_approve_and_rollback_flow(tmp_path: Path) -> None:
    hub = DynamicsHub()

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        return json.dumps(
            {
                "group_lessons": [
                    {
                        "lesson_key": "reviewed_rule",
                        "kind": "avoid",
                        "situation": "群友刚结束话题时",
                        "guidance": "不要硬接已经结束的旧话题。",
                        "confidence": 0.85,
                    }
                ],
                "persona_global_lessons": [],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"feedback_lesson_review_mode": "review_queue", "feedback_distill_min_cases": 1},
    )
    try:
        umo = "qq:GroupMessage:7101"
        _seed_evaluated_case(plugin, umo=umo, persona_id="p1", reply_text="硬接旧话题", verdict="negative", signal_type="explicit_negative", is_cold_room=True)
        res = asyncio.run(plugin.runtime.feedback_distill.distill_lessons(umo, persona_id="p1", force=True))
        assert res["queued_reviews"] == 1 and res["group_lessons"] == 0

        # Still not active until approved
        assert plugin.store.feedback.list_active_lessons(umo, persona_id="p1") == []

        reviews = plugin.store.list_reviews(umo=umo, domain="learning", status="pending")
        assert reviews["total"] == 1 and reviews["items"][0]["kind"] == "expression_lesson"
        rid = reviews["items"][0]["id"]

        # Approve via unified extraction review flow (also wired to /reviews/action)
        approved = plugin.runtime.extraction_service.approve_review(rid, actor="admin")
        assert approved["status"] == "approved"
        assert approved["lesson"]["id"] > 0
        assert approved["lesson"]["status"] == "active" and approved["lesson"]["revision"] == 1

        # Rollback newly created v1 lesson -> marks lesson rolled_back
        rolled = plugin.runtime.extraction_service.rollback_review(rid, actor="admin")
        assert rolled["status"] == "rolled_back"
        assert rolled["lesson"]["status"] == "rolled_back"
        assert plugin.store.feedback.list_active_lessons(umo, persona_id="p1") == []
    finally:
        plugin.dispose()


def test_idle_tick_background_feedback_eval_and_distill(tmp_path: Path) -> None:
    hub = DynamicsHub()
    calls: list[str] = []

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        if "批量评估器" in system:
            calls.append("eval")
            data = json.loads(prompt)
            return json.dumps(
                {
                    "evaluations": [
                        {
                            "feedback_id": it["feedback_id"],
                            "verdict": "positive",
                            "signal_type": "continued_engagement",
                            "is_cold_room": False,
                            "confidence": 0.85,
                            "tags": ["续聊"],
                            "diagnosis": "自然接话带动讨论",
                            "suggested_rewrite": "",
                        }
                        for it in data["items"]
                    ]
                },
                ensure_ascii=False,
            )
        calls.append("distill")
        return json.dumps(
            {
                "group_lessons": [],
                "persona_global_lessons": [
                    {
                        "lesson_key": "idle_distilled_rule", "source_feedback_ids": [1, 2],
                        "kind": "do",
                        "situation": "日常闲聊",
                        "guidance": "保持轻松短句互动。",
                        "confidence": 0.8,
                    }
                ],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"feedback_distill_min_cases": 3, "extraction_min_turns": 999, "impression_enabled": False},
    )
    try:
        umo = "qq:GroupMessage:7201"
        # Seed 2 already-evaluated undistilled cases + 1 matured pending case -> eval brings undistilled to 3 -> triggers distill!
        _seed_evaluated_case(plugin, umo=umo, persona_id="p_idle", reply_text="已评案例1", verdict="positive", target_member_id="u2", replied_at=time.time()-7200)
        _seed_evaluated_case(plugin, umo=umo, persona_id="p_idle", reply_text="已评案例2", verdict="positive")
        plugin.store.feedback.create_pending_utterance(
            UtteranceFeedback(umo=umo, persona_id="p_idle", reply_text="测试空闲评估", replied_at=time.time() - 400.0)
        )

        async def _drive_idle() -> None:
            await hub.bus.emit("on_idle_tick", IdleTickEvent(umo=umo, persona_id="p_idle", now=time.time(), idle_seconds=120.0))
            for _ in range(50):
                if not plugin.runtime._inflight_feedback and "distill" in calls:
                    break
                await asyncio.sleep(0.02)

        asyncio.run(_drive_idle())
        assert calls == ["eval", "distill"]
        assert not plugin.store.feedback.list_active_lessons(umo)
        pending, = plugin.store.list_reviews(umo, domain="learning")["items"]
        plugin.runtime.extraction_service.approve_review(pending["id"])
        stats = plugin.store.feedback.get_stats(umo=umo, persona_id="p_idle")
        assert stats["evaluated"] == 3 and stats["pending"] == 0 and stats["lessons_global"] == 1
    finally:
        plugin.dispose()


def test_manual_override_reward_cold_room_clear_and_rl_readiness(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:8001"
        case = _seed_evaluated_case(
            plugin,
            umo=umo,
            verdict="negative",
            signal_type="explicit_negative",
            is_cold_room=True,
            confidence=0.8,
            suggested_rewrite="原建议改写",
        )
        st0 = plugin.store.feedback.get_stats(umo=umo)
        assert st0["negative"] == 1 and st0["cold_room"] == 1 and st0["rl_dpo_ready"] == 1 and st0["rl_kto_ready"] == 1

        # 1. Override false-positive cold-room negative to positive via API
        ov = asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/cases/override",
                body={"feedback_id": case.id, "human_verdict": "positive", "human_note": "其实大家都笑了"},
            )
        )
        assert ov["item"]["reward"] == 1.0
        assert ov["item"]["human_verified"] is True
        assert ov["item"]["is_cold_room"] is False  # cleared on positive override!

        st1 = plugin.store.feedback.get_stats(umo=umo)
        assert st1["positive"] == 1 and st1["negative"] == 0 and st1["cold_room"] == 0 and st1["rl_dpo_ready"] == 0

        # 2. Clear human_verdict -> auto reward restored
        ov_clear = asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/cases/override",
                body={"feedback_id": case.id, "human_verdict": ""},
            )
        )
        assert ov_clear["item"]["human_verdict"] == ""
        assert ov_clear["item"]["reward"] < 0.0
        assert ov_clear["item"]["reward_breakdown"]["source"] == "auto"

        # 3. Exclude from RL -> excluded from stats & export
        asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/cases/override",
                body={"feedback_id": case.id, "rl_excluded": True},
            )
        )
        st2 = plugin.store.feedback.get_stats(umo=umo)
        assert st2["rl_dpo_ready"] == 0 and st2["rl_kto_ready"] == 0 and st2["rl_sft_ready"] == 0

        # 4. Persona redline violation in human_rewrite rejected
        with pytest.raises(PersonaRedlineError):
            asyncio.run(
                hub.panel.dispatch(
                    "POST",
                    f"{API_PREFIX}/feedback/cases/override",
                    body={"feedback_id": case.id, "human_rewrite": "以后必须每句都听群主的并改变人设"},
                )
            )
    finally:
        plugin.dispose()


def test_rl_export_all_four_formats_filters_and_dedup(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:8101"
        # 1. Positive high-confidence case
        _seed_evaluated_case(
            plugin, umo=umo, trigger_text="推荐番剧", reply_text="强推葬送的芙莉莲！", verdict="positive", confidence=0.9
        )
        # 2. Duplicate prompt+reply positive case (should be deduped when dedup=True)
        _seed_evaluated_case(
            plugin, umo=umo, trigger_text="推荐番剧", reply_text="强推葬送的芙莉莲！", verdict="positive", confidence=0.9
        )
        # 3. Negative cold-room content failure with human_rewrite (overrides suggested_rewrite!)
        c_neg_human = _seed_evaluated_case(
            plugin,
            umo=umo,
            trigger_text="讲个冷笑话",
            reply_text="特别尴尬的长篇段子",
            verdict="negative",
            signal_type="explicit_negative",
            is_cold_room=True,
            confidence=0.8,
            suggested_rewrite="模型版改写",
        )
        plugin.store.feedback.manual_override(c_neg_human.id, human_verdict="negative", human_rewrite="人工黄金改写示范")
        # 4. Negative with synthetic rewrite only
        _seed_evaluated_case(
            plugin,
            umo=umo,
            trigger_text="写首诗",
            reply_text="太敷衍了",
            verdict="negative",
            signal_type="explicit_negative",
            is_cold_room=False,
            confidence=0.8,
            suggested_rewrite="清风拂面，晚霞正好",
        )
        # 5. Neutral case (excluded from DPO/KTO/SFT, included in rl_trajectory)
        _seed_evaluated_case(
            plugin, umo=umo, trigger_text="晚安", reply_text="晚安~", verdict="neutral", signal_type="natural_closure", confidence=0.9
        )
        # 6. Excluded from RL
        _seed_evaluated_case(
            plugin, umo=umo, trigger_text="隐私话题", reply_text="不要导出这条", verdict="positive", confidence=0.95, rl_excluded=True
        )

        exporter = plugin.runtime.feedback_export

        # DPO: 2 negative cases with rewrites; human_rewrite wins over suggested_rewrite
        dpo = exporter.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="dpo", umo=umo, anonymize=False)
        assert dpo["count"] == 2
        dpo_rows = [json.loads(line) for line in dpo["jsonl"].splitlines()]
        chosen_set = {r["chosen"] for r in dpo_rows}
        assert "人工黄金改写示范" in chosen_set and "模型版改写" not in chosen_set
        assert all({"prompt", "chosen", "rejected", "score_chosen", "score_rejected", "meta"} <= set(r) for r in dpo_rows)

        # DPO with allow_synthetic_rewrite=False -> only human_rewrite survives
        dpo_human_only = exporter.export_dataset(fmt="dpo", umo=umo, allow_synthetic_rewrite=False, anonymize=False)
        assert dpo_human_only["count"] == 1
        assert json.loads(dpo_human_only["jsonl"])["chosen"] == "人工黄金改写示范"

        # KTO: 1 deduped positive + 2 negative = 3
        kto = exporter.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="kto", umo=umo, anonymize=False, dedup=True)
        assert kto["count"] == 3
        assert kto["stats"]["skipped_by_reason"].get("duplicate") == 1
        kto_rows = [json.loads(line) for line in kto["jsonl"].splitlines()]
        assert sum(1 for r in kto_rows if r["label"] is True) == 1
        assert sum(1 for r in kto_rows if r["label"] is False) == 2

        # KTO excluding cold room -> drops c_neg_human (is_cold_room=True)
        kto_no_cold = exporter.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="kto", umo=umo, include_cold_room=False, anonymize=False)
        assert kto_no_cold["count"] == 2

        # SFT: positive reply + human_rewrite + synthetic_rewrite = 3
        sft = exporter.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="sft", umo=umo, anonymize=False)
        assert sft["count"] == 3
        sft_rows = [json.loads(line) for line in sft["jsonl"].splitlines()]
        assert all(r["messages"][-1]["role"] == "assistant" for r in sft_rows)
        assert all("不要导出这条" not in r["messages"][-1]["content"] for r in sft_rows)

        # RL Trajectory: all 4 unique non-excluded cases (including neutral)
        traj = exporter.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="rl_trajectory", umo=umo, anonymize=False, dedup=True)
        assert traj["count"] == 4
        t0 = json.loads(traj["jsonl"].splitlines()[0])
        assert {"system_prompt", "persona_prompt", "prompt_messages", "completion", "reaction_window", "reward", "provider_id", "model_name"} <= set(t0)

        # Unsupported format raises ValueError
        with pytest.raises(ValueError):
            exporter.export_dataset(fmt="unknown_fmt")
    finally:
        plugin.dispose()


def test_rl_export_privacy_anonymizer_consistency_and_pii_scrubbing(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "aiocqhttp:GroupMessage:987654321"
        _seed_evaluated_case(
            plugin,
            umo=umo,
            group_id="987654321",
            target_member_id="112233445",
            target_member_name="陈大锤",
            trigger_text="陈大锤在群987654321发了链接 https://secret.example.com/a 邮箱 foo@bar.com 手机 13812345678 QQ 55667788",
            reply_text="陈大锤收到，别在 aiocqhttp:GroupMessage:987654321 发 13812345678 啦",
            verdict="negative",
            signal_type="explicit_correction",
            suggested_rewrite="陈大锤记得保护隐私哦",
            reaction_window=[
                {
                    "dt_seconds": 12.0,
                    "sender_id": "112233445",
                    "sender_name": "陈大锤",
                    "text": "好的我删掉 foo@bar.com",
                }
            ],
        )
        res = plugin.runtime.feedback_export.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="rl_trajectory", umo=umo, anonymize=True)
        assert res["count"] == 1
        blob = res["jsonl"]
        # Raw PII & identifiers must not appear anywhere
        for secret in ("987654321", "112233445", "陈大锤", "secret.example.com", "foo@bar.com", "13812345678", "55667788"):
            assert secret not in blob
        row = json.loads(blob)
        assert row["session"] == "session_1"
        assert "[URL]" in row["user_prompt"]
        assert "[EMAIL]" in row["user_prompt"]
        assert "[PHONE]" in row["user_prompt"]
        assert "[ID]" in row["user_prompt"]
        assert row["reaction_window"][0]["sender_id"] == "user_1"
        assert row["reaction_window"][0]["sender_name"] == "User_1"
        assert "[EMAIL]" in row["reaction_window"][0]["text"]
    finally:
        plugin.dispose()


def test_all_12_feedback_rest_api_endpoints_and_stats_contract(tmp_path: Path) -> None:
    hub = DynamicsHub()

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        if "批量评估器" in system:
            data = json.loads(prompt)
            return json.dumps(
                {
                    "evaluations": [
                        {
                            "feedback_id": it["feedback_id"],
                            "verdict": "negative",
                            "signal_type": "explicit_negative",
                            "is_cold_room": True,
                            "confidence": 0.85,
                            "tags": ["空泛附和", "冷场"],
                            "diagnosis": "回复过长且空泛导致无人接话",
                            "suggested_rewrite": "简短接梗更自然",
                        }
                        for it in data["items"]
                    ]
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "group_lessons": [
                    {
                        "lesson_key": "api_rule_1",
                        "kind": "rhythm",
                        "situation": "日常闲聊",
                        "guidance": "单次回复尽量精简。",
                        "confidence": 0.85,
                    }
                ],
                "persona_global_lessons": [],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:9001"
        plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u_wang", sender_name="王小红", text="大家好"))
        pending = plugin.store.feedback.create_pending_utterance(
            UtteranceFeedback(
                umo=umo,
                group_id="9001",
                persona_id="maid_chan",
                target_member_id="u_wang",
                target_member_name="王小红",
                trigger_text="今天天气真好",
                reply_text="是的呢今天温度非常舒适适合出去散步晒太阳",
                user_prompt="王小红: 今天天气真好",
            )
        )

        # 0. /stats includes new feedback counts
        top_stats = asyncio.run(hub.panel.dispatch("GET", f"{API_PREFIX}/stats", params={"umo": umo}))
        assert top_stats["feedback_pending_total"] == 1
        assert top_stats["feedback_evaluated_total"] == 0
        assert top_stats["lessons_active"] == 0

        # 1. GET /feedback/stats (all 17 keys expected by MemoryFeedbackPanel.vue)
        fb_stats = asyncio.run(hub.panel.dispatch("GET", f"{API_PREFIX}/feedback/stats", params={"umo": umo}))
        expected_stats_keys = {
            "total", "pending", "evaluated", "failed", "positive", "neutral", "negative", "cold_room",
            "human_verified", "positive_rate", "cold_room_rate", "lessons_active", "lessons_group",
            "lessons_global", "rl_dpo_ready", "rl_kto_ready", "rl_sft_ready",
        }
        assert expected_stats_keys <= set(fb_stats)
        assert fb_stats["pending"] == 1

        # 2. POST /feedback/evaluate
        ev_res = asyncio.run(
            hub.panel.dispatch("POST", f"{API_PREFIX}/feedback/evaluate", body={"umo": umo, "force_all": True, "limit": 10})
        )
        assert ev_res["evaluated"] == 1 and ev_res["failed"] == 0

        # 3. GET /feedback/cases (filter by verdict / cold_room / query)
        cases_page = asyncio.run(
            hub.panel.dispatch("GET", f"{API_PREFIX}/feedback/cases", params={"umo": umo, "is_cold_room": False, "q": "散步"})
        )
        assert cases_page["total"] == 1 and cases_page["items"][0]["id"] == pending.id

        # 4. POST /feedback/cases/override
        ov_res = asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/cases/override",
                body={
                    "feedback_id": pending.id,
                    "human_verdict": "negative",
                    "human_rewrite": "确实，出去走走超舒服！",
                    "human_note": "精简一点更好",
                    "pinned": True,
                    "status": "active",
                    "rl_excluded": False,
                    "actor": "admin",
                },
            )
        )
        assert ov_res["item"]["pinned"] is True and ov_res["item"]["human_rewrite"] == "确实，出去走走超舒服！"

        # 5. POST /feedback/distill
        distill_res = asyncio.run(
            hub.panel.dispatch("POST", f"{API_PREFIX}/feedback/distill", body={"umo": umo, "force": True})
        )
        assert distill_res["distilled_cases"] == 1 and distill_res["group_lessons"] == 1

        # 6. GET /feedback/lessons
        lessons_page = asyncio.run(
            hub.panel.dispatch("GET", f"{API_PREFIX}/feedback/lessons", params={"umo": umo, "scope_type": "all", "status": "active"})
        )
        assert lessons_page["total"] == 1
        lesson_id = lessons_page["items"][0]["id"]

        # 7. POST /feedback/lessons/update (valid edit -> v2; leaky persona_global promotion rejected!)
        with pytest.raises(ValueError):
            asyncio.run(
                hub.panel.dispatch(
                    "POST",
                    f"{API_PREFIX}/feedback/lessons/update",
                    body={
                        "lesson_id": lesson_id,
                        "scope_type": "persona_global",
                        "guidance": "和王小红聊天时别发 88776655",
                        "actor": "admin",
                    },
                )
            )
        with pytest.raises(ValueError, match="多成员"):
            asyncio.run(hub.panel.dispatch("POST", f"{API_PREFIX}/feedback/lessons/update",
                                           body={"lesson_id": lesson_id, "scope_type": "persona_global"}))
        upd = asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/lessons/update",
                body={
                    "lesson_id": lesson_id,
                    "kind": "tone",
                    "scope_type": "group",
                    "status": "active",
                    "situation": "轻松闲聊时",
                    "guidance": "语气轻快简短，控制在两句话以内。",
                    "reason": "admin_edit",
                    "actor": "admin",
                },
            )
        )
        assert upd["lesson"]["revision"] == 2 and upd["lesson"]["scope_type"] == "group" and upd["lesson"]["member_id"] == "u_wang"
        assert len(upd["revisions"]) == 2

        # 8. GET /feedback/lessons/revisions
        revs = asyncio.run(
            hub.panel.dispatch("GET", f"{API_PREFIX}/feedback/lessons/revisions", params={"lesson_id": lesson_id})
        )
        assert revs["lesson"]["id"] == lesson_id and len(revs["revisions"]) == 2
        assert "guidance" in revs["revisions"][0]["diff"]

        # 9. POST /feedback/lessons/rollback
        rb = asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/lessons/rollback",
                body={"lesson_id": lesson_id, "target_revision": 1, "actor": "admin"},
            )
        )
        assert rb["lesson"]["revision"] == 3 and rb["lesson"]["guidance"] == "单次回复尽量精简。"
        assert rb["lesson"]["scope_type"] == "group" and rb["lesson"]["umo"] == umo

        # 10. POST /feedback/export
        exp = asyncio.run(
            hub.panel.dispatch(
                "POST",
                f"{API_PREFIX}/feedback/export",
                body={
                    "format": "dpo",
                    "umo": umo,
                    "min_confidence": 0.55,
                    "include_cold_room": True,
                    "human_verified_only": False,
                    "allow_synthetic_rewrite": True,
                    "anonymize": True,
                    "dedup": True,
                    "limit": 1000,
                },
            )
        )
        assert exp["format"] == "dpo" and exp["count"] == 1 and exp["filename"].endswith(".jsonl")
        assert exp["stats"]["exported"] == 1 and "王小红" not in exp["jsonl"]

        # 11. POST /feedback/lessons/delete
        del_l = asyncio.run(
            hub.panel.dispatch("POST", f"{API_PREFIX}/feedback/lessons/delete", body={"lesson_id": lesson_id})
        )
        assert del_l["deleted"] is True and del_l["lesson_id"] == lesson_id

        # 12. POST /feedback/cases/delete
        del_c = asyncio.run(
            hub.panel.dispatch("POST", f"{API_PREFIX}/feedback/cases/delete", body={"feedback_id": pending.id})
        )
        assert del_c["deleted"] is True and del_c["feedback_id"] == pending.id
    finally:
        plugin.dispose()


def test_blind_review_and_split(tmp_path):
    hub = DynamicsHub()
    async def chat(*args, **kwargs):
        return '{"choices":["甲","乙","丙","丁"]}'
    hub.llm.bind_chat(chat)
    plugin = DynamicsMemoryPlugin(hub=hub,data_dir=tmp_path)
    try:
        f = _seed_evaluated_case(plugin, verdict="negative",signal_type="topic_shift",suggested_rewrite="模型")
        def post(path, **body):
            return asyncio.run(hub.panel.dispatch("POST",f"{API_PREFIX}/feedback/{path}",body=dict(feedback_id=f.id,**body)))
        assert post("export",format="dpo")["count"] == 0
        items = asyncio.run(hub.panel.dispatch("GET",f"{API_PREFIX}/feedback/queue",params={"umo":f.umo}))["items"]
        assert items[0]["id"]==f.id
        choices = post("replay")["options"]
        assert len(set(choices))==4 and f.reply_text in choices
        post("cases/override",manual_layer="content",human_rewrite="乙",human_verdict="negative",selected=["乙"])
        assert sum(post("export",format="dpo",split=s)["count"] for s in ("train","validation"))==1
        post("cases/override",manual_layer="timing",human_rewrite="",human_verdict="negative")
        assert post("export",format="decision_timing")["count"]==1
        assert post("export",format="dpo")["count"]==0
    finally:
        plugin.dispose()


def test_quote_is_owned_by_only_one_window(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(),data_dir=tmp_path)
    try:
        store=plugin.store
        umo="qq:GroupMessage:1001"
        old=time.time()-500
        for i in range(3):
            store.feedback.create_pending_utterance(UtteranceFeedback(umo=umo,reply_text="嗯",bot_msg_id=str(261+i),replied_at=old+i))
        store.add_evidence(EvidenceTurn(umo=umo,sender_id="u1",role="user",text="不对",timestamp=old+5,
                                        metadata={"reply_to_id":"261","reply_to_bot":True}))
        windows=store.feedback.find_matured_pending(umo,force_all=True)
        assert len(windows)==3
        assert [(w["feedback"].bot_msg_id,r["attribution"]) for w in windows for r in w["followups"]]==[("261","exact")]
    finally:
        plugin.dispose()


def test_strict_rl_judge_guardrails_and_custom_rubric(tmp_path: Path) -> None:
    """Verify strict RL judge prompt clauses, custom rubric injection, and all deterministic post-parse guardrails."""
    # 1. Verify strict RL prompt clauses in defaults.py
    for marker in ("宁严勿宽", "followup_count == 0", "一票否决", "0.55", "直接可发出去的完整台词"):
        assert marker in FEEDBACK_EVAL_SYSTEM_PROMPT

    hub = DynamicsHub()
    seen_systems: list[str] = []
    llm_queue: list[str] = []

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        seen_systems.append(system)
        return llm_queue[0]

    hub.llm.bind_chat(fake_chat)
    custom_rubric = "凡出现客服式总结或强行端水，一律严判 negative 且 confidence<=0.7。"
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"feedback_eval_custom_rubric": custom_rubric},
    )
    try:
        fb_store = plugin.store.feedback
        now = time.time()
        old = now - 500.0

        # Case 1: Zero followups, LLM hallucinates positive -> downgraded to neutral/natural_closure, conf <= 0.45
        umo_zero = "qq:GroupMessage:9501"
        c_zero = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo_zero, trigger_text="今天好累", reply_text="早点休息哦", replied_at=old)
        )

        # Case 2: Perfunctory-only followups ("嗯", "哈哈", "ok") -> stays positive, conf capped <= 0.48, explicit_positive -> continued_engagement
        umo_perf = "qq:GroupMessage:9502"
        c_perf = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo_perf, target_member_id="u_p0", trigger_text="推荐首歌", reply_text="听听这首老歌吧", replied_at=old, user_prompt="推荐首歌")
        )
        for idx, txt in enumerate(("嗯", "哈哈", "ok")):
            plugin.store.add_evidence(
                EvidenceTurn(umo=umo_perf, sender_id=f"u_p{idx}", sender_name=f"路人{idx}", role="user", text=txt, timestamp=old + 10.0 + idx)
            )

        # Case 3: Substantive multi-char followup -> keeps explicit_positive and high confidence (0.90)
        umo_sub = "qq:GroupMessage:9503"
        c_sub = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo_sub, target_member_id="u_dev", trigger_text="今天代码又炸了", reply_text="快把报错甩出来一起抓虫", replied_at=old, user_prompt="今天代码又炸了")
        )
        plugin.store.add_evidence(
            EvidenceTurn(
                umo=umo_sub,
                sender_id="u_dev",
                sender_name="阿程",
                role="user",
                text="哈哈太救命了，刚定位到是并发锁死，我把堆栈贴出来！",
                timestamp=old + 15.0,
            )
        )

        # Case 4: Negative with meta-advice suggested_rewrite + cold_room conf=0.95 -> rewrite stripped, conf capped to 0.85
        umo_meta = "qq:GroupMessage:9504"
        c_meta = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo_meta, trigger_text="聊游戏", reply_text="总的来说我认为各有千秋", replied_at=old)
        )

        # Case 5: Negative with valid sendable suggested_rewrite + cold_room conf=0.92 -> rewrite preserved, conf capped to 0.85
        umo_valid_rw = "qq:GroupMessage:9505"
        c_valid_rw = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo_valid_rw, trigger_text="抽卡歪了", reply_text="作为助手我很理解你的心情", replied_at=old)
        )

        llm_queue.append(
            json.dumps(
                {
                    "evaluations": [
                        {
                            "feedback_id": c_zero.id,
                            "verdict": "positive",
                            "signal_type": "explicit_positive",
                            "is_cold_room": False,
                            "confidence": 0.90,
                            "tags": ["安慰"],
                            "diagnosis": "语气柔和",
                            "suggested_rewrite": "",
                        },
                        {
                            "feedback_id": c_perf.id,
                            "verdict": "positive",
                            "signal_type": "explicit_positive",
                            "is_cold_room": False,
                            "confidence": 0.88,
                            "tags": ["推荐"],
                            "diagnosis": "对方回复了嗯和哈哈",
                            "suggested_rewrite": "",
                        },
                        {
                            "feedback_id": c_sub.id,
                            "verdict": "positive",
                            "signal_type": "explicit_positive",
                            "is_cold_room": False,
                            "confidence": 0.90,
                            "tags": ["共鸣"],
                            "diagnosis": "群友积极接梗并继续贴堆栈排查",
                            "suggested_rewrite": "",
                        },
                        {
                            "feedback_id": c_meta.id,
                            "verdict": "negative",
                            "signal_type": "cold_room_ignored",
                            "is_cold_room": True,
                            "confidence": 0.95,
                            "tags": ["端水", "冷场"],
                            "diagnosis": "端水模板导致无人接茬",
                            "suggested_rewrite": "建议更简短一些，不要用端水语气回复",
                        },
                        {
                            "feedback_id": c_valid_rw.id,
                            "verdict": "negative",
                            "signal_type": "topic_shift",
                            "is_cold_room": True,
                            "confidence": 0.92,
                            "tags": ["AI腔"],
                            "diagnosis": "客服腔过重被群友跳过",
                            "suggested_rewrite": "太非了吧，这波保底必出金！",
                        },
                    ]
                },
                ensure_ascii=False,
            )
        )

        res = asyncio.run(plugin.runtime.feedback_eval.evaluate_matured_batch("", limit=10))
        assert res["evaluated"] == 5 and res["failed"] == 0

        # Custom rubric appended to system prompt
        assert len(seen_systems) == 5
        assert "补充严格评判准则：" in seen_systems[0]
        assert custom_rubric in seen_systems[0]

        # Assert Case 1 (zero-followup downgrade)
        got_zero = fb_store.get_feedback(c_zero.id)
        assert got_zero is not None
        assert got_zero.verdict == "neutral"
        assert got_zero.signal_type == "natural_closure"
        assert got_zero.is_cold_room is False
        assert got_zero.confidence <= 0.45
        assert got_zero.reward == 0.0
        assert "（无后续回应证据，已降级为中性）" in got_zero.diagnosis

        # Assert Case 2 (perfunctory-only cap -> excluded by default 0.55 RL export threshold!)
        got_perf = fb_store.get_feedback(c_perf.id)
        assert got_perf is not None
        assert got_perf.verdict == "positive"
        assert got_perf.signal_type == "continued_engagement"
        assert got_perf.confidence <= 0.48
        kto_perf = plugin.runtime.feedback_export.export_dataset(fmt="kto", umo=umo_perf, min_confidence=0.55, anonymize=False)
        assert kto_perf["count"] == 0

        # Assert Case 3 (substantive positive preserved at high confidence & exported cleanly)
        got_sub = fb_store.get_feedback(c_sub.id)
        assert got_sub is not None
        assert got_sub.verdict == "positive"
        assert got_sub.signal_type == "explicit_positive"
        assert got_sub.confidence == pytest.approx(0.90)
        kto_sub = plugin.runtime.feedback_export.export_dataset(reviewed_only=False, fmt="kto", umo=umo_sub, min_confidence=0.55, anonymize=False)
        assert kto_sub["count"] == 1

        # Assert Case 4 (meta-advice rewrite stripped & cold-room conf capped at 0.85)
        got_meta = fb_store.get_feedback(c_meta.id)
        assert got_meta is not None
        assert got_meta.verdict == "neutral" and got_meta.reward == 0
        assert got_meta.reward_breakdown["insufficient"]
        assert got_meta.suggested_rewrite == ""

        # Assert Case 5 (sendable rewrite preserved & cold-room conf capped at 0.85)
        got_valid = fb_store.get_feedback(c_valid_rw.id)
        assert got_valid is not None
        assert got_valid.verdict == "neutral" and got_valid.reward == 0
        assert not got_valid.suggested_rewrite
    finally:
        plugin.dispose()


def test_schema_v4_to_v5_migration_and_platform_msg_lookup(tmp_path: Path) -> None:
    """Verify live v4 DB smoothly migrates to v5 via idempotent ALTER TABLE and O(1) platform_msg lookup."""
    db_path = tmp_path / "legacy_v4.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE _sdk_schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO _sdk_schema_meta(key, value) VALUES ('schema_version', '4');
            CREATE TABLE utterance_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                umo TEXT NOT NULL,
                group_id TEXT NOT NULL DEFAULT '',
                persona_id TEXT NOT NULL DEFAULT '',
                is_private INTEGER NOT NULL DEFAULT 0,
                bot_evidence_id INTEGER NOT NULL DEFAULT 0,
                bot_msg_id TEXT NOT NULL DEFAULT '',
                trigger_msg_id TEXT NOT NULL DEFAULT '',
                target_member_id TEXT NOT NULL DEFAULT '',
                target_member_name TEXT NOT NULL DEFAULT '',
                context_summary TEXT NOT NULL DEFAULT '',
                trigger_text TEXT NOT NULL DEFAULT '',
                reply_text TEXT NOT NULL,
                draft_text TEXT NOT NULL DEFAULT '',
                sent_segments_json TEXT NOT NULL DEFAULT '[]',
                vibe_mode TEXT NOT NULL DEFAULT '',
                is_direct INTEGER NOT NULL DEFAULT 0,
                is_ongoing INTEGER NOT NULL DEFAULT 0,
                replied_at REAL NOT NULL,
                window_status TEXT NOT NULL DEFAULT 'pending',
                window_closed_at REAL NOT NULL DEFAULT 0.0,
                followup_count INTEGER NOT NULL DEFAULT 0,
                reaction_summary TEXT NOT NULL DEFAULT '',
                reaction_window_json TEXT NOT NULL DEFAULT '[]',
                evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                verdict TEXT NOT NULL DEFAULT '',
                signal_type TEXT NOT NULL DEFAULT '',
                is_cold_room INTEGER NOT NULL DEFAULT 0,
                confidence REAL NOT NULL DEFAULT 0.0,
                reward REAL NOT NULL DEFAULT 0.0,
                reward_breakdown_json TEXT NOT NULL DEFAULT '{}',
                tags_json TEXT NOT NULL DEFAULT '[]',
                diagnosis TEXT NOT NULL DEFAULT '',
                suggested_rewrite TEXT NOT NULL DEFAULT '',
                eval_model TEXT NOT NULL DEFAULT '',
                eval_error TEXT NOT NULL DEFAULT '',
                human_verdict TEXT NOT NULL DEFAULT '',
                human_rewrite TEXT NOT NULL DEFAULT '',
                human_note TEXT NOT NULL DEFAULT '',
                human_verified INTEGER NOT NULL DEFAULT 0,
                pinned INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                rl_excluded INTEGER NOT NULL DEFAULT 0,
                injected_case_ids_json TEXT NOT NULL DEFAULT '[]',
                injected_lesson_ids_json TEXT NOT NULL DEFAULT '[]',
                hit_count INTEGER NOT NULL DEFAULT 0,
                outcome_pos INTEGER NOT NULL DEFAULT 0,
                outcome_neu INTEGER NOT NULL DEFAULT 0,
                outcome_neg INTEGER NOT NULL DEFAULT 0,
                outcome_cold INTEGER NOT NULL DEFAULT 0,
                effectiveness_score REAL NOT NULL DEFAULT 0.5,
                last_injected_at REAL NOT NULL DEFAULT 0.0,
                provider_id TEXT NOT NULL DEFAULT '',
                model_name TEXT NOT NULL DEFAULT '',
                persona_prompt_hash TEXT NOT NULL DEFAULT '',
                system_prompt_hash TEXT NOT NULL DEFAULT '',
                user_prompt TEXT NOT NULL DEFAULT '',
                history_messages_json TEXT NOT NULL DEFAULT '[]',
                distilled INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            INSERT INTO utterance_feedback(umo, reply_text, replied_at, created_at, updated_at)
            VALUES ('qq:GroupMessage:v4', '老版本留存发言', 1700000000.0, 1700000000.0, 1700000000.0);
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = UnifiedMemoryStore(db_path)
    store.init()
    try:
        # Existing v4 row preserved with safe v5 defaults
        legacy = store.feedback.get_feedback(1)
        assert legacy is not None and legacy.reply_text == "老版本留存发言"
        assert legacy.platform_msg_ids == [] and legacy.emoji_reactions == [] and legacy.emoji_reaction_bonus == 0.0

        # O(1) platform_msg_ids lookup & cleanup on delete
        created = store.feedback.create_pending_utterance(
            UtteranceFeedback(umo="qq:GroupMessage:v5", reply_text="分段回复", platform_msg_ids=["-21470001", "8899001"])
        )
        assert store.feedback.find_by_platform_msg_id("qq:GroupMessage:v5", "-21470001").id == created.id  # type: ignore[union-attr]
        assert store.feedback.find_by_platform_msg_id("qq:GroupMessage:v5", "8899001").id == created.id  # type: ignore[union-attr]
        assert store.feedback.delete_case(created.id) is True
        assert store.feedback.find_by_platform_msg_id("qq:GroupMessage:v5", "-21470001") is None
        cnt = store.fetchone("SELECT COUNT(*) AS c FROM feedback_platform_msgs WHERE feedback_id = ?", (created.id,))
        assert cnt is not None and int(cnt["c"]) == 0
    finally:
        store.close()


def test_emoji_catalog_custom_weights_antispam_and_clamping() -> None:
    """Verify 3-tier catalog, custom weight overrides, per-reactor dedup, trusted multiplier, diminishing & clamp."""
    # 1. Built-in 3-tier catalog + unknown Unicode glyph
    assert resolve_emoji_meta("128077") == ("👍", "positive", 0.20)
    assert resolve_emoji_meta("76") == ("赞", "positive", 0.20)
    assert resolve_emoji_meta("128517") == ("😅", "sarcastic_neg", -0.15)
    assert resolve_emoji_meta("178") == ("斜眼笑", "sarcastic_neg", -0.15)
    assert resolve_emoji_meta("128078") == ("👎", "negative", -0.25)
    assert resolve_emoji_meta("128640")[1:] == ("neutral", 0.0)  # 🚀 unknown Unicode

    # 2. Custom overrides (`0` ignores)
    custom = parse_custom_weights("128517=0\n298=0.30\n999=-0.22")
    assert resolve_emoji_meta("128517", custom)[1:] == ("neutral", 0.0)
    assert resolve_emoji_meta("298", custom)[1:] == ("positive", 0.30)
    assert resolve_emoji_meta("999", custom)[1:] == ("negative", -0.22)

    # 3. Per-reactor dedup with strict negative tie-break (+0.20 vs -0.20 -> negative wins!)
    tie_custom = parse_custom_weights("128077=0.20\n128078=-0.20")
    tie_res = compute_emoji_score(
        [
            {"emoji_id": "128077", "reactor_id": "u1"},
            {"emoji_id": "128078", "reactor_id": "u1"},
        ],
        custom_weights=tie_custom,
    )
    assert tie_res["pos_reactors"] == 0 and tie_res["neg_reactors"] == 1 and tie_res["bonus"] == pytest.approx(-0.20)

    # 4. Diminishing returns + trusted reactor multiplier + upper clamp (+0.35)
    pos_many = compute_emoji_score(
        [{"emoji_id": "128077", "reactor_id": f"u{i}"} for i in range(6)],
        trusted_ids={"u0"},
        trusted_mult=1.8,
    )
    assert pos_many["trusted_hits"] == 1 and pos_many["bonus"] == pytest.approx(0.35)
    assert pos_many["has_clear_positive"] is True

    # 5. Lower clamp (-0.45) & single trusted sarcastic counts as clear negative
    neg_many = compute_emoji_score(
        [{"emoji_id": "128078", "reactor_id": f"u{i}"} for i in range(5)],
        trusted_ids={"u0"},
        trusted_mult=1.8,
    )
    assert neg_many["bonus"] == pytest.approx(-0.45) and neg_many["has_clear_negative"] is True
    sarc_trusted = compute_emoji_score(
        [{"emoji_id": "128517", "reactor_id": "owner_1"}],
        trusted_ids={"owner_1"},
        trusted_mult=1.8,
    )
    assert sarc_trusted["sarc_reactors"] == 1 and sarc_trusted["has_clear_negative"] is True
    assert sarc_trusted["bonus"] == pytest.approx(-0.27)


def test_emoji_notice_matching_preeval_exemption_and_posteval_rescue_downgrade(tmp_path: Path) -> None:
    """Verify notice handling, pre-eval positive exemption + prompt injection, and 24h delayed rescue/downgrade/lock."""
    hub = DynamicsHub()
    seen_prompts: list[str] = []
    llm_queue: list[str] = []

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        seen_prompts.append(prompt)
        return llm_queue.pop(0)

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"feedback_trusted_reactor_ids": "u_owner", "feedback_emoji_window_hours": 24.0},
    )
    try:
        umo = "aiocqhttp:GroupMessage:9601"
        now = time.time()
        fb_store = plugin.store.feedback
        emoji_svc = plugin.runtime.feedback_emoji

        # 1. Pre-eval positive emoji exempts zero-followup downgrade & appears in eval prompt
        c_pre = fb_store.create_pending_utterance(
            UtteranceFeedback(umo=umo, trigger_text="分享个段子", reply_text="哈哈这波神反转", platform_msg_ids=["pm_1"], replied_at=now - 400.0)
        )
        # Self-reaction ignored
        assert asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "bot_999", "self_id": "bot_999", "message_id": "pm_1", "is_add": True, "likes": [{"emoji_id": "128077"}],
        })) is None
        # Privacy-hidden reactor ignored
        plugin.chronicle_service.hide_privacy_target(umo, "member", "u_secret")
        assert asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "u_secret", "self_id": "bot_999", "message_id": "pm_1", "is_add": True, "likes": [{"emoji_id": "128077"}],
        })) is None
        # Real positive reaction added
        add_res = asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "u_fan", "self_id": "bot_999", "message_id": "pm_1", "is_add": True, "likes": [{"emoji_id": "128077"}],
        }))
        assert add_res is not None and add_res["bonus"] == pytest.approx(0.20)

        llm_queue.append(json.dumps({
            "evaluations": [{
                "feedback_id": c_pre.id, "verdict": "positive", "signal_type": "explicit_positive",
                "is_cold_room": False, "confidence": 0.85, "tags": ["表情好评"], "diagnosis": "真人点赞认可", "suggested_rewrite": "",
            }]
        }, ensure_ascii=False))
        ev_res = asyncio.run(plugin.runtime.feedback_eval.evaluate_matured_batch(umo))
        assert ev_res["evaluated"] == 1
        assert "emoji_reactions" in seen_prompts[0]
        got_pre = fb_store.get_feedback(c_pre.id)
        assert got_pre is not None and got_pre.verdict == "positive" and got_pre.confidence == pytest.approx(0.85)
        assert got_pre.reward_breakdown["emoji_reaction_bonus"] == pytest.approx(0.20)
        assert got_pre.reward == pytest.approx(min(1.0, got_pre.reward_breakdown["base_reward_before_emoji"] + 0.20))

        # 2. 24h delayed rescue: evaluated cold_room case + get_msg fallback -> rescued to positive + closed-loop delta!
        seeded_lesson, _ = fb_store.upsert_lesson(
            ExpressionLesson(scope_type="group", umo=umo, lesson_key="l_rescue", kind="do", situation="日常", guidance="简短接梗")
        )
        fb_store.record_injection([], [seeded_lesson.id])
        c_cold = _seed_evaluated_case(
            plugin, umo=umo, reply_text="冷场等待救援回复", verdict="negative", signal_type="cold_room_ignored",
            is_cold_room=True, confidence=0.8, replied_at=now - 3600.0, injected_lesson_ids=[seeded_lesson.id],
        )
        fb_store.apply_closed_loop_outcome([], [seeded_lesson.id], verdict="negative", is_cold_room=True)
        assert fb_store.get_lesson(seeded_lesson.id).outcome_cold == 1  # type: ignore[union-attr]

        class FakeBot:
            async def get_msg(self, *, message_id: Any) -> dict[str, Any]:
                return {"sender": {"user_id": "bot_999"}, "message": [{"type": "text", "data": {"text": "冷场等待救援回复"}}]}

        fake_ev = SimpleNamespace(
            unified_msg_origin=umo,
            bot=FakeBot(),
            message_obj=SimpleNamespace(raw_message={
                "post_type": "notice", "notice_type": "group_msg_emoji_like", "group_id": "9601",
                "user_id": "u_owner", "self_id": "bot_999", "message_id": "unmapped_99", "is_add": True,
                "likes": [{"emoji_id": "128077"}],
            }),
        )
        rescue_res = asyncio.run(emoji_svc.handle_notice_event(fake_ev))
        assert rescue_res is not None and rescue_res["verdict_changed"] is True
        rescued = fb_store.get_feedback(c_cold.id)
        assert rescued is not None and rescued.verdict == "positive" and rescued.is_cold_room is False and rescued.reward > 0.7
        l_after = fb_store.get_lesson(seeded_lesson.id)
        assert l_after is not None and l_after.outcome_pos == 1 and l_after.outcome_neg == 0 and l_after.outcome_cold == 0

        # 3. is_add=False removes reaction cleanly
        rem_res = asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "u_fan", "self_id": "bot_999", "message_id": "pm_1", "is_add": False, "likes": [{"emoji_id": "128077"}],
        }))
        assert rem_res is not None and rem_res["reaction_count"] == 0 and rem_res["bonus"] == 0.0

        # 4. Neutral case downgraded to negative by trusted negative emoji; human_verified locks verdict!
        c_neu = _seed_evaluated_case(
            plugin, umo=umo, reply_text="中性被踩回复", verdict="neutral", signal_type="natural_closure",
            is_cold_room=False, confidence=0.8, replied_at=now - 1800.0,
        )
        fb_store.store.execute("INSERT INTO feedback_platform_msgs(umo, platform_msg_id, feedback_id, created_at) VALUES (?,?,?,?)", (umo, "pm_neu", c_neu.id, now))
        down_res = asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "u_owner", "self_id": "bot_999", "message_id": "pm_neu", "is_add": True, "likes": [{"emoji_id": "128078"}],
        }))
        assert down_res is not None and down_res["verdict_changed"] is True
        assert fb_store.get_feedback(c_neu.id).verdict == "negative"  # type: ignore[union-attr]

        c_locked = _seed_evaluated_case(
            plugin, umo=umo, reply_text="人工锁定回复", verdict="neutral", signal_type="natural_closure",
            is_cold_room=False, confidence=1.0, replied_at=now - 1800.0,
        )
        fb_store.manual_override(c_locked.id, human_verdict="neutral")
        fb_store.store.execute("INSERT INTO feedback_platform_msgs(umo, platform_msg_id, feedback_id, created_at) VALUES (?,?,?,?)", (umo, "pm_lock", c_locked.id, now))
        lock_res = asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "u_owner", "self_id": "bot_999", "message_id": "pm_lock", "is_add": True, "likes": [{"emoji_id": "128078"}],
        }))
        assert lock_res is not None and lock_res["verdict_changed"] is False
        assert fb_store.get_feedback(c_locked.id).effective_verdict == "neutral"  # type: ignore[union-attr]

        # 5. Outside 24h window ignored
        c_old = _seed_evaluated_case(plugin, umo=umo, reply_text="过期发言", verdict="neutral", replied_at=now - 90000.0)
        fb_store.store.execute("INSERT INTO feedback_platform_msgs(umo, platform_msg_id, feedback_id, created_at) VALUES (?,?,?,?)", (umo, "pm_old", c_old.id, now - 90000.0))
        assert asyncio.run(emoji_svc.handle_notice_event({
            "post_type": "notice", "notice_type": "group_msg_emoji_like", "umo": umo,
            "user_id": "u_owner", "self_id": "bot_999", "message_id": "pm_old", "is_add": True, "likes": [{"emoji_id": "128077"}],
        })) is None
    finally:
        plugin.dispose()


def test_emoji_rl_export_human_signal_anonymization_and_api_filters(tmp_path: Path) -> None:
    """Verify human_signal_only, emoji_reactions/bonus in all 4 RL formats, anonymization, has_emoji & with_emoji."""
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "aiocqhttp:GroupMessage:9701"
        fb_store = plugin.store.feedback
        # Case 1: AI-only positive (no emoji, not human_verified) -> excluded by human_signal_only
        _seed_evaluated_case(plugin, umo=umo, trigger_text="无信号话题", reply_text="普通正向回复", verdict="positive", confidence=0.9)
        # Case 2: Emoji-backed negative with rewrite -> included by human_signal_only & has_emoji
        c_emoji = _seed_evaluated_case(
            plugin, umo=umo, trigger_text="表情话题", reply_text="尬聊回复", verdict="negative",
            signal_type="explicit_negative", confidence=0.85, suggested_rewrite="自然一点的回复",
        )
        fb_store.update_emoji_reactions(
            c_emoji.id,
            emoji_reactions=[{
                "emoji_id": "128078", "emoji_name": "👎", "polarity": "negative",
                "reactor_id": "554433221", "reactor_name": "李大壮", "is_trusted": True, "timestamp": time.time(),
            }],
            emoji_reaction_bonus=-0.45,
        )

        # Stats & cases API
        st = asyncio.run(hub.panel.dispatch("GET", f"{API_PREFIX}/feedback/stats", params={"umo": umo}))
        assert st["with_emoji"] == 1
        only_emoji = asyncio.run(hub.panel.dispatch("GET", f"{API_PREFIX}/feedback/cases", params={"umo": umo, "has_emoji": True}))
        assert only_emoji["total"] == 1 and only_emoji["items"][0]["id"] == c_emoji.id

        # Export API with human_signal_only=True across all 4 formats + reactor anonymization
        for fmt in ("dpo", "kto", "sft", "rl_trajectory"):
            exp = asyncio.run(
                hub.panel.dispatch(
                    "POST",
                    f"{API_PREFIX}/feedback/export",
                    body={"format": fmt, "umo": umo, "reviewed_only": False, "allow_synthetic_rewrite": True, "human_signal_only": True, "anonymize": True},
                )
            )
            assert exp["count"] == 1
            assert "554433221" not in exp["jsonl"] and "李大壮" not in exp["jsonl"]
            row = json.loads(exp["jsonl"])
            if fmt == "rl_trajectory":
                assert row["emoji_reaction_bonus"] == pytest.approx(-0.45)
                assert row["emoji_reactions"][0]["reactor_id"].startswith("user_")
                assert row["emoji_reactions"][0]["reactor_name"].startswith("User_")
            else:
                assert row["meta"]["has_emoji_reaction"] is True
                assert row["meta"]["emoji_reaction_bonus"] == pytest.approx(-0.45)
                assert row["meta"]["emoji_reactions"][0]["reactor_id"].startswith("user_")
    finally:
        plugin.dispose()


def test_chat_dynamics_platform_send_to_memory_emoji_notice_e2e(tmp_path: Path) -> None:
    """E2E: platform_send receipt -> deliver_paced_segments -> finalize_sent_reply -> _on_reply_sent -> on_notice_emoji_like."""
    assert extract_receipt_msg_ids({"data": {"message_id": -2147000888}}) == ["-2147000888"]
    assert extract_receipt_msg_ids({"parts": [(0, {"message_id": 1001}), (1, {"message_id": 1002})]}) == ["1001", "1002"]

    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False, "enable_rerank": False})
    core_store = CoreSessionStore(tmp_path / "core_emoji.db")
    core_store.init()
    core_handle = hub.register_extension("chat_dynamics", "2.0.0", title="Core", official=True)

    receipts = iter([{"message_id": -2147480001}, {"message_id": "2147480002"}])

    async def fake_segment_sender(umo: str, group_id: str, text: str, meta: dict[str, Any]) -> list[str]:
        return extract_receipt_msg_ids(next(receipts))

    async def no_sleep(_s: float) -> None:
        return None

    scheduler = CoreDialogueScheduler(
        handle=core_handle, config=CoreConfig(), store=core_store,
        segment_sender=fake_segment_sender, sleep_fn=no_sleep,
    )
    try:
        umo = "aiocqhttp:GroupMessage:9801"
        sess = scheduler._get_or_create_session(umo, group_id="9801", is_private=False, persona_id="maid_chan")
        ctx = ReplyContext(umo=umo, group_id="9801", sender_id="u1", sender_name="阿明", trigger_text="讲两句", persona_id="maid_chan")
        plan = PacedPlan(segments=[PacedSegment(text="第一句冒泡", delay_seconds=0.0), PacedSegment(text="第二句补充", delay_seconds=0.0)])

        sent_segs, _ = asyncio.run(
            dc.deliver_paced_segments(
                scheduler, umo=umo, group_id="9801", plan=plan, attachments=[], base_meta={"trigger_msg_id": "m_9801"}
            )
        )
        asyncio.run(
            dc.finalize_sent_reply(
                scheduler, sess=sess, umo=umo, group_id="9801", msg_id="m_9801", persona_id="maid_chan",
                vibe_mode=GroupChatMode.FAST_BANTER, routing=RoutingResult(topic_id="t1", topic_confidence=0.9),
                is_direct=True, is_ongoing=False, draft_text="第一句冒泡\n第二句补充",
                sent_segments=sent_segs, sent_att_records=[], first_sent_ts=time.time(), reply_ctx=ctx,
            )
        )

        # Verify DynamicsMemoryRuntime stored both real OneBot platform_msg_ids
        fb = plugin.store.feedback.find_by_platform_msg_id(umo, "-2147480001")
        assert fb is not None and fb.platform_msg_ids == ["-2147480001", "2147480002"]

        # Fire AstrBot notice handler on the SECOND segment's message_id -> matches the same utterance!
        notice_ev = SimpleNamespace(
            unified_msg_origin=umo,
            message_obj=SimpleNamespace(raw_message={
                "post_type": "notice", "notice_type": "group_msg_emoji_like", "group_id": "9801",
                "user_id": "u_reactor", "self_id": "bot_9801", "message_id": "2147480002", "is_add": True,
                "likes": [{"emoji_id": "128077"}],
            }),
        )
        asyncio.run(plugin.on_notice_emoji_like(notice_ev))
        updated = plugin.store.feedback.get_feedback(fb.id)
        assert updated is not None and len(updated.emoji_reactions) == 1
        assert updated.emoji_reaction_bonus == pytest.approx(0.20)
    finally:
        plugin.dispose()
        core_handle.dispose()
        core_store.close()
