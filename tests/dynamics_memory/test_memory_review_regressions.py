"""Integration regressions for in-flight visibility, feedback, scope and admission."""
import asyncio
import hashlib
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import DynamicsHub, IdleTickEvent, ReplyContext, ReplySentEvent, TurnEvent
from chat_dynamics.sdk.member_preferences import MemberControls
from chat_dynamics.services import host_adapter, prefetch, reply_route
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, LearningTrait, MemoryRecord, ReviewItem, UtteranceFeedback
from dynamics_memory.services.runtime_bg import schedule_extractions
from dynamics_memory.services.text_utils import index_text
from dynamics_memory.store import review_board

ROOM = "qq:GroupMessage:42"
PLAN = "我论文还差一章，明天继续写"
UPDATE = "今天接着改论文"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, extraction_min_turns=1)
    monkeypatch.setattr(plugin.runtime, "_schedule_interactive_backfill", lambda *a, **kw: None)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def request(rt, path, method="POST", **data):
    args = {"params" if method == "GET" else "body": data}
    return asyncio.run(rt.handle.panel.dispatch(method, API_PREFIX + "/" + path, **args))


def ingest(rt, text=PLAN, uid="7", mid="x", age=24):
    event = TurnEvent(ROOM, "42", uid, "雨", text, timestamp=time.time() - age * 3600, message_id=mid, persona_id="p")
    asyncio.run(rt._on_turn_ingested(event))


def context(rt, text=UPDATE, tier="standard", **extra):
    ctx = ReplyContext(ROOM, "42", "p", text, "7", extra={
        "context_tier": tier, "routing": {"explicit_mention": True, "bot_is_addressee": True}, **extra,
    })
    return asyncio.run(rt._hub.bus.run_middleware("before_reply_context", ctx, concurrent=True))


@pytest.mark.parametrize("tier", ["minimal", "standard", "full"])
@pytest.mark.parametrize("speculative", [True, False])
def test_hidden_projection_never_reaches_host(rt, tier, speculative):
    ingest(rt, "我很喜欢蓝色钟楼")
    rt.store.upsert_trait(LearningTrait(ROOM, "impression", "core_impression", {"summary": "喜欢蓝色钟楼"},
                                        member_id="7", persona_id="p", evidence_ids=[1]))
    ctx = context(rt, "今天有进展了", tier, speculative_prefetch=speculative)
    assert "蓝色钟楼" in str(ctx.system_blocks)
    ctx.add_block("learning", "钟楼学习")
    ctx.extra["feedback_injected_case_ids"] = [1]
    rt.chronicle_store.hide_target(ROOM, "member", "7")
    asyncio.run(prefetch.validate_continuity(ctx, rt._hub, quiet=False))
    host = SimpleNamespace(get_config=lambda **kw: {})
    chat = AsyncMock(return_value="今天挺不错啊")
    rt._hub.llm.bind_chat(chat)
    asyncio.run(host_adapter.generate_host_reply(host, rt.handle.llm, ctx))
    assert chat.await_count == 1 and "钟楼" not in str(chat.await_args)
    assert not ctx.extra.get("feedback_injected_case_ids") and ctx.extra["no_learning"]


def test_stale_assembled_prompt_is_aborted(rt):
    ingest(rt)
    ctx = context(rt)
    asyncio.run(prefetch.validate_continuity(ctx, rt._hub, quiet=False))
    assert ctx.extra["followup_cue_id"]
    rt.chronicle_store.hide_target(ROOM, "member", "7")
    with pytest.raises(reply_route.StaleRoute):
        asyncio.run(reply_route.validate_prompt(ctx))
    assert not ctx.extra.get("followup_cue_id")


def test_recall_preview_rerank_and_delete_in_flight(rt):
    rt.config["memory_rerank_fast_skip_enabled"] = False
    for text in ("蓝色风铃和猫的故事", "我喜欢蓝色风铃很久了", "窗边有蓝色风铃"):
        rt.store.add_memory(MemoryRecord(ROOM, text, persona_id="p", importance=.85, created_at=time.time()-100000),
                            indexed_tokens=index_text(text))
    rerank = AsyncMock(return_value=[{"index": i, "score": .95} for i in range(3)])
    rt._hub.llm.bind_rerank(rerank)
    def run(enabled):
        return request(rt, "recall", umo=ROOM, query="蓝色风铃", persona_id="p", draft_config={"enable_rerank": enabled})
    assert run(False)["rerank_status"]["reason"] == "disabled"
    result = run(True)
    assert result["rerank_status"] == {"executed": True, "reason": "provider"}
    assert result["hits"] and all(x["rerank_score"] == .95 for x in result["hits"])
    assert rerank.await_count == 1 and not rt.config["enable_rerank"]

    async def delete(*args, **kwargs):
        for mid in (1, 2, 3):
            await rt.handle.panel.dispatch("POST", API_PREFIX + "/memories/delete", body={"memory_id": mid})
        return rerank.return_value

    rerank.side_effect = delete
    assert not run(True)["hits"] and rt.store.get_privacy_revision(ROOM) == 3


