"""Learning attribution, review snapshots and live projection of versioned evidence."""

import pytest

from dynamics_memory.models import EvidenceTurn, LearningTrait, ReviewItem
from dynamics_memory.services.decision_context import compute_speaker_familiarity
from dynamics_memory.services.learning import LearningService
from dynamics_memory.services.member_identity import directory, preview_subject
from dynamics_memory.services.speaker_recall import resolve_mentioned_members
from dynamics_memory.store import UnifiedMemoryStore, review_board
from dynamics_memory.store.learning_signals import status, submit

ROOM = "qq:GroupMessage:42"


@pytest.fixture
def service(tmp_path):
    store = UnifiedMemoryStore(tmp_path / "learning.sqlite")
    try:
        yield LearningService(store)
    finally:
        store.close()


def evidence(service, member="101", text="我爱喝茶", **kwargs):
    return service.store.add_evidence(EvidenceTurn(ROOM, member, text, persona_id="p", **kwargs))


def propose(service, *turns, category="preference", member="", auto=False):
    return service.propose_trait(
        umo=ROOM, persona_id="p", category=category, trait_key="饮料", value={"text": "喜欢咖啡"},
        member_id=member, evidence_ids=[t.id for t in turns], auto_approve=auto,
    )


def project(service, member="101"):
    return service.build_reply_context_block(ROOM, persona_id="p", sender_id=member, query="饮料", address=None)


def test_ambiguity_never_defaults_to_first_speaker(service):
    a = evidence(service, timestamp=1)
    b = evidence(service, "102", "我喜欢咖啡", timestamp=2)
    for refs in ((a, b), (b, a)):
        for category in ("preference", "typing_habit", "relationship"):
            with pytest.raises(ValueError, match="成员"):
                propose(service, *refs, category=category)
    with pytest.raises(ValueError, match="成员"):
        propose(service, b, member="101", auto=True)
    with pytest.raises(ValueError, match="成员"):
        propose(service, evidence(service, "bot", role="assistant"))
    assert not service.store.list_reviews(ROOM)["items"] and not service.store.list_traits(ROOM)
    res = propose(service, a, b, member="102")
    service.apply_review(service.store.get_review(res["review"]["id"]))
    assert "咖啡" not in project(service) and "咖啡" in project(service, "102")
    # A relationship can cite evidence from other participants.
    proposed = propose(service, b, a, member="103", category="relationship")
    service.apply_review(service.store.get_review(proposed["review"]["id"]))
    assert "咖啡" in project(service, "103")


def change_source(store, turn, action):
    if action == "delete":
        store.delete_evidence(turn.id)
    elif action == "hide":
        store.update_evidence(turn.id, hidden=True)
    elif action == "edit":
        store.execute("UPDATE evidence SET text='改口' WHERE id=?", (turn.id,))
    elif action == "restore_text":
        store.update_evidence(turn.id, text="改口")
        store.update_evidence(turn.id, text=turn.text)
    elif action == "revoke":
        store.execute('''UPDATE evidence SET metadata_json='{"recalled":true}' WHERE id=?''', (turn.id,))
    elif action == "persona":
        store.execute("UPDATE evidence SET persona_id='other' WHERE id=?", (turn.id,))


@pytest.mark.parametrize("when", ["pending", "approved"])
@pytest.mark.parametrize("action", ["delete", "hide", "edit", "restore_text", "revoke", "persona"])
def test_expired_member_sources_cannot_reach_reply_or_member_tools(service, when, action):
    turn = evidence(service, text="我喜欢咖啡")
    store = service.store
    review = store.get_review(propose(service, turn)["review"]["id"])
    if when == "approved":
        trait = service.apply_review(review)
        service.update_trait(trait.id, value={"text": "咖啡加奶"})
        assert "咖啡加奶" in project(service)
        assert "_learning_sources" not in str(store.list_trait_revisions(trait.id))
    change_source(store, turn, action)
    store.close()
    if when == "pending":
        with pytest.raises(ValueError):
            service.apply_review(review)
        assert store.get_review(review.id).status == "pending"
    assert not project(service) and not store.list_traits(ROOM)
    assert not store.traits.paginate_traits(ROOM)["total"]
    assert all(not item["traits"] for item in store.traits.list_member_profiles(ROOM)["items"])


