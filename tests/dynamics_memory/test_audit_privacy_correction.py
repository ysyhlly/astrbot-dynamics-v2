"""M01: an injected ID or a familiar display name is never proof of ownership."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import ReplySentEvent, TurnEvent
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services.memory_correction import MemoryCorrectionService
from dynamics_memory.store import UnifiedMemoryStore
from dynamics_memory.store.memory_conflicts import transition

U = "qq:GroupMessage:42"
P = "p1"


@pytest.fixture
def db():
    store = UnifiedMemoryStore(":memory:")
    store.init()
    try:
        yield store
    finally:
        store.close()


def correct(db, old, *, during_chat=None):
    async def chat(prompt, **kwargs):
        payload = json.loads(prompt)
        assert old.id in [m["id"] for m in payload["candidate_memories"]]
        if during_chat:
            during_chat()
        return json.dumps({"self_corrections": [
            {"old_memory_id": old.id, "corrected_content": "小乙喜欢可乐", "atom_type": "preference"}
        ]})

    service = MemoryCorrectionService(db, SimpleNamespace(llm=SimpleNamespace(chat=chat)), {"enable_vectors": False})
    service.record_reply_memory_link(ReplySentEvent(
        umo=U, group_id="42", persona_id=P, reply_text="你喜欢雪碧吧",
        metadata={"bot_msg_id": "b1", "trigger_sender_id": "b", "injected_memory_ids": [old.id]},
    ))
    event = TurnEvent(
        umo=U, group_id="42", persona_id=P, sender_id="b", sender_name="小乙", text="你记错了，我喜欢的是可乐",
        metadata={"reply_to_id": "b1", "reply_to_sender_id": "bot"},
    )
    turn = db.add_evidence(EvidenceTurn(U, "b", event.text, persona_id=P, metadata=event.metadata))
    return asyncio.run(service.process_quoted_correction(event, evidence_id=turn.id))


@pytest.mark.parametrize(("authors", "meta"), [
    (["a"], {}),
    (["a"], {"corrected_by": "b"}),
    (["b"] * 5 + ["a"], {}),
    ([], {}),
    (["b"], {"subject_member_id": "a"}),
    (["b"], {"hearsay": True, "reported_by": "b"}),
    (["bot"], {}),
])
def test_wrong_candidate_goes_to_review_without_replacing_or_publishing(db, authors, meta):
    turns = [db.add_evidence(EvidenceTurn(
        U, uid, "我喜欢雪碧", persona_id=P, role="assistant" if uid == "bot" else "user"
    )) for uid in authors]
    old = db.add_memory(MemoryRecord(
        U, "小甲喜欢雪碧", persona_id=P, entities=["小乙", "雪碧"], metadata=meta,
        evidence_ids=[t.id for t in turns],
    ))
    result = correct(db, old)
    assert db.get_memory(old.id) == old
    assert [db.get_evidence(t.id) for t in turns] == turns
    assert result["self_corrected"] == 0 and result["conflicts_queued"] == 1
    review = db.get_review(result["hearsay_results"][0]["review_id"])
    assert (review.kind, review.target_id, review.status) == ("memory_conflict", str(old.id), "pending")
    assert db.get_memory(review.payload["new_memory_id"]).status == "pending"
    assert db.list_memories(U)["total"] == 1
    transition(db, review.id, "rejected", "admin")
    assert db.get_memory(old.id) == old
    assert db.get_memory(review.payload["new_memory_id"]).status == "rejected"


@pytest.mark.parametrize(("text", "metadata"), [
    ("小甲喜欢雪碧", {}),
    ("我喜欢雪碧", {"quoted_author_id": "a"}),
    ("我喜欢雪碧", {"source_sender_ids": ["a", "b"]}),
    ("我喜欢雪碧", {"history": [{"user_id": "a"}]}),
])
def test_sole_reporter_and_mixed_origin_cannot_establish_ownership(db, text, metadata):
    source = db.add_evidence(EvidenceTurn(U, "b", text, persona_id=P, metadata=metadata))
    old = db.add_memory(MemoryRecord(U, "小甲喜欢雪碧", persona_id=P, evidence_ids=[source.id]))
    result = correct(db, old)
    assert db.get_memory(old.id) == old
    assert result["self_corrected"] == 0 and result["conflicts_queued"] == 1


def test_concurrent_draft_edit_blocks_approval_and_reject_does_not_overwrite_it(db):
    source = db.add_evidence(EvidenceTurn(U, "a", "我喜欢雪碧", persona_id=P))
    old = db.add_memory(MemoryRecord(U, "小甲喜欢雪碧", persona_id=P, evidence_ids=[source.id]))
    result = correct(db, old)
    review = db.get_review(result["hearsay_results"][0]["review_id"])
    edited = db.update_memory(review.payload["new_memory_id"], content="人工修订")
    with pytest.raises(ValueError, match="Stale"):
        transition(db, review.id, "approved", "admin")
    transition(db, review.id, "rejected", "admin")
    assert db.get_memory(edited.id) == edited and db.get_memory(old.id) == old


def test_ownership_review_is_actionable_and_rollback_does_not_publish_draft(db):
    source = db.add_evidence(EvidenceTurn(U, "a", "我喜欢雪碧", persona_id=P))
    old = db.add_memory(MemoryRecord(U, "喜欢雪碧", persona_id=P, evidence_ids=[source.id]))
    result = correct(db, old)
    assert result["self_corrected"] == 0 and result["conflicts_queued"] == 1
    review = db.get_review(result["hearsay_results"][0]["review_id"])
    new_id = review.payload["new_memory_id"]
    transition(db, review.id, "approved", "admin")
    assert db.get_memory(old.id).superseded_by == new_id
    assert db.get_memory(new_id).status == "active"
    transition(db, review.id, "rolled_back", "admin")
    assert db.get_memory(old.id).status == "active"
    assert db.get_memory(new_id).status == "rolled_back"


def test_self_authored_evidence_still_allows_immediate_correction_and_rollback(db):
    source = db.add_evidence(EvidenceTurn(U, "b", "我喜欢雪碧", persona_id=P))
    old = db.add_memory(MemoryRecord(U, "喜欢雪碧", persona_id=P, evidence_ids=[source.id]))
    result = correct(db, old)
    assert result["self_corrected"] == 1 and result["conflicts_queued"] == 0
    change = result["self_results"][0]
    assert db.get_memory(old.id).superseded_by == change["new_memory_id"]
    assert db.get_memory(change["new_memory_id"]).metadata["corrected_by"] == "b"
    transition(db, change["audit_review_id"], "rolled_back", "admin")
    assert db.get_memory(old.id).status == "active"


def test_hidden_or_changed_target_is_not_queued_from_stale_model_output(db):
    turn = db.add_evidence(EvidenceTurn(U, "a", "我喜欢雪碧", persona_id=P))
    old = db.add_memory(MemoryRecord(U, "小甲喜欢雪碧", persona_id=P, evidence_ids=[turn.id]))
    result = correct(db, old, during_chat=lambda: db.update_evidence(turn.id, hidden=True))
    assert not any(result[key] for key in ("self_corrected", "conflicts_queued", "hearsay_added"))
    assert db.list_memories(U, status="all")["total"] == 1
