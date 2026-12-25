"""Scope, review, export and delivery regressions for historical feedback."""

import asyncio
import json
import time

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, ExpressionLesson, ReviewItem, UtteranceFeedback
from dynamics_memory.services import feedback_review

A = "qq:GroupMessage:1"
B = "qq:GroupMessage:2"
DM = "qq:FriendMessage:u"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def case(rt, umo=A, text="正常", **kw):
    return rt.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=umo, persona_id="p", reply_text=text, trigger_text="你好", verdict="positive",
        signal_type="explicit_positive", confidence=.9, window_status="evaluated", **kw,
    ))


def lesson(rt, key, refs, *, umo="", actor="system", reason="feedback_distill"):
    return rt.store.feedback.upsert_lesson(ExpressionLesson(
        scope_type="group" if umo else "persona_global", umo=umo, lesson_key=key, persona_id="p",
        guidance=key, situation="日常", source_feedback_ids=refs,
    ), actor=actor, reason=reason)[0]


def active(rt, umo=B):
    return {ls.lesson_key for ls in rt.store.feedback.list_active_lessons(umo, persona_id="p")}


def test_filter_before_projection_and_keep_records(rt):
    fb = rt.store.feedback
    public = case(rt, target_member_id="a", replied_at=1000)
    second = case(rt, target_member_id="b", replied_at=5000)
    private = case(rt, DM, is_private=False)
    flagged = case(rt, A, is_private=True)
    hidden = case(rt, target_member_id="h")
    hidden_ev = rt.store.add_evidence(EvidenceTurn(umo=A, sender_id="h", text="隐藏的证据"))
    linked = case(rt, evidence_ids=[hidden_ev.id])
    gone = case(rt)
    for key, refs in {
        "private": [private.id], "flag": [flagged.id], "mixed": [public.id, private.id],
        "missing": [public.id, gone.id], "hidden": [hidden.id], "evidence": [linked.id],
        "missing_evidence": [case(rt, evidence_ids=[789]).id],
        "unknown": [case(rt, "unclassified").id], "empty": [], "public": [public.id, second.id],
    }.items():
        lesson(rt, key, refs)
    fb.delete_case(gone.id)
    lesson(rt, "manual", [], actor="admin", reason="manual_create")
    lesson(rt, "local", [private.id], umo=DM)
    lesson(rt, "wrong_room", [private.id], umo=B)
    rt.chronicle_store.hide_target(A, "member", "h")
    count = rt.store.fetchone("SELECT total_changes() AS n")
    assert active(rt) == {"manual", "public"}
    assert active(rt, DM) == {"manual", "public", "local"}
    assert active(rt, "qq:FriendMessage:other") == {"manual", "public"}
    assert rt.store.fetchone("SELECT total_changes() AS n") == count
    assert fb.paginate_lessons()["total"] == 13
    block, _, _ = rt.feedback_eval.build_reply_feedback_block(B, persona_id="p", consume=False)
    assert "manual" in block and "public" in block and "private" not in block


def test_revisions_cannot_clear_private_lineage(rt):
    fb = rt.store.feedback
    public, private = case(rt), case(rt, DM, is_private=True)
    record = lesson(rt, "old", [public.id])
    lesson(rt, "old", [private.id])
    fb.rollback_lesson(record.id, target_revision=1)
    fb.update_lesson(record.id, actor="admin", guidance="重写", status="active")
    assert fb.get_lesson(record.id).source_feedback_ids == [public.id]
    assert len(fb.list_lesson_revisions(record.id)) == 4
    assert not active(rt)
    local = lesson(rt, "local", [private.id], umo=DM)
    for kwargs in (dict(scope_type="persona_global"), dict(umo=B)):
        with pytest.raises(ValueError):
            fb.update_lesson(local.id, **kwargs)
    assert active(rt, DM) == {"local"}
    auto = lesson(rt, "auto", [])
    fb.update_lesson(auto.id, guidance="手动编辑")
    assert not active(rt)


@pytest.mark.parametrize("raw", ["[null]", "{}", "not-json", "[1.5]", "[]"])
def test_broken_source_snapshot_is_not_manual(rt, raw):
    record = lesson(rt, "broken", [case(rt).id])
    rt.store.execute("UPDATE expression_lessons SET source_feedback_ids_json=? WHERE id=?", (raw, record.id))
    assert not active(rt)