def test_group_signals_and_impressions_keep_independent_sources(service):
    a, b = evidence(service), evidence(service, "102", "再来一杯")
    store = service.store
    review = store.get_review(propose(service, a, b, category="slang")["review"]["id"])
    store.upsert_trait(LearningTrait(ROOM, "impression", "card", {"summary": "经常聊天"},
                                     member_id="101", persona_id="p", evidence_ids=[a.id, b.id]))
    store.mark_evidence_extracted([a.id, b.id])
    assert "经常聊天" in project(service)
    assert compute_speaker_familiarity(store, ROOM, "101", persona_id="p")["has_impression"]
    store.update_evidence(b.id, text="换个话题")
    with pytest.raises(ValueError):
        service.apply_review(review)
    assert "经常聊天" not in project(service)
    assert not compute_speaker_familiarity(store, ROOM, "101", persona_id="p")["has_impression"]


def test_legacy_single_source_and_uncited_manual_edits(service):
    store = service.store
    turn = evidence(service)
    item = store.enqueue_review(ReviewItem(
        ROOM, "learning", "learning_trait", "茶", persona_id="p", evidence_ids=[turn.id],
        payload=dict(member_id="101", category="preference", trait_key="饮料", value={"text": "喝茶"}),
    ))
    service.apply_review(item)
    assert "喝茶" in project(service)
    # Pre-upgrade traits have no version map. An edit after upgrade invalidates them too.
    store.execute("UPDATE learning_traits SET value_json=json_remove(value_json,'$._learning_sources')")
    assert "喝茶" in project(service)
    store.update_evidence(turn.id, text="只喝白水")
    assert not project(service)
    manual = service.create_manual_trait(umo=ROOM, persona_id="p", member_id="101", category="preference",
                                         trait_key="饮料", value={"text": "喝白水"}, auto_approve=False)
    saved = service.apply_review(store.get_review(manual["review"]["id"]))
    service.update_trait(saved.id, value={"text": "喝温水"})
    assert "喝温水" in project(service)
    service.rollback_trait(saved.id, target_revision=1)
    assert not project(service)


def test_speaker_projection_does_not_visit_other_member_sources(service):
    store = service.store
    for i in range(50):
        propose(service, evidence(service, str(i + 101)), auto=True)
    queries = []
    with store.transaction() as conn:
        conn.set_trace_callback(queries.append)
        try:
            assert "咖啡" in project(service)
        finally:
            conn.set_trace_callback(None)
    reads = [sql for sql in queries if "SELECT" in sql]
    assert len(reads) == 2 and "member_id IN" in reads[0]


def test_edited_weak_signal_cannot_be_promoted_or_combined(service):
    turn = evidence(service)
    result = propose(service, turn, category="slang")
    service.store.update_evidence(turn.id, text="换个话题")
    assert not status(service.store, {"umo": ROOM})["items"][0]["available"]
    with pytest.raises(ValueError):
        submit(service.store, dict(umo=ROOM, persona_id="p", signal_id=result["signal_id"], confirm=True))
    assert propose(service, evidence(service, "102"), category="slang")["status"] == "accumulating"


def test_hidden_quote_owner_blocks_pending_and_active_sources(service):
    turn = evidence(service, metadata={"quoted_author_id": "102"})
    proposed = propose(service, turn)
    propose(service, turn, auto=True)
    assert "咖啡" in project(service)
    service.store.execute("INSERT INTO privacy_hides(umo,target_type,target_id,created_at) VALUES(?,'member','102',1)",
                          (ROOM,))
    with pytest.raises(ValueError):
        service.apply_review(service.store.get_review(proposed["review"]["id"]))
    assert not project(service)