@pytest.mark.parametrize("ids", [[1, 2], [2, 1]])
def test_all_merged_cues_expire(rt, ids):
    ingest(rt, age=26)
    ingest(rt, "我的画稿还差一张", mid="y", age=25)
    turns = rt.store.get_evidence_by_ids(ROOM, ids)
    assert len(rt.store.fetchall("SELECT id FROM followup_cues")) == 2
    mem = rt.store.add_memory(MemoryRecord(ROOM, "雨在做论文和画稿", atom_type="planned", persona_id="p", evidence_ids=ids))
    rt.followup_queue.capture_from_extraction(ROOM, turns, [mem], persona_id="p")
    rt.store.update_memory_status(mem.id, "forgotten")
    rt.followup_queue.capture_from_extraction(ROOM, turns, [mem], persona_id="p")
    assert not rt.store.fetchall("SELECT id FROM followup_cues WHERE status='pending'")
    assert not context(rt).extra.get("followup_cue_id")


@pytest.mark.parametrize("payload", [{}, {"result": "error"}, *[
    {"memories": [{"content": "论文", "evidence_ids": ids}]} for ids in ([1, 999], [1.1], [True], ["1"])],
])
def test_remote_protocol_requires_complete_provenance(rt, payload):
    ingest(rt)
    rt._hub.llm.bind_chat(AsyncMock(side_effect=[json.dumps(payload), '{"memories":[]}']))
    run = rt.extraction_service.extract_pending_turns
    assert asyncio.run(run(ROOM))["processed_turns"] == 0
    assert rt.store.list_unextracted_evidence(ROOM) and not rt.store.fetchall("SELECT id FROM memories")
    assert asyncio.run(run(ROOM))["processed_turns"] == 1


def test_chronicle_corroboration_and_author_scope(rt):
    turns = [rt.store.add_evidence(EvidenceTurn(ROOM, u, "一起建造蓝色钟楼", persona_id="p")) for u in ("7", "8")]
    raw = dict(title="钟楼", detail="一起建造", evidence_ids=[1, 2], corroborated="false")
    submit = rt.chronicle_service.submit_event
    assert submit(ROOM, raw, turns)["status"] == "pending_review"
    with pytest.raises(ValueError):
        submit(ROOM, dict(raw, evidence_ids=[1, 2, 999]), turns)
    outsider = dict(raw, corroborated=True, participants=[{"uid": "9", "role": 3}])
    entry = submit(ROOM, outsider, turns)
    assert entry["status"] == "pending_review" and not rt.chronicle_service.evaluate_member_tier(ROOM, "9")["points"]
    assert request(rt, "reviews/batch", umo=ROOM, action="approve", review_ids=[entry["review"]["id"]])["failed_count"] == 1


def test_config_patches_serialize_and_report_conflicts(rt):
    async def save():
        async def patch(**values):
            return await rt.handle.panel.dispatch("POST", API_PREFIX + "/config", body={"config": values, "expected_revision": 0})
        return await asyncio.gather(patch(access_control_disabled_ids=ROOM), patch(recall_top_k=6))

    saved = asyncio.run(save())
    assert sorted(x["config_revision"] for x in saved) == [1, 2]
    for cfg in (rt.config, rt.store.get_setting("plugin_config"), request(rt, "config", "GET")["config"]):
        assert cfg["recall_top_k"] == 6 and cfg["access_control_disabled_ids"] == ROOM
    with pytest.raises(ValueError, match="刷新"):
        request(rt, "config", expected_revision=0, config={"recall_top_k": 9})
    with pytest.raises(ValueError, match="刷新"):
        request(rt, "config", expected_revision=2, expected_field_revisions={"recall_top_k": 0},
                config={"recall_top_k": 9, "access_control_disabled_ids": ""})
    assert rt.config["access_control_disabled_ids"] == ROOM
    assert rt.config["recall_top_k"] == 6


def reply(**extra):
    return ReplySentEvent(ROOM, "42", "论文就剩最后一章了呀", persona_id="p", metadata={
        "trigger_sender_id": "7", "trigger_text": UPDATE, "followup_cue_id": 1,
        "bot_msg_id": "bot-1", "platform_msg_ids": ["a", "b"], **extra,
    })


