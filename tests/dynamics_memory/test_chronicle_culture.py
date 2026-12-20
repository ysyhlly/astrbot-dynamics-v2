"""Culture snapshot isolation, historical conflicts and group-scoped search."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from dynamics_memory.models import CultureEntry, EvidenceTurn, ReviewItem
from dynamics_memory.services.chronicle import ChronicleService
from dynamics_memory.services.commands import MemoryCommandSuite
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore


@pytest.fixture
def service():
    store = UnifiedMemoryStore(":memory:")
    try:
        for i in range(1, 5):
            store.add_evidence(EvidenceTurn(umo="g", sender_id=str(i), text="词"))
        yield ChronicleService(store, ChronicleStore(store), None)
    finally:
        store.close()


def submit(service, meaning, ids=(1,), **extra):
    turns = service.store.get_evidence_by_ids("g", [1, 2, 3, 4])
    raw = {"name": "词", "meaning": meaning, "evidence_ids": list(ids), **extra}
    return service.submit_culture("g", raw, turns)


def pending(service, meaning, **extra):
    result = submit(service, meaning, **extra)
    assert result["status"] == "pending_review"
    return service.store.get_review(result["review"]["id"])


def test_approved_snapshot_reject_apply_rollback(service):
    repo = service.cstore
    base = submit(service, "原义", (1, 2), aliases=["老词"], usage="旧用法")["culture"]
    tid = base["id"]
    first = pending(service, "候选甲", ids=(3,), aliases=["甲"], subjects=["A"],
                    usage="甲用法", origin={"text": "甲"}, timeline=[{"t": 1}], risk=True)
    second = pending(service, "候选乙", ids=(4,))
    third = pending(service, "多来源改写", ids=(3, 4))
    assert repo.get_culture(tid).to_dict() == base
    assert repo.list_culture("g")[0].to_dict() == base
    service.reject_review(second)
    assert repo.get_culture(tid).to_dict() == base
    snapshot = first.payload.copy()
    first.payload["meaning"] = "外部修改"
    service.apply_review(first)
    applied = repo.get_culture(tid)
    assert applied.to_dict() == dict(snapshot, status="approved", updated_at=applied.updated_at)
    with pytest.raises(ValueError, match="conflict"):
        service.apply_review(third)
    assert service.store.get_review(third.id).status == "pending"
    service.rollback_review(first)
    restored = repo.get_culture(tid)
    assert restored.to_dict() == dict(base, updated_at=restored.updated_at)
    with pytest.raises(ValueError):
        service.apply_review(third)
    service.reject_review(third)
    assert repo.get_culture(tid) == restored


def test_pending_siblings_and_stale_rollback(service):
    first = pending(service, "一")
    second = pending(service, "二")
    service.reject_review(first)
    service.apply_review(second)
    assert service.cstore.list_culture("g")[0].meaning == "二"
    service.cstore.update_culture(int(first.target_id), meaning="手工修订")
    with pytest.raises(ValueError, match="conflict"):
        service.rollback_review(second)
    assert service.cstore.list_culture("g")[0].meaning == "手工修订"


def test_concurrent_decisions(service):
    candidates = [pending(service, name) for name in ("一", "二")]

    def approve(item):
        try:
            service.apply_review(item)
        except ValueError:
            return None
        return item.payload["meaning"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(filter(None, pool.map(approve, candidates)))
    assert winners == [service.cstore.list_culture("g")[0].meaning]


def test_atomic_failure(service, monkeypatch):
    review = pending(service, "候选")

    def fail(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(service.store, "set_review_status", fail)
    with pytest.raises(RuntimeError):
        service.apply_review(review)
    assert not service.cstore.list_culture("g")
    assert service.store.get_review(review.id).status == "pending"


@pytest.mark.parametrize("risk", [True, False])
def test_legacy_quarantine_reversible_and_private(service, risk):
    repo = service.cstore
    entry = repo.upsert_culture(CultureEntry("g", "词", "slang", "疑似污染", status="approved", risk=risk))
    legacy = service.store.enqueue_review(ReviewItem(
        umo="g", domain="chronicle", kind="chronicle_culture", target_id=str(entry.id),
        title="旧提案", payload=entry.to_dict(), before={"status": "pending"},
    ))
    assert not repo.list_culture("g")
    service.cstore = repo = ChronicleStore(service.store)
    assert repo.get_culture(entry.id) == replace(entry, status="hidden")
    assert service.store.get_review(legacy.id) == legacy
    with pytest.raises(ValueError, match="conflict"):
        service.apply_review(legacy)
    new = pending(service, "重审")
    repo.hide_target("g", "culture", str(entry.id))
    with pytest.raises(ValueError, match="hidden"):
        service.apply_review(new)
    repo.unhide_target("g", "culture", str(entry.id))
    assert not repo.list_culture("g", status="all")
    service.apply_review(new)
    assert ChronicleStore(service.store).list_culture("g")[0].meaning == "重审"
    assert service.store.get_review(legacy.id).status == "pending"
    service.rollback_review(new)
    service.reject_review(legacy)
    assert not repo.list_culture("g")
    assert repo.get_culture(entry.id).meaning == "疑似污染"


def test_hide_pending_does_not_promote(service):
    review = pending(service, "未审")
    repo = service.cstore
    for _ in range(2):
        repo.hide_target("g", "culture", review.target_id)
    with pytest.raises(ValueError):
        service.apply_review(review)
    repo.unhide_target("g", "culture", review.target_id)
    assert not repo.list_culture("g")
    service.apply_review(review)
    repo.hide_target("g", "culture", review.target_id)
    with pytest.raises(ValueError):
        service.rollback_review(review)
    assert not repo.list_culture("g", status="all")


def test_search_before_limit(service):
    repo = service.cstore
    commands = MemoryCommandSuite(service.store, repo, None, None, service, {})
    target = repo.upsert_culture(CultureEntry(
        "g", "冷门", "slang", "旧释义", aliases=["Straße%_"], status="approved", subjects=["u"],
    ))
    repo.hide_target("g", "member", "u")
    for n in range(65):
        repo.upsert_culture(CultureEntry("g", str(n), "slang", "填充", status="approved"))
    repo.upsert_culture(replace(target, umo="other"))
    for query in ("冷门", "旧释义", "STRASSE%_", "%_"):
        assert "冷门" in asyncio.run(commands.cmd_culture("g", query))
        items = asyncio.run(commands.tool_query_group_chronicle("g", query))["items"]
        assert items == [dict(target.to_dict(), subjects=[])]
    repo.hide_target("g", "culture", str(target.id))
    assert "未找到" in asyncio.run(commands.cmd_culture("g", "旧释义"))
    assert not asyncio.run(commands.tool_query_group_chronicle("g", "STRASSE"))["items"]
    assert not asyncio.run(commands.tool_query_group_chronicle("", "冷门"))["items"]


@pytest.mark.parametrize("extra", [
    {"aliases": "bad"}, {"subjects": 1}, {"origin": []}, {"timeline": 1},
    {"name": "x" * 81}, {"name": None}, {"evidence_ids": [True, float("inf"), 2**80]},
])
def test_invalid_proposals(service, extra):
    with pytest.raises(ValueError):
        submit(service, "内容", **extra)
    assert not service.cstore.list_culture(status="all")


def test_cross_group_and_wrong_target(service):
    with pytest.raises(ValueError):
        service.submit_culture("g", {"name": "词", "meaning": "内容", "evidence_ids": [1]},
                               [EvidenceTurn(umo="other", sender_id="u", text="词", id=1)])
    review = pending(service, "候选")
    with pytest.raises(ValueError):
        service.apply_review(replace(review, umo="other"))
    with pytest.raises(ValueError):
        service.apply_review(replace(review, target_id=str(2**70)))
    assert service.store.get_review(review.id).status == "pending"


def test_status_edits_do_not_bypass_reviews_or_unhide(service):
    repo = service.cstore
    review = pending(service, "需审核")
    with pytest.raises(ValueError):
        repo.update_culture(int(review.target_id), status="approved")
    repo.hide_target("g", "culture", review.target_id)
    with pytest.raises(ValueError):
        repo.set_culture_status(int(review.target_id), "approved")
    repo.unhide_target("g", "culture", review.target_id)
    repo.unhide_target("g", "culture", review.target_id)
    assert not repo.list_culture("g")
    service.apply_review(review)
    assert repo.list_culture("g")[0].meaning == "需审核"


def test_legacy_hidden_does_not_become_public(service):
    repo = service.cstore
    entry = repo.upsert_culture(CultureEntry("g", "词", "slang", "旧污染", status="hidden"))
    repo.hide_target("g", "culture", str(entry.id))
    legacy = service.store.enqueue_review(ReviewItem(
        umo="g", domain="chronicle", kind="chronicle_culture", target_id=str(entry.id),
        title="旧提案", payload=entry.to_dict(), before={"status": "pending"},
    ))
    repo.unhide_target("g", "culture", str(entry.id))
    service.reject_review(legacy)
    assert not repo.list_culture("g")
    service.apply_review(pending(service, "重审"))
    assert repo.list_culture("g")[0].meaning == "重审"


@pytest.mark.parametrize("change", ["deleted", "hidden", "edited", "member"])
@pytest.mark.parametrize("action", ["approve", "rollback", "unhide"])
def test_revalidate_each_public_source(service, change, action):
    store, repo = service.store, service.cstore
    if action == "approve":
        review = pending(service, "待审", ids=(1, 2), risk=True)
        target = review.target_id
    else:
        target = str(submit(service, "原义", (1, 2))["culture"]["id"])
        if action == "rollback":
            review = pending(service, "修订", ids=(3,))
            service.apply_review(review)
        else:
            repo.hide_target("g", "culture", target)
    if change == "deleted":
        assert store.delete_evidence(2)
    elif change == "hidden":
        store.update_evidence(2, hidden=True)
    elif change == "edited":
        store.update_evidence(2, text="无关内容")
    else:
        repo.hide_target("g", "member", "2")
        store.update_evidence(2, hidden=False)
    if action == "unhide":
        repo.unhide_target("g", "culture", target)
        assert not repo.is_hidden("g", "culture", target)
        assert ChronicleStore(store).get_culture(int(target)).status == "hidden"
        service.apply_review(pending(service, "新证据", ids=(3,)))
        assert repo.list_culture("g")[0].meaning == "新证据"
    else:
        original = store.get_review(review.id)
        current = repo.get_culture(int(target))
        with pytest.raises(ValueError, match="evidence"):
            (service.apply_review if action == "approve" else service.rollback_review)(review)
        assert store.get_review(review.id) == original
        assert repo.get_culture(int(target)) == current


@pytest.mark.parametrize("persona", ["", "p", "other"])
def test_legacy_review_without_digest(service, persona):
    turn = service.store.add_evidence(EvidenceTurn(umo="g", persona_id="p", sender_id="x", text="词"))
    entry = service.cstore.upsert_culture(CultureEntry("g", "词", "slang", "旧义", evidence_ids=[turn.id]))
    review = service.store.enqueue_review(ReviewItem(
        umo="g", domain="chronicle", kind="chronicle_culture", target_id=str(entry.id), persona_id=persona,
        title="旧提案", payload=entry.to_dict(), evidence_ids=[turn.id], before={"status": "pending"},
    ))
    if persona == "other":
        with pytest.raises(ValueError):
            service.apply_review(review)
        assert not service.cstore.list_culture("g")
    else:
        service.apply_review(review)
        assert service.cstore.list_culture("g")[0].meaning == "旧义"


def test_mixed_personas_and_stale_batch_block_direct_approval(service):
    turns = [service.store.add_evidence(EvidenceTurn(umo="g", persona_id=p, sender_id=p, text="词"))
             for p in ("p", "q")]
    raw = {"name": "词", "meaning": "新义", "evidence_ids": [t.id for t in turns]}
    with pytest.raises(ValueError):
        service.submit_culture("g", raw, turns)
    turns = service.store.get_evidence_by_ids("g", [1, 2])
    service.store.delete_evidence(1)
    with pytest.raises(ValueError):
        service.submit_culture("g", dict(raw, evidence_ids=[1, 2]), turns)
    assert not service.cstore.list_culture("g", status="all")


def test_saved_approved_status_survives_rejected_edit_and_unhide(service):
    repo = service.cstore
    entry = repo.upsert_culture(CultureEntry("g", "词", "slang", "手工录入", status="approved"))
    review = pending(service, "修订")
    repo.hide_target("g", "culture", review.target_id)
    service.reject_review(review)
    repo.unhide_target("g", "culture", review.target_id)
    assert repo.list_culture("g") == [entry]


@pytest.mark.parametrize("rejected", [True, False])
def test_preexisting_hidden_row_without_saved_status(service, rejected):
    repo = service.cstore
    entry = repo.upsert_culture(CultureEntry("g", "词", "slang", "旧义", status="hidden"))
    repo.hide_target("g", "culture", str(entry.id))
    if rejected:
        service.store.enqueue_review(ReviewItem(
            umo="g", domain="chronicle", kind="chronicle_culture", target_id=str(entry.id),
            title="历史驳回", payload=entry.to_dict(), status="rejected", before={"status": "pending"},
        ))
    service.store.execute("ALTER TABLE chronicle_culture_guard DROP COLUMN source_digest")
    migrated = ChronicleStore(service.store)
    migrated.unhide_target("g", "culture", str(entry.id))
    assert migrated.get_culture(entry.id).status == ("hidden" if rejected else "approved")


def test_isolated_legacy_review_can_be_reproposed_but_never_silently_published(tmp_path):
    from chat_dynamics.sdk import DynamicsHub
    from dynamics_memory.main import DynamicsMemoryPlugin

    hub = DynamicsHub()
    p = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    repo, db = p.chronicle_store, p.store
    room = "demo:GroupMessage:example"
    try:
        turn = db.add_evidence(EvidenceTurn(umo=room, sender_id="user", text="这两个字是活动代号。"))
        item = repo.upsert_culture(CultureEntry(room, "合成", "slang", "原义", status="approved", evidence_ids=[turn.id]))
        old = db.enqueue_review(ReviewItem(umo=room, domain="chronicle", kind="chronicle_culture",
            title="提案", target_id=str(item.id), payload=replace(item, meaning="新释义").to_dict(),
            before={"status": "pending"}, evidence_ids=[turn.id]))
        ChronicleStore(db)
        assert not repo.list_culture(room)
        def page():
            return asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/reviews",
                params={"umo": room, "quarantined": True}))
        def renew(scope):
            return asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/memory/reviews/action",
                body={"review_id": old.id, "action": "repropose", "umo": scope}))
        assert page()["items"][0]["review_state"] == "recheck"
        with pytest.raises(ValueError):
            renew("demo:GroupMessage:other")
        new = renew(room)
        assert new["review_id"] != old.id and db.get_review(old.id).status == "superseded"
        assert not repo.list_culture(room)
        assert page()["items"][0]["review_state"] == "current"
        with pytest.raises(ValueError):
            renew(room)
        p.extraction_service.approve_review(new["review_id"])
        assert repo.list_culture(room)[0].meaning == "新释义" and not page()["items"]
        p.extraction_service.rollback_review(new["review_id"])
        assert not repo.list_culture(room)
    finally:
        p.dispose()
