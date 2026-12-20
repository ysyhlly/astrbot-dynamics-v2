"""Regression cases using only synthetic records in an in-memory database."""

import pytest

from dynamics_memory.models import CultureEntry, EvidenceTurn, ExpressionLesson, ReviewItem, UtteranceFeedback
from dynamics_memory.services.chronicle import ChronicleService
from dynamics_memory.services.feedback_export import FeedbackExportService
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore

A = "qq:GroupMessage:synthetic-a"
B = "qq:GroupMessage:synthetic-b"


@pytest.fixture
def store():
    db = UnifiedMemoryStore(":memory:")
    try:
        yield db
    finally:
        db.close()


@pytest.mark.parametrize("change", ["hide_member", "delete"])
def test_pending_culture_loses_its_only_source(store, change):
    service = ChronicleService(store, ChronicleStore(store), None)
    turn = store.add_evidence(EvidenceTurn(umo=A, sender_id="author", text="合成词"))
    result = service.submit_culture(
        A, {"name": "合成词", "meaning": "合成释义", "evidence_ids": [turn.id]}, [turn]
    )
    review = store.get_review(result["review"]["id"])
    if change == "hide_member":
        service.cstore.hide_target(A, "member", turn.sender_id)
    else:
        assert store.delete_evidence(turn.id)
    assert not store.get_evidence_by_ids(A, [turn.id])
    with pytest.raises(ValueError):
        service.apply_review(review)
    assert not service.cstore.list_culture(A)
    assert store.get_review(review.id).status == "pending"


def test_reject_legacy_culture_before_unhide_does_not_publish(store):
    repo = ChronicleStore(store)
    entry = repo.upsert_culture(CultureEntry(A, "旧词", "slang", "未审释义", status="hidden"))
    target = str(entry.id)
    repo.hide_target(A, "culture", target)
    review = store.enqueue_review(ReviewItem(
        umo=A, domain="chronicle", kind="chronicle_culture", target_id=target,
        title="历史提案", payload=entry.to_dict(), before={"status": "pending"},
    ))
    migrated = ChronicleStore(store)
    ChronicleService(store, migrated, None).reject_review(review)
    assert store.get_review(review.id).status == "rejected"
    migrated.unhide_target(A, "culture", target)
    assert not migrated.list_culture(A)


def _case(store, text, **kwargs):
    return store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=A, persona_id="p", trigger_text="合成问题", reply_text=text,
        verdict="positive", signal_type="explicit_positive", confidence=0.9,
        window_status="evaluated", **kwargs,
    ))


def test_indirect_deleted_evidence_blocks_global_lesson(store):
    turn = store.add_evidence(EvidenceTurn(umo=A, sender_id="author", text="合成来源"))
    source = _case(store, "来源", evidence_ids=[turn.id])
    derived = _case(store, "派生", injected_case_ids=[source.id])
    fb = store.feedback
    for key, case in (("direct", source), ("indirect", derived)):
        fb.upsert_lesson(ExpressionLesson(
            scope_type="persona_global", umo="", persona_id="p", lesson_key=key,
            guidance=key, situation="合成场景", source_feedback_ids=[case.id],
        ), reason="feedback_distill")
    assert len(fb.list_active_lessons(B, persona_id="p")) == 2
    assert store.delete_evidence(turn.id)
    assert [x.lesson_key for x in fb.list_active_lessons(B, persona_id="p")] == []


def test_deleting_hidden_evidence_does_not_restore_export(store):
    turn = store.add_evidence(EvidenceTurn(umo=A, sender_id="author", text="合成来源"))
    _case(store, "合成回复", evidence_ids=[turn.id])
    service = FeedbackExportService(store)

    def count():
        return service.export_dataset(fmt="rl_trajectory", reviewed_only=False, umo=A)["count"]

    assert count() == 1
    ChronicleStore(store).hide_target(A, "member", turn.sender_id)
    assert count() == 0
    assert store.delete_evidence(turn.id)
    assert count() == 0
