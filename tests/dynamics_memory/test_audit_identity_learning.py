"""Learning gate and revision-bound approval transitions, without calling a model."""
import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.services.learning import LearningService
from dynamics_memory.store import UnifiedMemoryStore

ROOM = "qq:GroupMessage:42"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def propose(rt, text="喜欢浓茶"):
    ev = rt.store.add_evidence(EvidenceTurn(ROOM, "101", "我" + text, persona_id="p"))
    prop = rt.learning_service.propose_trait(
        umo=ROOM, persona_id="p", member_id="101", category="preference", trait_key="饮料",
        value={"text": text}, evidence_ids=[ev.id],
    )
    return prop["review"]["id"]


@pytest.mark.parametrize("change", ["edit", "hide", "delete", "another_approval", "restore_same_text"])
def test_m18_stale_rollback_is_atomic_conflict(rt, change):
    rid = propose(rt)
    tid = rt.extraction_service.approve_review(rid)["trait"]["id"]
    if change == "hide":
        rt.learning_service.update_trait(tid, status="hidden")
    elif change == "delete":
        rt.store.traits.delete_trait(tid)
    elif change == "another_approval":
        rt.extraction_service.approve_review(propose(rt, "喜欢咖啡"))
    else:
        rt.learning_service.update_trait(tid, value={"text": "喜欢酸奶"})
        if change == "restore_same_text":
            rt.learning_service.update_trait(tid, value={"text": "喜欢浓茶"})

    def state():
        return rt.store.get_trait(tid), rt.store.get_review(rid), rt.store.list_trait_revisions(tid)

    before = state()
    with pytest.raises(ValueError, match="conflict|stale"):
        asyncio.run(rt.handle.panel.dispatch("POST", "/api/dynamics/memory/reviews/action",
                                            body={"review_id": rid, "action": "rollback"}))
    assert state() == before


def test_m18_latest_rollback_preserves_previous_value_and_evidence(rt):
    first = rt.extraction_service.approve_review(propose(rt))["trait"]
    rid = propose(rt, "喜欢咖啡")
    rt.extraction_service.approve_review(rid)
    restored = rt.extraction_service.rollback_review(rid)["trait"]
    assert restored["revision"] == 3 and restored["status"] == "active"
    assert restored["value"] == first["value"] and restored["evidence_ids"] == first["evidence_ids"]
    assert rt.store.get_review(rid).status == "rolled_back"


@pytest.mark.parametrize("rollback", [False, True])
def test_m18_failure_to_write_the_review_never_commits_trait(rt, monkeypatch, rollback):
    rid = propose(rt)
    if rollback:
        rt.extraction_service.approve_review(rid)
    before = rt.store.get_trait(1), rt.store.get_review(rid), rt.store.list_trait_revisions(1)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("failure saving approval")

    monkeypatch.setattr(rt.store, "set_review_status", fail)
    with pytest.raises(sqlite3.OperationalError):
        (rt.extraction_service.rollback_review if rollback else rt.extraction_service.approve_review)(rid)
    assert (rt.store.get_trait(1), rt.store.get_review(rid), rt.store.list_trait_revisions(1)) == before


def test_m18_only_one_writer_can_rollback_a_single_approval(rt):
    rid = propose(rt)
    tid = rt.extraction_service.approve_review(rid)["trait"]["id"]
    review = rt.store.get_review(rid)
    peer = UnifiedMemoryStore(rt.db_path)
    peer.init()

    def rollback(service):
        try:
            return service.rollback_review(review)["trait"]["status"]
        except ValueError:
            return "conflict"

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(rollback, [rt.learning_service, LearningService(peer)]))
        assert sorted(results) == ["conflict", "rolled_back"]
        assert rt.store.get_trait(tid).status == "rolled_back"
    finally:
        peer.close()


def event(mid):
    return TurnEvent(ROOM, "42", "101", "甲", "我经常找小乙一起去吃火锅", persona_id="p", message_id=mid,
                     metadata={"mentioned_ids": ["102"]})


def extracted(eid):
    return {"memories": [{"content": "甲经常吃火锅", "evidence_ids": [eid]}], "traits": [
        {"category": "relationship", "member_id": "101", "trait_key": "同伴",
         "value": {"text": "经常找小乙"}, "evidence_ids": [eid]}]}