def test_hidden_impression_evidence_removes_alias_in_directory_and_preview(service):
    store = service.store
    turn = evidence(service)
    store.relations.upsert_member(ROOM, "101", "小光同学", message_count=40)
    store.upsert_trait(LearningTrait(ROOM, "impression", "card", {"aliases": ["晨曦微光"], "summary": "爱看日出"},
                                     member_id="101", persona_id="p", evidence_ids=[turn.id]))
    assert directory(store, [ROOM], "p")["101"]["has_impression"]
    assert preview_subject(store, ROOM, "p", "晨曦微光")["member_id"] == "101"
    assert resolve_mentioned_members(store, [ROOM], "晨曦微光", persona_id="p")
    store.update_evidence(turn.id, hidden=True)
    assert not directory(store, [ROOM], "p")["101"]["has_impression"]
    assert not preview_subject(store, ROOM, "p", "晨曦微光")
    assert not resolve_mentioned_members(store, [ROOM], "晨曦微光", persona_id="p")
    assert preview_subject(store, ROOM, "p", "小光同学")["member_id"] == "101"


@pytest.mark.parametrize("category", ["preference", "typing_habit"])
@pytest.mark.parametrize(("author", "role"), [("101", "assistant"), ("102", "user")])
def test_legacy_trait_requires_own_user_source(service, category, author, role):
    store = service.store
    source = evidence(service, author, role=role)
    store.execute('''INSERT INTO learning_traits(umo,persona_id,member_id,category,trait_key,value_json,
        evidence_ids_json,status,updated_at) VALUES(?,'p','101',?,'习惯','{"text":"错归"}',?,'active',0)''',
        (ROOM, category, store.dumps_json([source.id])))
    assert "错归" not in project(service)
    assert not store.traits.paginate_traits(ROOM)["total"]
    assert store.list_traits(ROOM, status="all")


def test_recalled_weak_signal_is_never_counted_or_batch_approved(service):
    store = service.store
    a, b, c = evidence(service), evidence(service, "102"), evidence(service, "103")
    first = propose(service, a, category="slang")
    change_source(store, a, "revoke")
    assert not status(store, {"umo": ROOM})["items"][0]["available"]
    with pytest.raises(ValueError):
        submit(store, dict(umo=ROOM, persona_id="p", signal_id=first["signal_id"], confirm=True))
    assert propose(service, b, category="slang")["status"] == "accumulating"
    second = propose(service, c, category="slang")["review"]
    assert second["evidence_ids"] == [b.id, c.id]
    item = store.get_review(second["id"])
    assert not review_board.manual_only(store, item)
    change_source(store, c, "revoke")
    assert review_board.manual_only(store, item)
    page = review_board.board(store, {"umo": ROOM})
    assert not page["daily"] and page["groups"][0]["evidence"] == 0
    with pytest.raises(ValueError):
        review_board.require_batch(store, item.id)
    with pytest.raises(ValueError):
        service.apply_review(item)


def test_reextract_edited_signals_only_before_review(service):
    store = service.store
    a, b = evidence(service), evidence(service, "102")
    assert propose(service, a, category="slang")["status"] == "accumulating"
    assert propose(service, a, category="slang")["status"] == "duplicate"
    store.update_evidence(a.id, text="重新解释相关用法")
    assert propose(service, b, category="slang")["status"] == "accumulating"
    refreshed = propose(service, a, category="slang")["review"]
    assert refreshed["evidence_ids"] == [a.id, b.id]
    assert not review_board.manual_only(store, store.get_review(refreshed["id"]))
    store.update_evidence(a.id, text="又一次解释")
    assert propose(service, a, category="slang")["status"] == "duplicate"
    assert review_board.manual_only(store, store.get_review(refreshed["id"]))
    assert store.list_reviews(ROOM)["total"] == 1