@pytest.mark.parametrize("enabled", [True, False])
def test_replay_receipt_atomic_with_cue_and_feedback(rt, monkeypatch, enabled):
    rt.config["feedback_learning_enabled"] = enabled
    ingest(rt)
    event = reply()
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise RuntimeError("interrupt")
        m.setattr(rt.memory_correction, "record_reply_memory_link", fail)
        with pytest.raises(RuntimeError, match="interrupt"):
            asyncio.run(rt._on_reply_sent(event))
    assert not rt.store.fetchall("SELECT id FROM evidence WHERE role='assistant'")
    assert not rt.store.fetchall("SELECT * FROM memory_delivery_keys")
    asyncio.run(rt._on_reply_sent(event))
    rt.store.close()
    rt.store.init()
    asyncio.run(rt._on_reply_sent(reply(bot_msg_id="bot2", platform_msg_ids=["b"])))
    assert len(rt.store.fetchall("SELECT id FROM evidence WHERE role='assistant'")) == 1
    assert len(rt.store.fetchall("SELECT id FROM utterance_feedback")) == int(enabled)
    assert rt.store.fetchone("SELECT status FROM followup_cues")["status"] == "consumed"


def test_member_only_scope_filters_mixed_history_and_ingest(rt, monkeypatch):
    ingest(rt, "之前另一位用户的消息", "8", "prior")
    rt.config.update(access_control_whitelist_enabled=True, access_control_allowed_ids="qq:7")
    ingest(rt)
    ingest(rt, "名单外发言", "8", "later")
    asyncio.run(rt._on_reply_sent(reply(speaker_ids=["7", "8"])))
    assert not rt.store.fetchall("SELECT id FROM evidence WHERE role='assistant'")
    asyncio.run(rt._on_reply_sent(reply()))
    assert len(rt.store.fetchall("SELECT id FROM utterance_feedback")) == 1
    chat = AsyncMock(return_value='{"memories":[]}')
    rt._hub.llm.bind_chat(chat)
    jobs = []
    def submit(fn, **kwargs):
        jobs.append(fn)
        return True
    monkeypatch.setattr(rt._hub.llm, "submit_background", submit)
    assert asyncio.run(schedule_extractions(rt, IdleTickEvent(umo=ROOM, persona_id="p"), time.time())) == 1
    asyncio.run(jobs[0]())
    assert [t["uid"] for t in json.loads(chat.await_args.args[0])["evidence"]] == ["7"]
    assert [e.message_id for e in rt.store.list_unextracted_evidence(ROOM)] == ["prior"]


def test_member_opt_out_and_visible_mixed_history(rt):
    controls = MemberControls(rt.handle, rt.store)
    controls.update(ROOM, "8", {"remember": False})
    asyncio.run(rt._on_reply_sent(reply(speaker_ids=["7", "8"])))
    assert not rt.store.fetchall("SELECT id FROM evidence")


def feedback(rt, room=ROOM, **extra):
    return rt.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=room, persona_id="p", trigger_text="请发邮件至demo@example.org询问", reply_text="知道了",
        verdict="positive", signal_type="explicit_positive", confidence=.9, window_status="evaluated", **extra))


def review(rt, record, **fields):
    return request(rt, "feedback/cases/override", feedback_id=record.id, rl_excluded=False, **fields)


def test_anonymous_export_scrubs_email_across_all_formats(rt):
    record = feedback(rt, tags=["demo@example.org"])
    review(rt, record, manual_layer="content", human_verdict="negative", human_rewrite="我们稍后再聊。")
    for fmt in ("sft", "kto", "dpo", "rl_trajectory", "decision_timing"):
        if fmt == "decision_timing":
            review(rt, record, manual_layer="timing", human_verdict="negative", human_rewrite="")
        result = request(rt, "feedback/export", format=fmt, anonymize=True)
        assert result["count"] == 1 and "demo@example.org" not in result["jsonl"]
        assert "[EMAIL]" in result["jsonl"]


@pytest.mark.parametrize("fmt", ["sft", "kto", "dpo"])
def test_export_deduplicates_before_splitting(rt, fmt):
    rooms = [f"qq:GroupMessage:{i}" for i in range(1000, 1200)]
    for valid in (False, True):
        room = next(u for u in rooms if (hashlib.sha256(u.encode()).digest()[0] < 26) == valid)
        review(rt, feedback(rt, room), manual_layer="content", human_verdict="negative", human_rewrite="好呀")
    exports = [request(rt, "feedback/export", format=fmt, split=s) for s in ("all", "train", "validation")]
    assert exports[0]["count"] == 1 == exports[1]["count"] + exports[2]["count"]
    assert exports[0]["jsonl"] == (exports[1]["jsonl"] or exports[2]["jsonl"])