@pytest.mark.parametrize("method", ["manual_payload", "batch", "switched_off_in_flight"])
def test_m19_no_social_collection_but_memory_still_works(rt, method):
    rt.config.update(learning_enabled=False, learning_group_relations_enabled=True)
    asyncio.run(rt._on_turn_ingested(event("off")))
    assert not rt.store.fetchall("SELECT 1 FROM social_members")
    assert not rt.store.fetchall("SELECT 1 FROM social_relations")
    svc = rt.extraction_service
    turns = rt.store.list_unextracted_evidence(ROOM)
    if method == "manual_payload":
        stats = asyncio.run(svc.apply_extraction_payload(ROOM, "p", turns, extracted(turns[0].id), acknowledge=True))
    else:
        async def chat(prompt, **kwargs):
            if method == "batch":
                assert '"traits":[]' in kwargs["system"]
            rt.config["learning_enabled"] = False
            return json.dumps(extracted(json.loads(prompt)["evidence"][0]["id"]))

        rt.config["learning_enabled"] = method == "switched_off_in_flight"
        rt.handle.hub.llm.bind_chat(chat)
        stats = asyncio.run(svc.extract_pending_turns(ROOM, min_turns=1))
    assert stats["memories_added"] == 1 and stats["traits_queued"] == 0
    assert not rt.store.list_reviews(ROOM, domain="learning")["items"]
    assert not rt.store.list_unextracted_evidence(ROOM)
    rt.config["learning_enabled"] = True
    asyncio.run(rt._on_turn_ingested(event("on")))
    assert rt.store.fetchone("SELECT score,hits FROM social_relations") == {"score": 5.0, "hits": 1}
    turns = rt.store.list_unextracted_evidence(ROOM)
    stats = asyncio.run(svc.apply_extraction_payload(ROOM, "p", turns, extracted(turns[0].id), acknowledge=True))
    assert stats["traits_queued"] == 1
    assert rt.store.list_reviews(ROOM, domain="learning")["total"] == 1


def test_m19_saved_learning_is_retained_but_not_injected_or_refreshed(rt):
    saved = rt.impression_service.save_impression(ROOM, "101", {
        "summary": "喜欢阅读", "member_name": "甲同学", "aliases": ["甲同学"],
        "highlights": ["兴趣：阅读", "活动：读书会", "周末：下棋"],
    }, persona_id="p")
    rt.config["learning_enabled"] = False

    async def unexpected_chat(*args, **kwargs):
        pytest.fail("disabled learning must not call the impression model")

    result = asyncio.run(rt.impression_service.refresh_member_impression(
        ROOM, "101", persona_id="p", force=True, llm_chat=unexpected_chat))
    assert result["reason"] == "learning_disabled"
    ctx = ReplyContext(ROOM, "42", "p", "我是谁", "101", "甲同学", extra={"speculative_prefetch": True})
    asyncio.run(rt._before_reply_context(ctx))
    assert "喜欢阅读" not in str(ctx.system_blocks)
    assert not rt.decision_ctx.build_signals(ROOM, user_id="101", persona_id="p")["familiarity"]["has_impression"]
    assert not asyncio.run(rt.commands.tool_recall_memory(ROOM, "我是谁", sender_id="101", persona_id="p"))["impressions"]
    assert not asyncio.run(rt.commands.tool_query_group_social(ROOM, "101", persona_id="p"))["traits"]
    assert rt.store.get_trait(saved.id) == saved


def test_m19_queued_off_turn_does_not_suppress_next_enabled_batch(rt):
    rt.config["learning_enabled"] = False
    asyncio.run(rt._on_turn_ingested(event("off")))
    rt.config["learning_enabled"] = True
    asyncio.run(rt._on_turn_ingested(event("on")))
    seen = []

    async def chat(prompt, **kwargs):
        rows = json.loads(prompt)["evidence"]
        seen.append([r["id"] for r in rows])
        return json.dumps(extracted(rows[0]["id"]))

    rt.handle.hub.llm.bind_chat(chat)
    for expected in (0, 1):
        stats = asyncio.run(rt.extraction_service.extract_pending_turns(ROOM, min_turns=1))
        assert stats["traits_queued"] == expected and stats["processed_turns"] == 1
    assert seen == [[1], [2]]
    assert rt.store.list_reviews(ROOM, domain="learning")["items"][0]["evidence_ids"] == [2]


def test_m19_direct_proposal_disabled_is_not_enqueued_or_auto_approved(rt):
    ev = rt.store.add_evidence(EvidenceTurn(ROOM, "101", "我爱喝牛奶", persona_id="p"))
    rt.config["learning_enabled"] = False
    for auto in (True, False):
        outcome = rt.learning_service.propose_trait(
            umo=ROOM, persona_id="p", member_id="101", category="preference", trait_key="饮料",
            value={"text": "喜欢牛奶"}, evidence_ids=[ev.id], auto_approve=auto,
        )
        assert outcome == {"status": "skipped", "reason": "learning_disabled"}
    assert not rt.store.list_traits(ROOM)
    assert not rt.store.list_reviews(ROOM)["items"]


def test_m19_inflight_analysis_stops_when_learning_disabled(rt):
    asyncio.run(rt._on_turn_ingested(event("live")))

    async def chat(prompt, **kwargs):
        assert "固定返回" not in kwargs["system"]
        rt.config["learning_enabled"] = False
        return json.dumps(extracted(json.loads(prompt)["evidence"][0]["id"]))

    rt.handle.hub.llm.bind_chat(chat)
    stats = asyncio.run(rt.extraction_service.extract_pending_turns(ROOM, min_turns=1))
    assert stats["memories_added"] == 1 and not stats["traits_queued"]
    assert not rt.store.list_reviews(ROOM, domain="learning")["items"]