@pytest.mark.parametrize("mode", ["private", "wrong", "missing", "mixed", "hidden", "empty"])
def test_approval_cannot_promote_or_substitute_evidence_ids(rt, mode):
    private = case(rt, DM, is_private=True)
    public = case(rt, target_member_id="h")
    refs = {"private": [private.id], "wrong": [public.id], "missing": [901],
            "mixed": [private.id, public.id], "hidden": [public.id], "empty": []}[mode]
    if mode == "hidden":
        rt.chronicle_store.hide_target(A, "member", "h")
    review = rt.store.enqueue_review(ReviewItem(
        umo=DM if mode in ("private", "wrong") else A, domain="learning", kind="expression_lesson",
        title="待审", payload=dict(scope_type="persona_global", guidance="自然回应", source_feedback_ids=refs),
        evidence_ids=[public.id],
    ))
    with pytest.raises(ValueError):
        rt.feedback_distill.apply_review(review)
    assert rt.store.get_review(review.id).status == "pending"
    assert not active(rt)


def test_no_indirect_reuse_in_distill_export_replay_or_eval(rt):
    private = case(rt, DM, "私聊", is_private=True)
    old = lesson(rt, "私聊旧策略", [private.id])
    derived = case(rt, B, "污染回复", injected_lesson_ids=[old.id], user_prompt="污染提示")
    indirect = case(rt, B, "污染二次", injected_case_ids=[derived.id])
    lesson(rt, "污染再提炼", [indirect.id])
    clean = case(rt, B, "干净样本")
    pending = rt.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=B, persona_id="p", reply_text="污染待评", injected_lesson_ids=[old.id],
    ))
    prompts = []

    async def chat(prompt, **kwargs):
        prompts.append(prompt)
        return json.dumps({"group_lessons": [], "persona_global_lessons": []})

    rt.handle.hub.llm.bind_chat(chat)
    assert not active(rt)
    block, ids, _ = rt.feedback_eval.build_reply_feedback_block(B, persona_id="p", consume=False)
    assert "污染" not in block and ids == [clean.id]
    assert [row["id"] for row in feedback_review.queue(rt.store, B)["items"]] == [clean.id]
    with pytest.raises(ValueError):
        asyncio.run(feedback_review.replay(rt.store, rt.feedback_eval, derived.id, "", ""))
    asyncio.run(rt.feedback_eval.evaluate_matured_batch(B, force_all=True))
    assert rt.store.feedback.get_feedback(pending.id).window_status == "pending"
    out = asyncio.run(rt.feedback_distill.distill_lessons(B, force=True))
    assert out["distilled_cases"] == 1 and len(prompts) == 1
    assert "私聊" not in prompts[0] and "污染" not in prompts[0] and "干净" in prompts[0]
    for fmt in ("rl_trajectory", "sft", "kto"):
        export = rt.feedback_export.export_dataset(fmt=fmt, reviewed_only=False, anonymize=False, umo=B)
        assert export["count"] == 1 and "污染" not in export["jsonl"]


@pytest.mark.parametrize("umo", [DM, "qq:private_message:u", "qq:DirectMessage:u"])
def test_private_distill_stays_local_even_when_metadata_is_missing(rt, umo):
    source = case(rt, umo)

    async def chat(prompt, **kwargs):
        return json.dumps({"persona_global_lessons": [
            dict(lesson_key="local", guidance="放慢语速", source_feedback_ids=[source.id]),
        ]})

    rt.handle.hub.llm.bind_chat(chat)
    result = asyncio.run(rt.feedback_distill.distill_lessons(umo, force=True))
    assert result["group_lessons"] == 1 and result["global_lessons"] == 0
    assert active(rt, umo) == {"local"} and not active(rt)
    assert not rt.feedback_export.export_dataset(fmt="rl_trajectory", reviewed_only=False)["count"]


