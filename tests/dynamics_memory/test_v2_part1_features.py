"""Comprehensive unit tests for AstrBot Dynamics v2 Part 1 memory & feedback features."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import DynamicsHub, IdleTickEvent, ReplyContext, ReplySentEvent, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, ExpressionLesson, MemoryRecord, UtteranceFeedback
from dynamics_memory.services.feedback_utils import compact_user_prompt, is_timing_miss
from dynamics_memory.services.followup_queue import CORE_OUTREACH_DISPATCH_PATH
from dynamics_memory.services.text_utils import index_text


@dataclass
class _MockDecisionInput:
    umo: str
    group_id: str
    user_id: str
    sender_name: str
    text: str
    persona_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    context_blocks: dict[str, Any] = field(default_factory=dict)


def _seed_eval(
    plugin: DynamicsMemoryPlugin,
    *,
    umo: str,
    persona_id: str = "p1",
    verdict: str = "negative",
    signal_type: str = "cold_room_ignored",
    is_cold_room: bool = True,
    tags: list[str] | None = None,
    confidence: float = 0.85,
    trigger_text: str = "触发语",
    reply_text: str = "Bot回复内容",
    suggested_rewrite: str = "更好回复",
    emoji_reactions: list[dict[str, Any]] | None = None,
    emoji_bonus: float = 0.0,
    replied_at: float | None = None,
    user_prompt: str = "",
) -> UtteranceFeedback:
    now = time.time() - 600.0 if replied_at is None else replied_at
    fb = plugin.store.feedback.create_pending_utterance(
        UtteranceFeedback(
            umo=umo,
            group_id=umo.rsplit(":", 1)[-1],
            target_member_id="u1", persona_id=persona_id,
            trigger_text=trigger_text,
            reply_text=reply_text,
            sent_segments=[reply_text],
            replied_at=now,
            user_prompt=user_prompt or f"[Current Turn] 小明: {trigger_text}",
        )
    )
    saved = plugin.store.feedback.save_evaluation(
        fb.id,
        verdict=verdict,
        signal_type=signal_type,
        is_cold_room=is_cold_room,
        confidence=confidence,
        reward=-0.6 if verdict == "negative" else 0.8,
        reward_breakdown={"verdict": verdict, "signal_type": signal_type},
        tags=list(tags or []),
        diagnosis="测试诊断",
        suggested_rewrite=suggested_rewrite,
        eval_model="test",
        followup_count=1,
        reaction_summary="测试",
        reaction_window=[],
        evidence_ids=[],
        window_closed_at=now + 120.0,
    )
    assert saved is not None
    if emoji_reactions is not None or emoji_bonus != 0.0:
        saved = plugin.store.feedback.update_emoji_reactions(
            fb.id, emoji_reactions=emoji_reactions or [], emoji_reaction_bonus=emoji_bonus
        )
        assert saved is not None
    return saved


# ---- 1. user_prompt Structured Head+Tail Preservation ----------------------


def test_user_prompt_compaction_preserves_current_turn_and_recent_history(tmp_path: Path) -> None:
    huge_memory = "[memory]\n" + "\n".join(f"- 历史记忆条目 {i}：" + ("详细背景内容" * 18) for i in range(45))
    recent_turns = "[Recent Conversation]\n" + "\n".join(
        f"群友{i}: 第{i}轮对话内容，讨论游戏和日常安排" for i in range(1, 16)
    )
    quoted = "[Quoted 小林] 你上次玩的是尖塔一吧"
    current = "[Current Turn] 阿明: 我说的是杀戮尖塔二代，今晚一起冲塔吗？"
    raw_prompt = f"[member_impression]\n阿明：爱玩肉鸽。\n\n{huge_memory}\n\n{recent_turns}\n\n{quoted}\n{current}"
    assert len(raw_prompt) > 5500

    compacted = compact_user_prompt(raw_prompt, max_chars=4000)
    assert len(compacted) <= 4000
    assert current in compacted
    assert quoted in compacted
    assert "群友15: 第15轮对话内容" in compacted
    assert compacted.endswith(current)

    # Verify end-to-end record_bot_reply -> KTO export preserves [Current Turn]
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:2001"
        ev = ReplySentEvent(
            umo=umo,
            group_id="2001",
            reply_text="走起，今晚九点开打！",
            segments=["走起，今晚九点开打！"],
            persona_id="p1",
            metadata={
                "trigger_sender_id": "u_aming",
                "trigger_sender_name": "阿明",
                "trigger_text": "我说的是杀戮尖塔二代，今晚一起冲塔吗？",
                "rl_rollout": {"user_prompt": raw_prompt, "system_prompt": "你是活泼群友。"},
            },
        )
        # The export requires the actual delivery evidence, not a dangling synthetic ID.
        reply = plugin.store.add_evidence(EvidenceTurn(
            umo=umo, sender_id="bot", role="assistant", text=ev.reply_text, persona_id=ev.persona_id,
        ))
        rec = plugin.runtime.feedback_eval.record_bot_reply(ev, bot_evidence_id=reply.id)
        assert rec is not None
        assert len(rec.user_prompt) <= 4000
        assert "[Current Turn] 阿明: 我说的是杀戮尖塔二代" in rec.user_prompt

        plugin.store.feedback.save_evaluation(
            rec.id, verdict="positive", signal_type="explicit_positive", is_cold_room=False, confidence=0.9,
            reward=0.85, reward_breakdown={}, tags=["接梗自然"], diagnosis="互动好", suggested_rewrite="",
            eval_model="test", followup_count=2, reaction_summary="好评", reaction_window=[], evidence_ids=[], window_closed_at=time.time(),
        )
        kto = plugin.runtime.feedback_export.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="kto", umo=umo, anonymize=False)
        assert kto["count"] == 1
        row = json.loads(kto["jsonl"])
        assert any("[Current Turn] 阿明: 我说的是杀戮尖塔二代" in m["content"] for m in row["prompt"])
    finally:
        plugin.dispose()


# ---- 2. Timing-vs-Content Split & ExpressionLesson Anti-Pollution ----------


def test_timing_miss_split_from_distillation_and_reply_rl_exports(tmp_path: Path) -> None:
    hub = DynamicsHub()
    distill_inputs: list[dict[str, Any]] = []

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        distill_inputs.append(json.loads(prompt))
        return json.dumps(
            {
                "group_lessons": [
                    {
                        "lesson_key": "no_ai_speak",
                        "kind": "avoid",
                        "situation": "日常接话",
                        "guidance": "避免使用客服腔和机械复读。",
                        "confidence": 0.85,
                    }
                ],
                "persona_global_lessons": [],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"feedback_distill_min_cases": 1})
    try:
        umo = "qq:GroupMessage:2002"
        # 1. Pure timing misses: cold_room_ignored, topic_shift, 不应插话 tag
        tm1 = _seed_eval(plugin, umo=umo, signal_type="cold_room_ignored", is_cold_room=True, tags=["冷场"], reply_text="强行插话1")
        tm2 = _seed_eval(plugin, umo=umo, signal_type="topic_shift", is_cold_room=True, tags=[], reply_text="强行插话2")
        tm3 = _seed_eval(plugin, umo=umo, signal_type="explicit_negative", is_cold_room=False, tags=["不应插话"], reply_text="私约摇人插话")
        assert is_timing_miss(tm1) and is_timing_miss(tm2) and is_timing_miss(tm3)

        # Distill when ONLY timing_miss cases exist -> LLM MUST NOT be called!
        d_only_tm = asyncio.run(plugin.runtime.feedback_distill.distill_lessons(umo, persona_id="p1", force=True))
        assert d_only_tm["distilled_cases"] == 0
        assert d_only_tm["timing_miss_skipped"] == 3
        assert d_only_tm["skipped_reason"] == "only_timing_miss"
        assert len(distill_inputs) == 0

        # 2. Content/style mistakes: explicit_correction, AI腔, negative emoji
        c_corr = _seed_eval(plugin, umo=umo, signal_type="explicit_correction", is_cold_room=False, tags=["事实错误"], reply_text="说错版本了", suggested_rewrite="是我记岔了，确实是二代")
        c_ai = _seed_eval(plugin, umo=umo, signal_type="cold_room_ignored", is_cold_room=True, tags=["AI腔"], reply_text="作为助手我很理解你", suggested_rewrite="这也太离谱了吧")
        c_emoji = _seed_eval(
            plugin, umo=umo, signal_type="cold_room_ignored", is_cold_room=True, tags=[], reply_text="尴尬回复",
            suggested_rewrite="少说两句直接接梗", emoji_reactions=[{"emoji_id": "踩", "polarity": "negative"}], emoji_bonus=-0.3,
        )
        assert not is_timing_miss(c_corr) and not is_timing_miss(c_ai) and not is_timing_miss(c_emoji)

        # Distill with content cases -> ONLY content cases sent to LLM!
        d_res = asyncio.run(plugin.runtime.feedback_distill.distill_lessons(umo, persona_id="p1", force=True))
        assert d_res["distilled_cases"] == 1 and d_res["group_lessons"] == 1
        sent_ids = {c["id"] for c in distill_inputs[0]["cases"]}
        assert sent_ids == {c_corr.id}
        assert sent_ids.isdisjoint({tm1.id, tm2.id, tm3.id})

        # Reply-side DPO / KTO MUST exclude all 3 timing_miss cases!
        dpo = plugin.runtime.feedback_export.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="dpo", umo=umo, anonymize=False)
        assert dpo["count"] == 1
        assert dpo["stats"]["skipped_by_reason"].get("insufficient_evidence") == 4
        assert dpo["stats"]["skipped_by_reason"].get("timing_miss") == 1
        dpo_fids = {json.loads(line)["meta"]["feedback_id"] for line in dpo["jsonl"].splitlines()}
        assert dpo_fids == {c_corr.id}

        kto = plugin.runtime.feedback_export.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="kto", umo=umo, anonymize=False)
        assert kto["count"] == 1
        assert kto["stats"]["skipped_by_reason"].get("insufficient_evidence") == 4
        assert kto["stats"]["skipped_by_reason"].get("timing_miss") == 1

        # Decision-layer export exposes timing_miss cases cleanly!
        dec_exp = plugin.runtime.feedback_export.export_dataset(reviewed_only=False, allow_synthetic_rewrite=True, fmt="decision_timing", umo=umo, anonymize=False)
        assert dec_exp["count"] == 3
        dec_fids = {json.loads(line)["feedback_id"] for line in dec_exp["jsonl"].splitlines()}
        assert dec_fids == {tm1.id, tm2.id, tm3.id}

        # Reply-side prompt injection excludes timing_miss negative cases!
        block, used_cases, _ = plugin.runtime.feedback_eval.build_reply_feedback_block(umo, persona_id="p1", query="强行插话")
        assert not (set(used_cases) & {tm1.id, tm2.id, tm3.id})
        assert "强行插话1" not in block
    finally:
        plugin.dispose()


def test_lesson_pool_hygiene_dedup_avoid_cap_and_auto_archive(tmp_path: Path) -> None:
    hub = DynamicsHub()

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        return json.dumps(
            {
                "group_lessons": [
                    # Near-duplicate of existing lesson 'avoid_ai_tone' under a different key -> must merge, not duplicate!
                    {
                        "lesson_key": "avoid_customer_service_tone_dup",
                        "kind": "avoid",
                        "situation": "日常群聊回复",
                        "guidance": "不要使用客服腔或机械复读群友原话。",
                        "confidence": 0.85,
                    },
                    # Duplicate inside the same batch -> skipped!
                    {
                        "lesson_key": "avoid_customer_service_tone_dup2",
                        "kind": "avoid",
                        "situation": "日常群聊回复",
                        "guidance": "不要使用客服腔或机械复读群友原话。",
                        "confidence": 0.80,
                    },
                    {"lesson_key": "avoid_rule_2", "kind": "avoid", "situation": "技术讨论", "guidance": "不要长篇大论说教写作文。", "confidence": 0.82},
                    {"lesson_key": "avoid_rule_3", "kind": "avoid", "situation": "玩梗接话", "guidance": "不要强行解释冷笑话包袱。", "confidence": 0.81},
                    {"lesson_key": "avoid_rule_4", "kind": "avoid", "situation": "情绪安慰", "guidance": "不要空泛附和敷衍了事。", "confidence": 0.70},
                ],
                "persona_global_lessons": [],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"feedback_distill_min_cases": 1, "feedback_max_active_avoid_lessons": 3},
    )
    try:
        umo = "qq:GroupMessage:2003"
        fb_store = plugin.store.feedback
        # Pre-seed existing active avoid lesson
        orig, _ = fb_store.upsert_lesson(
            ExpressionLesson(
                scope_type="group", umo=umo, persona_id="p1", member_id="u1", lesson_key="avoid_ai_tone",
                kind="avoid", situation="日常群聊回复", guidance="不要使用客服腔和机械复读群友原话。",
                confidence=0.9, effectiveness_score=0.75,
            ), reason="feedback_distill", actor="system",
        )
        _seed_eval(plugin, umo=umo, signal_type="explicit_negative", is_cold_room=False, tags=["AI腔"], reply_text="在呢请问有什么可以帮您")

        res = asyncio.run(plugin.runtime.feedback_distill.distill_lessons(umo, persona_id="p1", force=True))
        assert res["dedup_merged"] == 1
        assert res["dedup_skipped"] == 1
        assert res["archived_avoid_lessons"] == 1

        active_avoid = [ls for ls in fb_store.list_active_lessons(umo, persona_id="p1", include_global=False) if ls.kind == "avoid"]
        assert len(active_avoid) == 3
        # Existing lesson was updated in-place (revision 2) instead of creating duplicate key
        reloaded_orig = fb_store.get_lesson(orig.id)
        assert reloaded_orig is not None and reloaded_orig.revision == 2

        # Tightened low-effectiveness auto-archive: hit_count >= 3 and effectiveness_score < 0.30
        weak_l, _ = fb_store.upsert_lesson(
            ExpressionLesson(scope_type="group", umo=umo, persona_id="p1", lesson_key="weak_do", kind="do", situation="测试", guidance="测试低效策略")
        )
        for _ in range(3):
            fb_store.record_injection([], [weak_l.id])
            fb_store.apply_closed_loop_outcome([], [weak_l.id], verdict="negative", is_cold_room=False)
        reloaded_weak = fb_store.get_lesson(weak_l.id)
        assert reloaded_weak is not None
        assert reloaded_weak.hit_count == 3 and reloaded_weak.effectiveness_score < 0.30
        assert reloaded_weak.status == "archived"
        assert weak_l.id not in [ls.id for ls in fb_store.list_active_lessons(umo, persona_id="p1", include_global=False)]
    finally:
        plugin.dispose()


# ---- 3. Quoted-Reply Memory Self-Correction + Third-Party Hearsay Split ----


def test_quoted_reply_self_correction_and_third_party_hearsay_split(tmp_path: Path) -> None:
    hub = DynamicsHub()
    umo = "qq:GroupMessage:3001"

    async def fake_chat(prompt: str, *, system: str = "", **_kw: Any) -> str:
        data = json.loads(prompt)
        mems = {m["content"]: m["id"] for m in data["candidate_memories"]}
        aming_old_id = next((mid for txt, mid in mems.items() if "阿明" in txt and "尖塔一" in txt), 0)
        lin_old_id = next((mid for txt, mid in mems.items() if "小林" in txt), 0)
        return json.dumps(
            {
                "is_correction": True,
                "self_corrections": [
                    {
                        "old_memory_id": aming_old_id,
                        "corrected_content": "阿明上次玩的是杀戮尖塔二代（尖塔二）",
                        "atom_type": "episodic",
                        "entities": ["阿明", "杀戮尖塔二代"],
                        "importance": 0.85,
                        "reason": "本人引用纠错明确表示玩的是二代",
                    }
                ],
                "third_party_hearsay": [
                    {
                        "subject_name": "小林",
                        "subject_member_id": "u_lin",
                        "claim_content": "小林上次玩的是杀戮尖塔一代（尖塔一）",
                        "atom_type": "episodic",
                        "entities": ["小林", "杀戮尖塔一代"],
                        "importance": 0.6,
                        "conflicting_memory_id": lin_old_id,
                    }
                ],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(fake_chat)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False, "enable_rerank": False})
    try:
        # Seed members & old memories
        aming_ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, group_id="3001", sender_id="u_aming", sender_name="阿明", text="我上次玩的是尖塔一"))
        plugin.store.add_evidence(EvidenceTurn(umo=umo, group_id="3001", sender_id="u_lin", sender_name="小林", text="我在玩尖塔"))
        m_aming = plugin.store.add_memory(
            MemoryRecord(umo=umo, persona_id="p1", atom_type="episodic", content="阿明上次玩的是杀戮尖塔一代（尖塔一）", evidence_ids=[aming_ev.id], entities=["阿明", "杀戮尖塔一代"], importance=0.75),
            indexed_tokens=index_text("阿明上次玩的是杀戮尖塔一代（尖塔一）"),
        )
        m_lin = plugin.store.add_memory(
            MemoryRecord(umo=umo, persona_id="p1", atom_type="episodic", content="小林上次玩的是杀戮尖塔联机模组", entities=["小林", "杀戮尖塔"], importance=0.75),
            indexed_tokens=index_text("小林上次玩的是杀戮尖塔联机模组"),
        )

        # 1. before_reply_context records injected memory IDs in ctx.extra["memory_injected_ids"]
        ctx = ReplyContext(umo=umo, group_id="3001", persona_id="p1", trigger_text="我上次玩的是尖塔几来着", sender_id="u_aming", sender_name="阿明")
        ctx = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        assert m_aming.id in ctx.extra["memory_injected_ids"]

        # 2. after_reply_sent persists bot_reply_memory_links (TTL 14d)
        asyncio.run(
            hub.bus.emit(
                "after_reply_sent",
                ReplySentEvent(
                    umo=umo,
                    group_id="3001",
                    persona_id="p1",
                    reply_text="你上次玩的是尖塔一吧",
                    segments=["你上次玩的是尖塔一吧"],
                    metadata={
                        "bot_msg_id": "b_101",
                        "platform_msg_ids": ["pm_9001"],
                        "injected_memory_ids": ctx.extra["memory_injected_ids"],
                        "trigger_sender_id": "u_aming",
                        "trigger_sender_name": "阿明",
                    },
                ),
            )
        )
        link = plugin.runtime.memory_correction.find_reply_link(umo, reply_to_id="pm_9001")
        assert link is not None and m_aming.id in link["injected_memory_ids"]
        assert link["expires_at"] - link["created_at"] >= 13.9 * 86400.0

        # 3. User quotes bot reply ("pm_9001") with self-correction + third-party hearsay
        corr_turn = TurnEvent(
            umo=umo,
            group_id="3001",
            sender_id="u_aming",
            sender_name="阿明",
            text="我说的是二代，一代是小林玩的",
            message_id="u_msg_9002",
            persona_id="p1",
            metadata={"reply_to_id": "pm_9001", "reply_to_sender_id": "bot", "reply_to_text": "你上次玩的是尖塔一吧"},
        )

        async def _ingest_and_wait() -> None:
            await hub.bus.emit("on_turn_ingested", corr_turn)
            for _ in range(60):
                if not plugin.runtime._inflight_corrections:
                    reloaded = plugin.store.get_memory(m_aming.id)
                    if reloaded is not None and reloaded.status == "superseded":
                        break
                await asyncio.sleep(0.02)

        asyncio.run(_ingest_and_wait())

        # Verify A: Self-correction immediately superseded old memory & indexed new high-confidence memory
        old_aming = plugin.store.get_memory(m_aming.id)
        assert old_aming is not None and old_aming.status == "superseded" and old_aming.superseded_by is not None
        new_aming = plugin.store.get_memory(old_aming.superseded_by)
        assert new_aming is not None and new_aming.status == "active"
        assert new_aming.confidence == 0.95
        assert "self_correction" in (new_aming.metadata.get("tags") or [])
        assert "二代" in new_aming.content

        # Next recall query IMMEDIATELY returns the corrected fact (NOT the superseded one)!
        hits = asyncio.run(plugin.recall_service.recall(umo, "阿明 杀戮尖塔", persona_id="p1", sender_id="u_aming", sender_name="阿明"))
        hit_ids = [h.memory_id for h in hits]
        assert new_aming.id in hit_ids
        assert m_aming.id not in hit_ids

        # Rollbackable audit log exists in review_queue (status='approved')
        audits = plugin.store.list_reviews(umo=umo, domain="memory", status="approved")["items"]
        self_audit = next((r for r in audits if r["kind"] == "memory_self_correction" and int(r["target_id"]) == m_aming.id), None)
        assert self_audit is not None

        # Verify B: Third-party hearsay NEVER overwrote 小林's memory; stored at 0.58 with 转述 + conflict review!
        lin_after = plugin.store.get_memory(m_lin.id)
        assert lin_after is not None and lin_after.status == "active" and lin_after.superseded_by is None

        all_active = plugin.store.list_memories(umo=umo, status="active")["items"]
        hearsay_m = next((m for m in all_active if m["metadata"].get("hearsay") is True), None)
        assert hearsay_m is not None
        assert hearsay_m["confidence"] == 0.58
        assert "据阿明转述" in hearsay_m["content"]

        pending_conflicts = plugin.store.list_reviews(umo=umo, domain="memory", status="pending")["items"]
        lin_conflict = next((r for r in pending_conflicts if r["kind"] == "memory_conflict" and int(r["target_id"]) == m_lin.id), None)
        assert lin_conflict is not None and lin_conflict["payload"]["hearsay"] is True

        # Verify C: Self-correction audit entry is cleanly rollbackable!
        rb = plugin.extraction_service.rollback_review(self_audit["id"], actor="admin")
        assert rb["status"] == "rolled_back"
        assert plugin.store.get_memory(m_aming.id).status == "active"  # type: ignore[union-attr]
        assert plugin.store.get_memory(new_aming.id).status == "rolled_back"  # type: ignore[union-attr]
    finally:
        plugin.dispose()


def test_quoted_correction_ownership_guard_blocks_overwriting_third_party(tmp_path: Path) -> None:
    """Even if LLM misclassifies a third-party memory into self_corrections, Python guard downgrades it to hearsay."""
    hub = DynamicsHub()
    umo = "qq:GroupMessage:3002"

    async def buggy_llm(prompt: str, *, system: str = "", **_kw: Any) -> str:
        data = json.loads(prompt)
        lin_id = data["candidate_memories"][0]["id"]
        return json.dumps(
            {
                "is_correction": True,
                "self_corrections": [
                    {
                        "old_memory_id": lin_id,
                        "corrected_content": "小林其实喜欢喝可乐",
                        "atom_type": "preference",
                        "entities": ["小林", "可乐"],
                        "importance": 0.9,
                    }
                ],
                "third_party_hearsay": [],
            },
            ensure_ascii=False,
        )

    hub.llm.bind_chat(buggy_llm)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False})
    try:
        plugin.store.add_evidence(EvidenceTurn(umo=umo, group_id="3002", sender_id="u_lin", sender_name="小林", text="我喜欢喝雪碧"))
        m_lin = plugin.store.add_memory(
            MemoryRecord(umo=umo, content="小林喜欢喝雪碧", entities=["小林", "雪碧"]),
            indexed_tokens=index_text("小林喜欢喝雪碧"),
        )
        turn = TurnEvent(
            umo=umo, group_id="3002", sender_id="u_aming", sender_name="阿明",
            text="记错了，小林喜欢喝可乐",
            metadata={"reply_to_sender_id": "bot", "reply_to_text": "小林喜欢雪碧"},
        )
        res = asyncio.run(plugin.runtime.memory_correction.process_quoted_correction(turn))
        assert res["self_corrected"] == 0
        assert res["hearsay_added"] == 1
        assert res["conflicts_queued"] == 1
        assert plugin.store.get_memory(m_lin.id).status == "active"  # type: ignore[union-attr]
    finally:
        plugin.dispose()


# ---- 4. Decision Layer Feedback (`before_decision_context`) & Metadata -----


def test_before_decision_context_and_canonical_turn_metadata(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:4001"
        # Seed 2 timing_miss + 2 positive utterances -> timing_miss_rate == 0.5
        _seed_eval(plugin, umo=umo, verdict="negative", signal_type="cold_room_ignored", is_cold_room=True)
        _seed_eval(plugin, umo=umo, verdict="negative", signal_type="topic_shift", is_cold_room=True)
        _seed_eval(plugin, umo=umo, verdict="positive", signal_type="explicit_positive", is_cold_room=False)
        _seed_eval(plugin, umo=umo, verdict="positive", signal_type="continued_engagement", is_cold_room=False)

        # Build speaker familiarity (30+ msgs + active impression)
        for i in range(30):
            plugin.store.add_evidence(EvidenceTurn(umo=umo, group_id="4001", sender_id="u_vip", sender_name="老熟人", text=f"发言{i}"))
        plugin.runtime.impression_service.save_impression(
            umo, "u_vip",
            {
                "highlights": [
                    {"tag": "话痨", "detail": "经常在群里聊肉鸽和策略游戏"},
                    {"tag": "老熟人", "detail": "和 Bot 互动频繁语气熟络"},
                    {"tag": "夜猫子", "detail": "常在晚上活跃约人开黑"},
                ],
                "summary": "群里很熟的老朋友，经常聊游戏。",
            },
            persona_id="p1",
        )

        dec_in = _MockDecisionInput(umo=umo, group_id="4001", user_id="u_vip", sender_name="老熟人", text="今晚打游戏吗", persona_id="p1")
        out = asyncio.run(hub.bus.run_middleware("before_decision_context", dec_in, timeout=0.5))
        assert out.extra["timing_miss_rate"] == 0.5
        assert out.extra["timing_miss_count"] == 2
        assert out.extra["familiarity"]["level"] == "high"
        assert out.extra["familiarity"]["score"] >= 0.70
        assert "memory_signals" in out.context_blocks and "50%" in out.context_blocks["memory_signals"]

        # Verify on_turn_ingested supports BOTH reply_to_sender_id AND legacy reply_sender_id + mentioned_ids
        asyncio.run(
            hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo=umo, group_id="4001", sender_id="u_a", sender_name="甲", text="回复乙并@丙",
                    metadata={"reply_to_sender_id": "u_b", "mentioned_ids": ["u_c"]},
                ),
            )
        )
        asyncio.run(
            hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo=umo, group_id="4001", sender_id="u_a", sender_name="甲", text="旧字段回复丁",
                    metadata={"reply_sender_id": "u_d", "mentioned_ids": ["u_c"]},
                ),
            )
        )
        rels = plugin.store.relations.paginate_relations(umo, member_id="u_a", limit=10)["items"]
        peers = {r["member_b"] if r["member_a"] == "u_a" else r["member_a"]: r for r in rels}
        assert peers["u_b"]["reply_hits"] == 1
        assert peers["u_d"]["reply_hits"] == 1
        assert peers["u_c"]["at_hits"] == 2
    finally:
        plugin.dispose()


# ---- 5. Lightweight Natural Follow-Up Queue Boundaries ---------------------


def test_followup_queue_group_reactive_only_and_private_proactive_guards(tmp_path: Path) -> None:
    hub = DynamicsHub()
    dispatched_calls: list[dict[str, Any]] = []

    async def fake_outreach(body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        dispatched_calls.append(dict(body or {}))
        return {"sent": True, "ok": True}

    core_handle = hub.register_extension("chat_dynamics", "2.0.0", official=True)
    core_handle.register_api("POST", CORE_OUTREACH_DISPATCH_PATH, fake_outreach)

    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"extraction_min_turns": 999, "impression_enabled": False})
    try:
        group_umo = "qq:GroupMessage:5001"
        priv_umo = "qq:FriendMessage:u_bestie"
        daytime_ts = datetime(2026, 6, 15, 14, 30).timestamp()
        night_ts = datetime(2026, 6, 15, 3, 15).timestamp()
        created_ts = daytime_ts - 20.0 * 3600.0  # 20 hours ago -> inside 12-72h window!

        # 1. Enqueue group cue (and verify deduplication)
        c1 = plugin.runtime.followup_queue.enqueue_cue(
            umo=group_umo, group_id="5001", member_id="u_alice", member_name="爱丽丝",
            summary="爱丽丝明天上午有期末考试", category="exam", now=created_ts,
        )
        c1_dup = plugin.runtime.followup_queue.enqueue_cue(
            umo=group_umo, group_id="5001", member_id="u_alice", member_name="爱丽丝",
            summary="爱丽丝明天上午有期末考试", category="exam", now=created_ts + 60.0,
        )
        assert c1 > 0 and c1 == c1_dup

        # Group idle tick MUST NEVER cold-start outreach!
        res_group_idle = asyncio.run(
            plugin.runtime.followup_queue.maybe_dispatch_private_proactive(plugin.handle, umo=group_umo, now=daytime_ts)
        )
        assert res_group_idle["dispatched"] is False
        assert len(dispatched_calls) == 0

        # Before 12h -> NOT injected
        b_early, id_early = plugin.runtime.followup_queue.build_reactive_followup_block(
            group_umo, "u_alice", now=created_ts + 6.0 * 3600.0
        )
        assert b_early == "" and id_early == 0

        # Other member speaks -> NOT injected
        b_other, id_other = plugin.runtime.followup_queue.build_reactive_followup_block(
            group_umo, "u_bob", now=daytime_ts
        )
        assert b_other == "" and id_other == 0

        # Within 12-72h when cue owner speaks -> injected & then consumed on after_reply_sent!
        ctx = ReplyContext(umo=group_umo, group_id="5001", persona_id="p1", trigger_text="刚考完好累啊", sender_id="u_alice", sender_name="爱丽丝")
        # Override due_at so real time.time() inside _before_reply_context falls in [due_at, expires_at]
        now_real = time.time()
        plugin.store.execute("UPDATE followup_cues SET due_at = ?, expires_at = ?, created_at = ? WHERE id = ?",
                             (now_real - 3600.0, now_real + 36000.0, now_real - 13 * 3600, c1))
        ctx = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        assert ctx.extra.get("followup_cue_id") == c1
        assert any("[followup_cue]" in b and "期末考试" in b for b in ctx.system_blocks)

        asyncio.run(
            hub.bus.emit(
                "after_reply_sent",
                ReplySentEvent(
                    umo=group_umo, group_id="5001", reply_text="辛苦啦，考得怎么样？",
                    metadata={"trigger_sender_id": "u_alice", "followup_cue_id": c1},
                ),
            )
        )
        # Second reply -> already consumed, NOT re-injected!
        b_again, id_again = plugin.runtime.followup_queue.build_reactive_followup_block(group_umo, "u_alice", now=now_real + 10.0)
        assert b_again == "" and id_again == 0

        # 2. Private chat proactive guards: low familiarity -> blocked; night -> blocked; high familiarity + daytime -> dispatches; cooldown 72h -> blocks next!
        c_priv = plugin.runtime.followup_queue.enqueue_cue(
            umo=priv_umo, member_id="u_bestie", member_name="死党", is_private=True,
            summary="死党今晚准备十连抽新池子", category="gacha", now=created_ts,
        )
        assert c_priv > 0

        # Low familiarity -> skipped
        r_low = asyncio.run(plugin.runtime.followup_queue.maybe_dispatch_private_proactive(plugin.handle, umo=priv_umo, now=daytime_ts))
        assert r_low["dispatched"] is False and len(dispatched_calls) == 0

        # Raise familiarity to high
        for i in range(45):
            plugin.store.add_evidence(EvidenceTurn(umo=priv_umo, sender_id="u_bestie", sender_name="死党", text=f"私聊{i}"))

        # Outside daytime hours (03:15 AM) -> skipped!
        r_night = asyncio.run(plugin.runtime.followup_queue.maybe_dispatch_private_proactive(plugin.handle, umo=priv_umo, now=night_ts))
        assert r_night["dispatched"] is False and r_night["reason"] == "outside_daytime_hours"

        # High familiarity + past due + daytime -> dispatched via Core outreach!
        r_ok = asyncio.run(plugin.runtime.followup_queue.maybe_dispatch_private_proactive(plugin.handle, umo=priv_umo, now=daytime_ts))
        assert r_ok["dispatched"] is True and r_ok["cue_id"] == c_priv
        assert len(dispatched_calls) == 1 and dispatched_calls[0]["umo"] == priv_umo

        # Another due cue 10h later -> blocked by 72h cooldown!
        plugin.runtime.followup_queue.enqueue_cue(
            umo=priv_umo, member_id="u_bestie", member_name="死党", is_private=True,
            summary="死党周末约定去打本", category="game", now=created_ts + 3600.0,
        )
        r_cool = asyncio.run(plugin.runtime.followup_queue.maybe_dispatch_private_proactive(plugin.handle, umo=priv_umo, now=daytime_ts + 10.0 * 3600.0))
        assert r_cool["dispatched"] is False and len(dispatched_calls) == 1

        # Also verify extraction -> followup_cues capture & idle tick never cold-starts group
        ev_plan = plugin.store.add_evidence(
            EvidenceTurn(umo=group_umo, group_id="5001", sender_id="u_carol", sender_name="卡罗尔", text="我明天下午去考驾照科目三")
        )
        captured = plugin.runtime.followup_queue.capture_from_extraction(
            group_umo,
            [ev_plan],
            [MemoryRecord(umo=group_umo, atom_type="planned", content="卡罗尔明天下午要参加驾照考试", evidence_ids=[ev_plan.id])],
            persona_id="p1",
            now=created_ts,
        )
        assert captured == 1
        asyncio.run(hub.bus.emit("on_idle_tick", IdleTickEvent(umo=group_umo, persona_id="p1", now=daytime_ts, idle_seconds=600.0)))
        assert len(dispatched_calls) == 1  # still ONLY the earlier private dispatch, NEVER group!

        # Also test fail-open when outreach route is unavailable (daytime 3 days later -> 14:30)
        core_handle.dispose()
        r_no_route = asyncio.run(
            plugin.runtime.followup_queue.maybe_dispatch_private_proactive(plugin.handle, umo=priv_umo, now=daytime_ts + 72.0 * 3600.0)
        )
        assert r_no_route["dispatched"] is False and r_no_route["reason"] == "outreach_unavailable"
    finally:
        plugin.dispose()