def test_priority_review_visible_beyond_first_page(rt):
    old = feedback(rt, target_member_id="visible", replied_at=1000)
    for _ in range(101):
        feedback(rt, target_member_id="hidden", replied_at=2000)
    rt.chronicle_store.hide_target(ROOM, "member", "hidden")
    page = request(rt, "feedback/queue", "GET", umo=ROOM)
    assert [x["id"] for x in page["items"]] == [old.id]
    rt.chronicle_store.unhide_target(ROOM, "member", "hidden")
    page = request(rt, "feedback/queue", "GET", umo=ROOM)
    tail = request(rt, "feedback/queue", "GET", umo=ROOM, cursor=page["cursor"])
    assert len(page["items"]) == 100 and len(tail["items"]) == 2
    assert len({x["id"] for x in page["items"] + tail["items"]}) == 102


@pytest.mark.parametrize("change", ["hide", "restore", "delete"])
def test_blind_replay_rechecks_sources_after_generation(rt, change):
    record = feedback(rt, target_member_id="7")
    choices = json.dumps({"choices": ["第一", "第二", "第三", "第四"]})
    async def alter(*args, **kwargs):
        if change == "delete":
            rt.store.feedback.delete_case(record.id)
        else:
            rt.chronicle_store.hide_target(ROOM, "member", "7")
            if change == "restore":
                rt.chronicle_store.unhide_target(ROOM, "member", "7")
        return choices
    rt._hub.llm.bind_chat(alter)
    with pytest.raises(ValueError, match="刷新"):
        request(rt, "feedback/replay", feedback_id=record.id)
    if change == "restore":
        rt._hub.llm.bind_chat(AsyncMock(return_value=choices))
        assert request(rt, "feedback/replay", feedback_id=record.id)["options"]


def test_newest_bypasses_ranking_and_keeps_normalized_conflicts(rt, monkeypatch):
    from dynamics_memory.store import review_priority

    def unexpected(*args, **kwargs):
        raise AssertionError("Time ordering must not trigger global scoring")

    monkeypatch.setattr(review_priority, "rank", unexpected)
    ingest(rt)
    for name, meaning in [("A_test", "甲"), ("a test", "乙")]:
        rt.store.enqueue_review(ReviewItem(ROOM, "learning", "learning_trait", name, persona_id="p", evidence_ids=[1],
            payload={"trait_key": name, "category": "slang", "value": {"text": meaning}}))
    page = review_board.board(rt.store, {"umo": ROOM, "order": "newest"})
    assert len(page["groups"]) == 2 and all(g["manual"] for g in page["groups"])
    result = request(rt, "reviews/batch", action="reject", review_ids=[1, 2], umo=ROOM)
    assert result["failed_count"] == 2


def test_external_sqlite_writer_invalidates_priority_cache_and_conflicts(rt):
    ingest(rt)
    first = rt.store.enqueue_review(ReviewItem(ROOM, "learning", "learning_trait", "词", persona_id="p", evidence_ids=[1],
        payload={"trait_key": "A_test", "category": "slang", "value": {"text": "同义"}}))
    assert review_board.board(rt.store, {"umo": ROOM})["daily"] == [first.id]
    conn = sqlite3.connect(rt.db_path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        conn.execute("""INSERT INTO review_queue(umo,persona_id,domain,kind,title,payload_json,evidence_ids_json,created_at,updated_at)
            SELECT umo,persona_id,domain,kind,title,json_set(payload_json,'$.trait_key','a test','$.value.text','其他'),
                   evidence_ids_json,created_at,updated_at FROM review_queue WHERE id=?""", (first.id,))
        conn.commit()
    finally:
        conn.close()
    assert review_board.board(rt.store, {"umo": ROOM})["individual"] == 2
    assert review_board.manual_only(rt.store, first)
    rt.store.close()
    rt.store.init()
    assert review_board.manual_only(rt.store, first)
    assert rt.store.fetchone("SELECT count(*) n FROM review_queue WHERE review_key IS NULL")["n"] == 0


def test_decision_log_reports_phase_without_source_text(rt, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise TimeoutError()
    monkeypatch.setattr(rt.decision_ctx, "build_signals", broken)
    with pytest.raises(TimeoutError):
        asyncio.run(rt._before_decision_context(SimpleNamespace(umo=ROOM, user_id="member_private", persona_id="p")))
    assert "outcome=TimeoutError phase=query" in caplog.text
    assert "queue_ms=" in caplog.text and "query_ms=" in caplog.text
    assert ROOM not in caplog.text and "member_private" not in caplog.text