def test_cancel_after_local_projection_and_retry(rt, monkeypatch):
    fb = rt.store.feedback
    source = case(rt, target_member_id="u", replied_at=1000)
    second = case(rt, target_member_id="b", replied_at=5000)
    policy = lesson(rt, "策略", [source.id, second.id])
    projected = asyncio.Event()
    original = rt.feedback_eval.build_reply_feedback_block

    async def run():
        loop = asyncio.get_running_loop()

        def build(*args, **kwargs):
            result = original(*args, **kwargs)
            loop.call_soon_threadsafe(projected.set)
            return result

        async def recall(*args, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(rt.feedback_eval, "build_reply_feedback_block", build)
        monkeypatch.setattr(rt.recall_service, "recall", recall)
        ctx = ReplyContext(A, "1", "p", "你好", sender_id="u", extra={"speculative_prefetch": True})
        task = asyncio.create_task(rt._before_reply_context(ctx))
        await asyncio.wait_for(projected.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert fb.get_feedback(source.id).last_injected_at == fb.get_lesson(policy.id).last_injected_at == 0
    _, cases, lessons = original(A, persona_id="p", sender_id="u", consume=False)
    assert cases == [source.id] and lessons == [policy.id]
    now = time.time()
    for bot_id in ("x", "y"):
        event = ReplySentEvent(A, "1", "收到", persona_id="p", timestamp=now, metadata={
            "bot_msg_id": bot_id, "platform_msg_ids": ["receipt"], "trigger_sender_id": "u",
            "feedback_injected_case_ids": cases * 2, "feedback_injected_lesson_ids": lessons * 2,
        })
        asyncio.run(rt._on_reply_sent(event))
    assert fb.get_feedback(source.id).hit_count == fb.get_lesson(policy.id).hit_count == 1
    assert fb.paginate_cases(umo=A, window_status="pending")["total"] == 1
    assert rt.store.fetchone("SELECT count(*) AS n FROM evidence WHERE role='assistant'")["n"] == 1


def test_quarantined_key_collision_preserves_history(rt):
    old = lesson(rt, "collision", [case(rt, DM).id])
    clean = case(rt, B)

    async def chat(prompt, **kwargs):
        assert "collision" not in prompt
        return json.dumps({"persona_global_lessons": [
            dict(lesson_key="collision", guidance="本次学习", source_feedback_ids=[clean.id]),
        ]})

    rt.handle.hub.llm.bind_chat(chat)
    out = asyncio.run(rt.feedback_distill.distill_lessons(B, force=True))
    assert out["skipped_reason"] == "write_error"
    assert rt.store.feedback.get_lesson(old.id) == old
    assert not rt.store.feedback.get_feedback(clean.id).distilled


def test_delivery_failure_and_replay_without_message_ids(rt, monkeypatch):
    source = case(rt)
    fb = rt.store.feedback
    event = ReplySentEvent(A, "1", "收到", metadata={"feedback_injected_case_ids": [source.id]})

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(fb, "create_pending_utterance", fail)
        with pytest.raises(RuntimeError):
            asyncio.run(rt._on_reply_sent(event))
    assert not fb.get_feedback(source.id).hit_count
    assert not rt.store.fetchone("SELECT id FROM evidence")
    for _ in range(2):
        asyncio.run(rt._on_reply_sent(event))
    assert fb.get_feedback(source.id).hit_count == 1
    assert fb.paginate_cases(umo=A, window_status="pending")["total"] == 1


@pytest.mark.parametrize("source_kind", ["bot", "window", "history", "mixed"])
def test_loss_propagates_through_shared_and_cyclic_sources(rt, source_kind):
    ev = rt.store.add_evidence(EvidenceTurn(
        umo=A, persona_id="p", sender_id="author", role="assistant" if source_kind == "bot" else "user", text="来源",
    ))
    other = rt.store.add_evidence(EvidenceTurn(umo=A, sender_id="other", text="保留"))
    refs = {
        "bot": {"bot_evidence_id": ev.id},
        "window": {"reaction_window": [{"evidence_id": ev.id}]},
        "history": {"history_messages": [{"evidence_id": ev.id, "role": "user", "user_id": "author"}]},
        "mixed": {"evidence_ids": [ev.id, other.id]},
    }
    root = case(rt, target_member_id="a", replied_at=1000, **refs[source_kind])
    local = lesson(rt, "本地", [root.id], umo=A)
    child = case(rt, text="二次", target_member_id="b", replied_at=5000, injected_lesson_ids=[local.id])
    lesson(rt, "本地", [child.id], umo=A)
    lesson(rt, "通用", [root.id, child.id])
    case(rt, B, "三次", injected_lesson_ids=[rt.store.feedback.list_active_lessons(B)[0].id])
    lesson(rt, "人工", [], actor="admin", reason="manual_create")

    def exported():
        return rt.feedback_export.export_dataset(fmt="rl_trajectory", reviewed_only=False)["count"]

    assert active(rt, A) == {"本地", "通用", "人工"}
    assert exported() == 3
    rt.chronicle_store.hide_target(A, "member", "author")
    assert exported() == 0
    assert rt.store.delete_evidence(ev.id)
    rt.chronicle_store.unhide_target(A, "member", "author")
    assert active(rt, A) == active(rt, B) == {"人工"}
    assert exported() == 0


def test_persona_and_room_checked_even_after_valid_projection(rt):
    from dynamics_memory.services.feedback_lineage import FeedbackLineage

    source = case(rt)
    local = lesson(rt, "本地", [source.id], umo=A)
    foreign = rt.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=A, persona_id="other", reply_text="别的角色", injected_case_ids=[source.id],
    ))
    lineage = FeedbackLineage(rt.store)
    assert lineage.case(source) and lineage.lesson(local.to_dict(), A)
    assert not lineage.case(foreign)
    assert not lineage.lesson(local.to_dict(), B)
    assert not lineage.lesson(local.to_dict(), A, persona_id="other")
    lesson(rt, "污染", [foreign.id])
    assert not active(rt)
    turn = rt.store.add_evidence(EvidenceTurn(umo=A, persona_id="other", sender_id="u", text="消息"))
    wrong = case(rt, evidence_ids=[turn.id])
    assert not lineage.case(wrong)
    assert not lineage.case(case(rt, injected_lesson_ids=[lesson(
        rt, "错误来源", [wrong.id], umo=A
    ).id]))


