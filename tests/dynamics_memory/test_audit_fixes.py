"""Regression tests covering MEM-1..25 and WEB-11/12/13 (backend) audit fixes."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import (
    BiographyResult,
    ChronicleEvent,
    CultureEntry,
    EvidenceTurn,
    ExpressionLesson,
    MemoryRecord,
    UtteranceFeedback,
)
from dynamics_memory.services.recall import fuse_scores
from dynamics_memory.services.relation_graph import build_social_graph
from dynamics_memory.services.runtime import DynamicsMemoryRuntime


class _FakeEvent:
    def __init__(
        self,
        umo: str,
        sender_id: str,
        sender_name: str = "",
        *,
        group_id: str = "",
        is_admin: bool = True,
        persona_id: str = "",
    ) -> None:
        self.unified_msg_origin = umo
        self._sid = sender_id
        self._sname = sender_name or sender_id
        self.group_id = group_id
        self._is_admin = is_admin
        self.persona_id = persona_id
        self.message_str = ""

    def get_sender_id(self) -> str:
        return self._sid

    def get_sender_name(self) -> str:
        return self._sname

    def is_admin(self) -> bool:
        return self._is_admin

    def plain_result(self, text: str) -> str:
        return text


async def _collect(gen: Any) -> list[str]:
    out: list[str] = []
    async for item in gen:
        out.append(str(item))
    return out


def test_mem01_mem02_mem20_mem21_access_control_and_config_schema(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={
            "impression_enabled": False,
            "impression_min_messages": 7,
            "impression_idle_max_per_tick": 0,
            "access_control_whitelist_enabled": True,
            "access_control_allowed_ids": "",
            "enable_vectors": False,
        },
    )
    try:
        # MEM-2: impression_* keys preserved through ConfigSchemaManager.normalize & 0 respected
        assert plugin.config["impression_enabled"] is False
        assert plugin.config["impression_min_messages"] == 7
        assert plugin.config["impression_idle_max_per_tick"] == 0

        # MEM-21: temporal_weight aligned at 0.12 -> NOT marked modified on fresh install
        cfg_payload = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/config"))
        assert cfg_payload["config"]["temporal_weight"] == 0.12
        assert cfg_payload["defaults"]["temporal_weight"] == 0.12
        assert "temporal_weight" not in cfg_payload["modified_keys"]

        # MEM-20: No planned=True dead key has tier='basic'; persona_aliases is active (not planned)
        all_items = [it for g in cfg_payload["groups"] for it in g["items"]]
        assert not any(it.get("planned") is True and it.get("tier") == "basic" for it in all_items)
        alias_item = next(it for it in all_items if it["key"] == "filtering_settings_persona_aliases")
        assert not alias_item.get("planned")

        # MEM-1: empty whitelist fails CLOSED
        umo = "qq:GroupMessage:123456"
        assert plugin.runtime._is_umo_allowed(umo, "123456") is False
        ev_denied = _FakeEvent(umo, "u1", "Alice", group_id="123456")
        res_denied = asyncio.run(plugin.memory_recall(ev_denied, "hello"))
        assert res_denied["ok"] is False

        # Semicolon separators + bare group_id work even without explicit group_id (idle ticks)
        plugin.config["access_control_allowed_ids"] = "123456;789012"
        assert plugin.runtime._is_umo_allowed(umo) is True
        assert plugin.runtime._is_umo_allowed("qq:GroupMessage:789012") is True
        assert plugin.runtime._is_umo_allowed("qq:GroupMessage:999999") is False

        # Sender-ID whitelist match & disabled precedence
        plugin.config["access_control_allowed_ids"] = "qq:u_vip"
        assert plugin.runtime._is_umo_allowed("qq:GroupMessage:999999", sender_id="u_vip") is True
        plugin.config["access_control_disabled_ids"] = "999999"
        assert plugin.runtime._is_umo_allowed("qq:GroupMessage:999999", sender_id="u_vip") is False
    finally:
        plugin.dispose()


def test_mem04_mem05_mem13_mem14_review_culture_and_redline_fixes(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(tmp_path / "mem.db", config={"enable_vectors": False}, hub=hub)
    try:
        umo = "qq:GroupMessage:3001"
        t1 = rt.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="甲", text="小王的外号叫摸鱼王"))
        # MEM-4: rejecting chronicle_culture marks culture row 'rejected' & guards non-pending status
        sub = rt.chronicle_service.submit_culture(
            umo, {"name": "摸鱼王", "kind": "nickname", "meaning": "小王外号", "evidence_ids": [t1.id]}, [t1]
        )
        assert sub["status"] == "pending_review"
        rid = sub["review"]["id"]
        cid = sub["culture"]["id"]
        rt.extraction_service.reject_review(rid, actor="admin")
        assert rt.chronicle_store.get_culture(cid).status == "rejected"  # type: ignore[union-attr]
        with pytest.raises(ValueError):
            rt.extraction_service.reject_review(rid, actor="admin")

        # MEM-5: upsert_culture preserves 'approved' and 'rejected' statuses against later extractions
        rt.chronicle_store.upsert_culture(
            CultureEntry(umo=umo, name="摸鱼王", kind="nickname", meaning="再次提及", evidence_ids=[t1.id], status="pending")
        )
        assert rt.chronicle_store.get_culture(cid).status == "rejected"  # type: ignore[union-attr]

        approved = rt.chronicle_store.upsert_culture(
            CultureEntry(umo=umo, name="午夜电台", kind="slang", meaning="深夜闲聊", evidence_ids=[t1.id], status="approved")
        )
        rt.chronicle_store.upsert_culture(
            CultureEntry(umo=umo, name="午夜电台", kind="slang", meaning="单人再提", evidence_ids=[t1.id], status="pending")
        )
        assert rt.chronicle_store.get_culture(approved.id).status == "approved"  # type: ignore[union-attr]

        # MEM-13: rollback_review for memory_conflict clears superseded_by back to NULL
        m_old = rt.store.add_memory(MemoryRecord(umo=umo, content="旧偏好：喜欢咖啡"))
        m_new = rt.store.add_memory(MemoryRecord(umo=umo, content="新偏好：改喝茶"))
        rev = rt.store.enqueue_review(
            rt.store._row_to_review(
                {
                    "id": 0, "umo": umo, "persona_id": "", "domain": "memory", "kind": "memory_conflict",
                    "target_id": str(m_old.id), "title": "conflict",
                    "payload_json": json.dumps({"old_memory_id": m_old.id, "new_memory_id": m_new.id}),
                    "before_json": json.dumps({"status": "active", "superseded_by": None}),
                    "evidence_ids_json": "[]", "reason": "test", "status": "pending", "actor": "",
                    "created_at": time.time(), "updated_at": time.time(),
                }
            )
        )
        rt.extraction_service.approve_review(rev.id)
        assert rt.store.get_memory(m_old.id).superseded_by == m_new.id  # type: ignore[union-attr]
        rt.extraction_service.rollback_review(rev.id)
        restored = rt.store.get_memory(m_old.id)
        assert restored is not None and restored.status == "active" and restored.superseded_by is None

        # MEM-14: custom redline added after propose_trait blocks apply_review
        prop = rt.learning_service.propose_trait(
            umo=umo, persona_id="", category="slang", trait_key="禁忌梗",
            value={"text": "包含绝对禁忌词"}, evidence_ids=[t1.id], auto_approve=False, reason="明确纠正",
        )
        rt.learning_service.update_redlines(custom_phrases=["绝对禁忌词"])
        with pytest.raises(ValueError):
            rt.extraction_service.approve_review(prop["review"]["id"])
    finally:
        rt.dispose()


def test_mem06_mem15_privacy_hiding_cross_group_and_feedback(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(tmp_path / "mem.db", config={"enable_vectors": False}, hub=hub)
    try:
        umo_a = "qq:GroupMessage:4001"
        umo_b = "qq:GroupMessage:4002"
        rt.relation_store.upsert_member(umo_a, "u1", "小红", message_count=10)
        rt.relation_store.upsert_member(umo_b, "u1", "小红", message_count=10)
        rt.relation_store.upsert_relation(umo_a, "u1", "u2", score=50.0, hits=5)
        rt.relation_store.upsert_relation(umo_b, "u1", "u2", score=50.0, hits=5)
        rt.chronicle_store.add_event(ChronicleEvent(umo=umo_a, kind="activity", title="A组活动", detail="d", participants=[{"uid": "u1", "role": 2}], status="admitted"))
        rt.chronicle_store.add_event(ChronicleEvent(umo=umo_b, kind="activity", title="B组活动", detail="d", participants=[{"uid": "u1", "role": 2}], status="admitted"))
        rt.store.feedback.create_pending_utterance(
            UtteranceFeedback(
                umo=umo_a, target_member_id="u1", target_member_name="小红",
                trigger_text="小红的私密吐槽", reply_text="回复内容",
                window_status="evaluated", verdict="positive", confidence=0.9,
            )
        )
        rt.store.feedback.upsert_lesson(
            ExpressionLesson(scope_type="group", umo=umo_a, member_id="u1", lesson_key="u1_pref", guidance="对小红轻声细语")
        )

        # Hide u1 ONLY in Group A
        rt.chronicle_service.hide_privacy_target(umo_a, "member", "u1")

        # MEM-15: Group B remains visible even in all-groups (umo="") views
        all_evs = rt.chronicle_store.list_events("", status="admitted")
        assert [e.title for e in all_evs] == ["B组活动"]
        g_all = build_social_graph(rt.store, umo="", mode="group")
        assert any(e["source"] == "u1" or e["target"] == "u1" for e in g_all["edges"])

        # MEM-6: Group A graph excludes hidden u1 even in ego mode; feedback recall/RL export/lessons exclude u1
        g_ego_a = build_social_graph(rt.store, umo=umo_a, mode="ego", center_id="u1")
        assert g_ego_a["nodes"] == []
        assert rt.store.feedback.search_relevant_cases(umo_a, min_confidence=0.1, cooldown_s=0.0) == []
        assert rt.store.feedback.query_rl_records(umo=umo_a, min_confidence=0.1) == []
        assert rt.store.feedback.list_active_lessons(umo_a, member_id="u1") == []

        # New bot reply to hidden u1 is not recorded into utterance_feedback
        rec = rt.feedback_eval.record_bot_reply(
            ReplySentEvent(umo=umo_a, group_id="4001", reply_text="你好", metadata={"trigger_sender_id": "u1", "trigger_text": "hi"}),
            bot_evidence_id=1,
        )
        assert rec is None
    finally:
        rt.dispose()


def test_mem07_fuse_scores_respects_route_weights() -> None:
    m_bm25 = MemoryRecord(id=1, umo="g", content="bm25 only")
    m_vec = MemoryRecord(id=2, umo="g", content="vec only")
    hits = fuse_scores([(m_bm25, 0.80)], [(m_vec, 0.85)], bm25_weight=0.9, vector_weight=0.1)
    assert hits[0].memory_id == 1 and hits[0].score > hits[1].score
    hits_vec = fuse_scores([(m_bm25, 0.85)], [(m_vec, 0.80)], bm25_weight=0.1, vector_weight=0.9)
    assert hits_vec[0].memory_id == 2 and hits_vec[0].score > hits_vec[1].score


def test_mem09_mem18_mem19_mem25_web13_feedback_fixes(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(tmp_path / "mem.db", config={"enable_vectors": False}, hub=hub)
    try:
        umo = "qq:GroupMessage:5001"
        # MEM-9 & WEB-13: promote collision -> ValueError (400), downgrade global->group without umo -> ValueError
        l_grp, _ = rt.store.feedback.upsert_lesson(ExpressionLesson(scope_type="group", umo=umo, persona_id="p1", lesson_key="k1", guidance="g1"))
        l_glb, _ = rt.store.feedback.upsert_lesson(ExpressionLesson(scope_type="persona_global", umo="", persona_id="p1", lesson_key="k1", guidance="g2"))
        with pytest.raises(ValueError):
            rt.store.feedback.update_lesson(l_grp.id, scope_type="persona_global")
        with pytest.raises(ValueError):
            rt.store.feedback.update_lesson(l_glb.id, scope_type="group")
        # Providing explicit umo succeeds when key doesn't collide
        l_glb2, _ = rt.store.feedback.upsert_lesson(ExpressionLesson(scope_type="persona_global", umo="", persona_id="p1", lesson_key="k2", guidance="g3"))
        moved = rt.store.feedback.update_lesson(l_glb2.id, scope_type="group", umo=umo)
        assert moved is not None and moved.scope_type == "group" and moved.umo == umo

        # MEM-18: persona_global lessons match empty persona_id and vice versa
        rt.store.feedback.upsert_lesson(ExpressionLesson(scope_type="persona_global", umo="", persona_id="", lesson_key="neutral_k", guidance="通用"))
        assert any(x.lesson_key == "neutral_k" for x in rt.store.feedback.list_active_lessons(umo, persona_id="p1", include_global=True))
        assert any(x.lesson_key == "k1" for x in rt.store.feedback.list_active_lessons(umo, persona_id="", include_global=True))

        # MEM-25: clearing human_verdict restores original auto confidence & retry_failed works
        fb = rt.store.feedback.create_pending_utterance(
            UtteranceFeedback(
                umo=umo, reply_text="测试", window_status="evaluated", verdict="positive",
                signal_type="continued_engagement", confidence=0.6, reward=0.44,
                reward_breakdown={"confidence": 0.6, "final": 0.44},
            )
        )
        asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/memory/feedback/cases/override", body={"feedback_id": fb.id, "human_verdict": "negative"}))
        after_ov = rt.store.feedback.get_feedback(fb.id)
        assert after_ov is not None and after_ov.confidence == 1.0 and after_ov.reward == -1.0
        asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/memory/feedback/cases/override", body={"feedback_id": fb.id, "human_verdict": ""}))
        after_clr = rt.store.feedback.get_feedback(fb.id)
        assert after_clr is not None and abs(after_clr.confidence - 0.6) < 1e-6 and after_clr.reward < 0.5

        fb_fail = rt.store.feedback.create_pending_utterance(UtteranceFeedback(umo=umo, reply_text="失败重试", replied_at=time.time() - 500))
        rt.store.feedback.mark_eval_failed(fb_fail.id, "bad json")
        hub.llm.bind_chat(lambda *_a, **_kw: asyncio.sleep(0, result=json.dumps({"evaluations": [{"feedback_id": fb_fail.id, "verdict": "positive", "signal_type": "explicit_positive", "is_cold_room": False, "confidence": 0.8, "tags": [], "diagnosis": "ok", "suggested_rewrite": ""}]})))
        ev_res = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/memory/feedback/evaluate", body={"umo": umo, "retry_failed": True}))
        assert ev_res["evaluated"] == 1

        # MEM-19: review_queue for expression_lesson stores real evidence_ids, not feedback_ids
        rt.config["feedback_lesson_review_mode"] = "review_queue"
        # Real evidence records are required. Their IDs must not overlap the case IDs.
        for i in range(1, 89):
            rt.store.add_evidence(EvidenceTurn(umo=umo, sender_id="speaker", text=f"sample {i}"))
        sample = rt.store.feedback.create_pending_utterance(
            UtteranceFeedback(umo=umo, reply_text="样本", window_status="evaluated", verdict="positive", evidence_ids=[77, 88])
        )
        assert sample.id not in {77, 88}
        hub.llm.bind_chat(lambda *_a, **_kw: asyncio.sleep(0, result=json.dumps({"group_lessons": [{"lesson_key": "k_ev", "kind": "do", "situation": "s", "guidance": "保持自然"}]})))
        asyncio.run(rt.feedback_distill.distill_lessons(umo, force=True))
        revs = rt.store.list_reviews(umo, domain="learning", status="pending")["items"]
        lesson_rev = next(r for r in revs if r["kind"] == "expression_lesson")
        assert 77 in lesson_rev["evidence_ids"] and 88 in lesson_rev["evidence_ids"]
    finally:
        rt.dispose()


def test_mem03_mem11_mem12_mem17_runtime_concurrency_and_dispose(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(tmp_path / "mem.db", config={"enable_vectors": False, "feedback_window_min_seconds": 0, "feedback_window_max_seconds": 0}, hub=hub)
    try:
        umo = "qq:GroupMessage:6001"
        # MEM-3: heartbeat IdleTickEvent(persona_id="default") still evaluates 'maid_chan' utterance instead of livelocking
        rt.store.feedback.create_pending_utterance(
            UtteranceFeedback(umo=umo, persona_id="maid_chan", reply_text="嗨", replied_at=time.time() - 500)
        )
        u_target, do_eval, _ = rt._find_ready_feedback_target("", "", time.time())
        assert u_target == umo and do_eval is True
        # Non-heartbeat tick with mismatched persona does NOT falsely return UMO
        u_mismatch, _, _ = rt._find_ready_feedback_target("", "other_persona", time.time())
        assert u_mismatch == ""

        # MEM-12: concurrent manual + background extract_pending_turns serialized per UMO (single LLM call)
        for i in range(4):
            rt.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="甲", text=f"我们决定周末去爬山第{i}次讨论"))
        calls = 0

        async def _slow_chat(*_a: Any, **_kw: Any) -> str:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return '{"memories":[],"traits":[],"events":[],"culture":[]}'

        hub.llm.bind_chat(_slow_chat)

        async def _run_concurrent() -> tuple[dict[str, Any], dict[str, Any]]:
            return await asyncio.gather(
                rt.extraction_service.extract_pending_turns(umo, min_turns=1),
                rt.extraction_service.extract_pending_turns(umo, min_turns=1),
            )

        r1, r2 = asyncio.run(_run_concurrent())
        assert calls == 1
        assert (r1.get("skipped") is True) != (r2.get("skipped") is True)

        # MEM-17: learning_enabled=False prevents pre-reply interactive impression backfill
        rt.config["learning_enabled"] = False
        rt.relation_store.upsert_member(umo, "u_active", "活跃", message_count=50)
        ctx = ReplyContext(umo=umo, group_id="6001", persona_id="", sender_id="u_active", sender_name="活跃", trigger_text="你好呀")
        asyncio.run(rt._before_reply_context(ctx))
        assert not rt._inflight_impressions
    finally:
        rt.dispose()

    # MEM-11: dispose() cancels queued plugin tasks and releases _inflight sets via on_drop
    hub2 = DynamicsHub()
    rt2 = DynamicsMemoryRuntime(tmp_path / "mem2.db", config={"enable_vectors": False}, hub=hub2)
    ran = False

    async def _never_run() -> None:
        nonlocal ran
        ran = True

    async def _test_dispose_drop() -> None:
        rt2._inflight_extractions.add("u:1")
        hub2.llm.submit_background(
            _never_run, name="memory-extract:u:1", plugin_id="dynamics_memory",
            on_drop=lambda: rt2._inflight_extractions.discard("u:1"),
        )
        rt2.dispose()
        await asyncio.sleep(0.02)

    asyncio.run(_test_dispose_drop())
    assert rt2.handle.disposed is True
    assert "u:1" not in rt2._inflight_extractions
    assert rt2.store._conn is None
    assert ran is False


def test_mem10_mem16_mem22_mem23_web11_web12_chronicle_and_relations(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False})
    try:
        umo = "qq:GroupMessage:7001"
        # MEM-10: string participants normalized, string "false" bools parsed, invalid aliases rejected
        ev_res = asyncio.run(
            hub.panel.dispatch(
                "POST", "/api/dynamics/memory/chronicle/events/create",
                body={"umo": umo, "title": "测试事件", "detail": "详情", "participants": ["u1"]},
            )
        )
        eid = ev_res["event"]["id"]
        assert ev_res["event"]["participants"] == [{"uid": "u1", "role": 1}]
        listed = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/chronicle/events", query={"umo": umo}))
        assert len(listed["items"]) == 1
        upd = asyncio.run(
            hub.panel.dispatch(
                "POST", "/api/dynamics/memory/chronicle/events/update",
                body={"event_id": eid, "positive": "false", "risk": "false", "importance": ""},
            )
        )
        assert upd["event"]["positive"] is False and upd["event"]["risk"] is False

        cul = asyncio.run(
            hub.panel.dispatch(
                "POST", "/api/dynamics/memory/chronicle/culture/create",
                body={"umo": umo, "name": "测试梗", "meaning": "含义"},
            )
        )
        with pytest.raises(ValueError):
            asyncio.run(
                hub.panel.dispatch(
                    "POST", "/api/dynamics/memory/chronicle/culture/update",
                    body={"culture_id": cul["culture"]["id"], "aliases": "not-a-list"},
                )
            )

        # WEB-11: upsert_relation without directed_hits/reply_hits/at_hits preserves existing values
        plugin.relation_store.upsert_relation(umo, "u1", "u2", score=20.0, hits=5, directed_hits=4, reply_hits=3, at_hits=1)
        upd_rel = asyncio.run(
            hub.panel.dispatch(
                "POST", "/api/dynamics/memory/relations/upsert",
                body={"umo": umo, "member_a": "u1", "member_b": "u2", "score": 35.0, "hits": 6},
            )
        )
        assert upd_rel["relation"]["directed_hits"] == 4
        assert upd_rel["relation"]["reply_hits"] == 3
        assert upd_rel["relation"]["at_hits"] == 1

        # WEB-12: biography export respects umo + member_id + style + privacy
        plugin.chronicle_store.save_biography(
            BiographyResult(umo=umo, member_id="99999", member_name="阿九", tier="小记", points=1, event_count=0, span_days=0.0, style="gossip", content="阿九八卦版", privacy_revision=0)
        )
        exp = asyncio.run(
            hub.panel.dispatch(
                "GET", "/api/dynamics/memory/chronicle/export",
                query={"umo": umo, "kind": "biography", "member_id": "99999", "style": "gossip"},
            )
        )
        assert "阿九八卦版" in exp["markdown"]

        # MEM-16: query_group_social passes persona_id
        plugin.store.traits.upsert_trait(
            plugin.store.traits._row_to_trait(
                {
                    "id": 0, "umo": umo, "persona_id": "p_only", "member_id": "u1", "category": "preference",
                    "trait_key": "drink", "value_json": '{"text":"茶"}', "evidence_ids_json": "[]",
                    "revision": 1, "status": "active", "updated_at": time.time(),
                }
            )
        )
        social_other = asyncio.run(plugin.query_group_social(_FakeEvent(umo, "u1", persona_id="p_other"), member_id="u1"))
        assert social_other["traits"] == []
        social_same = asyncio.run(plugin.query_group_social(_FakeEvent(umo, "u1", persona_id="p_only"), member_id="u1"))
        assert len(social_same["traits"]) == 1

        # MEM-22: invalid style rejected; nickname resolved to member_id; unknown member bio NOT persisted to DB
        bad_style = asyncio.run(_collect(plugin.cmd_chronicle(_FakeEvent(umo, "u1"), style="invalid_style")))
        assert "未识别" in bad_style[0]
        bad_bio_style = asyncio.run(_collect(plugin.cmd_biography(_FakeEvent(umo, "u1"), target_id="u1", style="invalid_style")))
        assert "未识别" in bad_bio_style[0]
        plugin.relation_store.upsert_member(umo, "u_nick_id", "小蓝", message_count=5)
        plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u_nick_id", sender_name="小蓝", text="今天画了新画"))
        by_nick = asyncio.run(_collect(plugin.cmd_biography(_FakeEvent(umo, "admin1"), target_id="小蓝")))
        assert "小蓝" in by_nick[0]
        assert plugin.store.fetchone("SELECT 1 FROM chronicle_biographies WHERE umo=? AND member_id=?", (umo, "u_nick_id")) is not None
        assert plugin.store.fetchone("SELECT 1 FROM chronicle_biographies WHERE umo=? AND member_id=?", (umo, "小蓝")) is None
        asyncio.run(plugin.chronicle_service.compile_biography(umo, "nonexistent_ghost"))
        assert plugin.store.fetchone("SELECT 1 FROM chronicle_biographies WHERE umo=? AND member_id=?", (umo, "nonexistent_ghost")) is None

        # MEM-24: long biography (>1500 chars) appends truncation notice
        plugin.chronicle_store.save_biography(
            BiographyResult(umo=umo, member_id="u_long", member_name="长传", tier="列传", points=50, event_count=10, span_days=100.0, style="official", content="甲" * 2000, privacy_revision=0)
        )
        long_out = asyncio.run(_collect(plugin.cmd_biography(_FakeEvent(umo, "admin1"), target_id="u_long")))
        assert len(long_out[0]) <= 1500 and "完整内容请在管理面板查看或导出" in long_out[0]

        # MEM-23: /那年今日 ignores current-year today events
        plugin.chronicle_store.add_event(
            ChronicleEvent(umo=umo, kind="activity", title="今天刚发生", detail="刚刚", status="admitted", event_at=datetime.now().timestamp())
        )
        otd = asyncio.run(_collect(plugin.cmd_on_this_day(_FakeEvent(umo, "u1"))))
        assert "今天刚发生" not in otd[0]
    finally:
        plugin.dispose()
