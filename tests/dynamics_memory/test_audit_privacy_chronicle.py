"""M03/M04: source revocation, cache invalidation and moderation survive privacy changes."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dynamics_memory.models import ChronicleEvent, CultureEntry, EvidenceTurn, MemoryRecord, ReviewItem
from dynamics_memory.services.chronicle import ChronicleService
from dynamics_memory.services.commands import MemoryCommandSuite
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore
from dynamics_memory.store.schema import apply_unified_schema

U = "qq:GroupMessage:42"
V = "qq:GroupMessage:43"


@pytest.fixture
def service():
    store = UnifiedMemoryStore(":memory:")
    try:
        yield ChronicleService(store, ChronicleStore(store), None)
    finally:
        store.close()


def seed(service, umo=U):
    turns = [service.store.add_evidence(EvidenceTurn(umo, uid, "参加萤火节", persona_id="p")) for uid in ("a", "b")]
    ids = [t.id for t in turns]
    event = service.submit_event(umo, dict(
        kind="activity", title="萤火节", detail="筹办萤火节", evidence_ids=ids, corroborated=True,
        importance=3, participants=[{"uid": "a", "role": 3}],
    ), turns)
    culture = service.submit_culture(umo, dict(
        name="萤火节", meaning="夏日聚会", evidence_ids=ids, aliases=["夏夜庆典"]
    ), turns)
    assert event["status"] == "admitted" and culture["status"] == "approved"
    return turns


@pytest.mark.parametrize("first", ["hide", "delete"])
def test_revocation_removes_chronicle_search_tier_derived_text_and_caches(service, first):
    db, repo = service.store, service.cstore
    commands = MemoryCommandSuite(db, repo, None, None, service, {})
    a, b = seed(service)
    seed(service, V)
    db.add_memory(MemoryRecord(U, "firefly", evidence_ids=[a.id, b.id]), embedding=[0.5])
    assert db.search_memories_fts(U, "firefly")
    assert service.evaluate_member_tier(U, "a")["points"] == 18
    assert "萤火节" in asyncio.run(commands.cmd_culture(U, "夏夜"))
    bio = asyncio.run(service.compile_biography(U, "a"))
    volume = asyncio.run(service.compile_volume(U))
    assert "萤火节" in bio.content and "萤火节" in volume.content
    other = asyncio.run(service.compile_volume(V))
    if first == "hide":
        db.update_evidence(a.id, hidden=True)
    else:
        db.delete_evidence(a.id)
    assert repo.privacy_revision(U) > volume.privacy_revision
    assert not repo.list_events(U) and not repo.list_culture(U)
    assert not repo.get_volume(volume.id) and not repo.list_volumes(U)
    assert not repo.list_biographies(U) and not repo.get_cached_biography(U, "a", "official", bio.privacy_revision)
    assert not db.search_memories_fts(U, "firefly") and not db.fetch_memory_vector_rows(U)
    assert not db.list_memories(U, query="firefly")["items"]
    if first == "hide":
        db.delete_evidence(b.id)
    else:
        db.update_evidence(b.id, hidden=True)
    assert not db.list_evidence(U)["items"]
    assert [e.umo for e in repo.list_events()] == [V]
    assert [c.umo for c in repo.list_culture()] == [V]
    assert repo.list_volumes() == [other]
    for kind in ("events", "culture"):
        assert not asyncio.run(commands.tool_query_group_chronicle(U, "萤火", kind=kind))["items"]
    assert "未找到" in asyncio.run(commands.cmd_culture(U, "夏夜"))
    assert "萤火节" not in asyncio.run(commands.cmd_chronicle(U, style="重编"))
    assert "萤火节" not in asyncio.run(commands.cmd_chronicle(U))
    for force in (True, False):
        result = asyncio.run(service.compile_biography(U, "a", force=force))
        assert "萤火节" not in result.content and result.points == result.event_count == 0
    assert not asyncio.run(service.compile_volume(U)).event_ids


def test_manual_records_survive_and_invalid_citations_do_not_become_manual(service):
    repo = service.cstore
    manual_event = repo.add_event(ChronicleEvent(U, "activity", "人工登记", "详情"))
    manual_culture = repo.upsert_culture(CultureEntry(U, "人工登记", "slang", "释义", status="approved"))
    other = service.store.add_evidence(EvidenceTurn(V, "a", "outside"))
    seed(service)
    for raw in ("not json", "{}", "null", "[true]", "[0]", f"[{other.id}]", "[99999]"):
        for table in ("chronicle_events", "chronicle_culture"):
            service.store.execute(f"UPDATE {table} SET evidence_ids_json=? WHERE id>1", (raw,))
        assert repo.list_events(U, limit=1) == [manual_event]
        assert repo.list_culture(U, limit=1) == [manual_culture]


def test_references_and_quoted_contributors_are_checked_even_without_participants(service):
    db, repo = service.store, service.cstore
    a, _ = seed(service)
    db.execute('''UPDATE evidence SET metadata_json='{"quoted_author_id":"x"}' WHERE id=?''', (a.id,))
    repo.hide_target(U, "member", "x")
    assert not repo.list_events(U) and not repo.list_culture(U)
    assert "萤火节" not in asyncio.run(service.compile_biography(U, "a", force=True)).content
    repo.unhide_target(U, "member", "x")
    assert repo.list_events(U) and repo.list_culture(U)
    db.execute('''UPDATE evidence SET metadata_json='{"recalled":true}' WHERE id=?''', (a.id,))
    assert not repo.list_events(U) and not repo.list_culture(U)
    assert "萤火节" not in asyncio.run(service.compile_biography(U, "a", force=True)).content


def test_edited_source_invalidates_signed_content_and_scope_only_once(service):
    a, _ = seed(service)
    repo = service.cstore
    before = repo.privacy_revision(U)
    service.store.update_evidence(a.id, text=a.text, hidden=False)
    assert repo.privacy_revision(U) == before
    service.store.update_evidence(a.id, text="无关消息")
    assert not repo.list_events(U) and not repo.list_culture(U)
    assert repo.privacy_revision(U) == before + 1 and repo.privacy_revision(V) == 0


@pytest.mark.parametrize("artifact", ["bio", "volume"])
def test_inflight_generation_cannot_republish_revoked_material(service, artifact):
    a, _ = seed(service)

    async def compose(*args, **kwargs):
        service.store.delete_evidence(a.id)
        return "已撤销的萤火节"

    service.handle = SimpleNamespace(llm=SimpleNamespace(chat=compose))
    with pytest.raises(ValueError, match="可见性"):
        asyncio.run(service.compile_biography(U, "a") if artifact == "bio" else service.compile_volume(U))
    assert not service.cstore.list_biographies() and not service.cstore.list_volumes()


def dispute(service):
    turn = service.store.add_evidence(EvidenceTurn(U, "a", "单方陈述"))
    result = service.submit_event(U, dict(
        kind="dispute", title="争议事件", detail="单方陈述", evidence_ids=[turn.id],
    ), [turn])
    return service.store.get_review(result["review"]["id"]), turn


@pytest.mark.parametrize("state", ["pending", "rejected", "admitted", "archived"])
def test_event_restores_exact_status_after_repeated_hide_and_reopen(tmp_path, state):
    db = UnifiedMemoryStore(tmp_path / "event.sqlite")
    try:
        svc = ChronicleService(db, ChronicleStore(db), None)
        review, _ = dispute(svc)
        if state == "rejected":
            svc.reject_review(review)
        elif state == "admitted":
            svc.apply_review(review)
        elif state == "archived":
            svc.cstore.update_event(int(review.target_id), status=state)
        original_review = db.get_review(review.id)
        for _ in range(2):
            svc.cstore.hide_target(U, "event", review.target_id)
        assert not svc.cstore.list_events(U, status="all")
        db.close()
        repo = ChronicleStore(db)
        rev = repo.unhide_target(U, "event", review.target_id)
        assert repo.get_event(int(review.target_id)).status == state
        assert bool(repo.list_events(U)) is (state == "admitted")
        assert db.get_review(review.id) == original_review
        assert repo.unhide_target(U, "event", review.target_id) == rev
    finally:
        db.close()


def test_unknown_prior_status_and_missing_hide_cannot_admit_an_event(service):
    repo = service.cstore
    event = repo.add_event(ChronicleEvent(U, "dispute", "旧争议", "详情", status="hidden"))
    repo.unhide_target(U, "event", str(event.id))
    repo.hide_target(U, "event", str(event.id))
    repo.unhide_target(U, "event", str(event.id))
    assert repo.get_event(event.id).status != "admitted" and not repo.list_events(U)
    assert not repo.list_events(U, status="all")


@pytest.mark.parametrize("change", ["pending", "rejected", "rolled_back", "missing", "hidden", "edited", "excluded"])
def test_restore_admitted_event_rechecks_current_review_and_sources(service, change):
    db, repo = service.store, service.cstore
    a, _ = seed(service)
    event = repo.list_events(U)[0]
    repo.hide_target(U, "event", str(event.id))
    if change == "missing":
        db.delete_evidence(a.id)
    elif change == "hidden":
        db.update_evidence(a.id, hidden=True)
    elif change == "edited":
        db.update_evidence(a.id, text="无关")
    elif change == "excluded":
        db.execute("INSERT INTO chronicle_exclusions VALUES(?,?)", (U, "a"))
    else:
        db.enqueue_review(ReviewItem(
            U, "chronicle", "chronicle_event", "新审核", {}, target_id=str(event.id), status=change,
        ))
    repo.unhide_target(U, "event", str(event.id))
    assert not repo.list_events(U)
    assert repo.get_event(event.id).status != "admitted"


def test_rejection_while_hidden_survives_restore_and_approval_cannot_bypass_hide(service):
    repo = service.cstore
    review, _ = dispute(service)
    repo.hide_target(U, "event", review.target_id)
    with pytest.raises(ValueError):
        service.apply_review(review)
    with pytest.raises(ValueError):
        repo.update_event(int(review.target_id), status="admitted")
    service.reject_review(review)
    assert repo.get_event(int(review.target_id)).status == "hidden"
    repo.unhide_target(U, "event", review.target_id)
    assert repo.get_event(int(review.target_id)).status == "rejected" and not repo.list_events(U)


def test_valid_manual_and_direct_admissions_remain_public_after_restore(service):
    repo = service.cstore
    seed(service)
    repo.add_event(ChronicleEvent(U, "project", "人工", "独立登记"))
    before = repo.list_events(U)
    for item in before:
        repo.hide_target(U, "event", str(item.id))
        repo.unhide_target(U, "event", str(item.id))
    assert repo.list_events(U) == before


@pytest.mark.parametrize("missing", [True, False])
def test_upgrade_invalidates_only_affected_legacy_caches_once(tmp_path, missing):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    try:
        apply_unified_schema(conn)
        conn.execute("CREATE TABLE _sdk_schema_meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version','8')")
        for room in (U, V):
            ids = "[1]" if room == U else "[]"
            conn.execute("""INSERT INTO chronicle_events(umo,kind,title,detail,evidence_ids_json,event_at,created_at)
                            VALUES(?,'activity','旧活动','详情',?,1,1)""", (room, ids))
            conn.execute("""INSERT INTO chronicle_volumes(umo,volume_no,title,period_start,period_end,content,created_at)
                            VALUES(?,1,'卷一',1,2,'旧活动',2)""", (room,))
            conn.execute("""INSERT INTO chronicle_biographies(umo,member_id,content,updated_at)
                            VALUES(?,'a','旧活动',2)""", (room,))
        if not missing:
            conn.execute("INSERT INTO evidence(umo,sender_id,text,timestamp,hidden) VALUES(?,'a','旧活动',1,1)", (U,))
        conn.commit()
    finally:
        conn.close()
    db = UnifiedMemoryStore(path)
    try:
        for _ in range(2):
            repo = ChronicleStore(db)
            assert [v.umo for v in repo.list_volumes()] == [V]
            assert [b["umo"] for b in repo.list_biographies()] == [V]
            assert [e.umo for e in repo.list_events()] == [V]
            assert repo.privacy_revision(U) == 1 and repo.privacy_revision(V) == 0
            assert db.fetchone("SELECT count(*) AS n FROM chronicle_biographies")["n"] == 2
            db.close()
    finally:
        db.close()


def test_event_review_is_scoped_atomic_and_cannot_reapprove_changed_sources(service, monkeypatch):
    db, repo = service.store, service.cstore
    review, source = dispute(service)
    with pytest.raises(ValueError):
        service.apply_review(replace(review, umo=V))

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("audit failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(db, "set_review_status", fail)
        with pytest.raises(sqlite3.OperationalError):
            service.apply_review(review)
    assert repo.get_event(int(review.target_id)).status == "pending"
    assert db.get_review(review.id).status == "pending"
    db.update_evidence(source.id, text="无关证据")
    with pytest.raises(ValueError):
        service.apply_review(review)
    assert not repo.list_events(U)


def test_rollback_while_hidden_restores_pending_and_never_repairs_it_to_admitted(service):
    repo = service.cstore
    review, _ = dispute(service)
    service.apply_review(review)
    repo.hide_target(U, "event", review.target_id)
    service.rollback_review(review)
    repo.unhide_target(U, "event", review.target_id)
    assert repo.get_event(int(review.target_id)).status == "pending"
    assert not repo.list_events(U)


def test_late_source_change_blocks_publication_from_a_stale_batch(service):
    first, second = seed(service)
    service.store.update_evidence(first.id, text="已更正")
    with pytest.raises(ValueError):
        service.submit_event(U, dict(title="重用过期证据", detail="活动", corroborated=True,
                                     evidence_ids=[first.id, second.id]), [first, second])
    assert not service.cstore.list_events(U)


@pytest.mark.parametrize("kind", ["volume", "biography"])
def test_cache_read_checks_the_revision_in_the_same_query(service, monkeypatch, kind):
    first, _ = seed(service)
    repo = service.cstore
    asyncio.run(service.compile_biography(U, "a"))
    asyncio.run(service.compile_volume(U))
    rev = repo.privacy_revision(U)
    method = "fetchall" if kind == "volume" else "fetchone"
    original = getattr(service.store, method)
    changed = False

    def read(sql, params=()):
        nonlocal changed
        if "chronicle_volumes" in sql or "chronicle_biographies" in sql:
            changed = True
            service.store.update_evidence(first.id, hidden=True)
        return original(sql, params)

    monkeypatch.setattr(service.store, method, read)
    if kind == "volume":
        assert not repo.list_volumes(U)
    else:
        assert repo.get_cached_biography(U, "a", "official", rev) is None
    assert changed