def test_single_projection_shares_reads_and_next_projection_rechecks(rt, monkeypatch):
    from dynamics_memory.services.feedback_lineage import FeedbackLineage

    turn = rt.store.add_evidence(EvidenceTurn(umo=A, sender_id="u", text="消息"))
    source = case(rt, target_member_id="u", evidence_ids=[turn.id])
    lesson(rt, "群内", [source.id], umo=A)
    lesson(rt, "同成员第二条", [source.id], umo=A)
    loads = []
    original = FeedbackLineage._case

    def counted(self, key):
        loads.append(key)
        return original(self, key)

    monkeypatch.setattr(FeedbackLineage, "_case", counted)
    build = rt.feedback_eval.build_reply_feedback_block
    _, cases, lessons = build(A, persona_id="p", sender_id="u", consume=False)
    assert cases == [source.id] and len(lessons) == 2
    assert loads == [source.id]
    rt.store.execute("UPDATE evidence SET hidden=1 WHERE id=?", (turn.id,))
    assert build(A, persona_id="p", sender_id="u", consume=False) == ("", [], [])
    assert loads == [source.id, source.id]


def test_feedback_indexes_idempotent(rt):
    from dynamics_memory.store.feedback_store import install_feedback_indexes

    with rt.store.transaction() as conn:
        install_feedback_indexes(conn)
        install_feedback_indexes(conn)
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT payload_json FROM review_queue WHERE kind='expression_lesson' AND target_id=?",
            ("1",),
        ).fetchall()
        assert any("idx_feedback_review_target" in row["detail"] for row in plan)


def test_recorded_trigger_and_bot_remain_required_after_evaluation(rt):
    trigger = rt.store.add_evidence(EvidenceTurn(
        umo=A, persona_id="p", sender_id="author", message_id="trigger", text="问题",
    ))
    bot = rt.store.add_evidence(EvidenceTurn(
        umo=A, persona_id="p", sender_id="bot", role="assistant", text="回复",
    ))
    event = ReplySentEvent(A, "1", "回复", persona_id="p", metadata={
        "trigger_msg_id": "trigger", "trigger_sender_id": "author", "trigger_text": "问题",
        "rl_rollout": {"user_prompt": "[Current Turn] 问题"},
    })
    record = rt.feedback_eval.record_bot_reply(event, bot.id)
    saved = rt.store.feedback.save_evaluation(
        record.id, verdict="positive", signal_type="explicit_positive", is_cold_room=False,
        confidence=.9, reward=.8, reward_breakdown={}, tags=[], diagnosis="", suggested_rewrite="",
        eval_model="test", followup_count=0, reaction_summary="", reaction_window=[],
        evidence_ids=[], window_closed_at=time.time(),
    )
    assert saved.evidence_ids == [trigger.id] and saved.bot_evidence_id == bot.id

    def export():
        return rt.feedback_export.export_dataset(fmt="kto", umo=A, reviewed_only=False, anonymize=False)

    assert export()["count"] == 1 and "[Current Turn]" in export()["jsonl"]
    assert rt.store.delete_evidence(trigger.id)
    assert export()["count"] == 0
