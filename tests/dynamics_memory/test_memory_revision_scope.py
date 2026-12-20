"""Regression tests for memory review, persona scope, follow-up windows and recall cost."""

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import TurnEvent
from dynamics_memory.api_autonomy import register_autonomy_candidates_api
from dynamics_memory.models import EvidenceTurn, MemoryRecord, RecallHit, ReviewItem
from dynamics_memory.services.extraction import UnifiedExtractionService
from dynamics_memory.services.followup_queue import FollowupQueueService, _build_cue_key
from dynamics_memory.services.memory_correction import MemoryCorrectionService
from dynamics_memory.services.recall import HybridRecallService
from dynamics_memory.store import UnifiedMemoryStore
from dynamics_memory.store.schema import apply_unified_schema

U = "test:GroupMessage:one"


@pytest.fixture
def db():
    store = UnifiedMemoryStore(":memory:")
    store.init()
    try:
        yield store
    finally:
        store.close()


def service(store, chat=None, provider="remote"):
    handle = SimpleNamespace(llm=SimpleNamespace(chat=chat))
    return UnifiedExtractionService(store, None, None, handle, {
        "enable_vectors": False, "provider_settings_background_llm_provider_id": provider,
    })


def conflict(db, old, new):
    return db.enqueue_review(ReviewItem(
        U, "memory", "memory_conflict", "test", {"old_memory_id": old.id, "new_memory_id": new.id},
        target_id=str(old.id), before={"status": "active", "superseded_by": None},
    )).id


def test_competing_approvals_across_connections_and_stale_after_rollback(tmp_path):
    stores = [UnifiedMemoryStore(tmp_path / "shared.db") for _ in range(2)]
    try:
        a, b = stores
        a.init()
        b.init()
        old, one, two = [a.add_memory(MemoryRecord(U, x)) for x in "ABC"]
        ids = [conflict(a, old, x) for x in (one, two)]
        barrier = Barrier(2)

        def approve(i):
            barrier.wait(timeout=5)
            try:
                service(stores[i]).approve_review(ids[i])
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve, range(2)))
        assert sum(results) == 1
        winner = results.index(True)
        assert a.get_memory(old.id).superseded_by == [one, two][winner].id
        service(b).rollback_review(ids[winner])
        with pytest.raises(ValueError):
            service(a).approve_review(ids[1-winner])
        assert a.get_memory(old.id).superseded_by is None
    finally:
        for store in stores:
            store.close()


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("change", ["delete", "edit", "hidden", "lost", "evidence_edit", "replaced", "scope"])
def test_stale_transition_preserves_current_state(db, rollback, change):
    ev = db.add_evidence(EvidenceTurn(U, "u", "source"))
    old = db.add_memory(MemoryRecord(U, "old"))
    new = db.add_memory(MemoryRecord(U, "new", evidence_ids=[ev.id]))
    rid = conflict(db, old, new)
    svc = service(db)
    if rollback:
        svc.approve_review(rid)
    if change == "delete":
        db.delete_memory(new.id)
    elif change == "edit":
        db.update_memory(new.id, content="edited")
    elif change == "hidden":
        db.execute("UPDATE evidence SET hidden=1")
    elif change == "lost":
        db.delete_evidence(ev.id)
    elif change == "evidence_edit":
        db.execute("UPDATE evidence SET text='edited'")
    elif change == "scope":
        db.execute("UPDATE memories SET persona_id='p2' WHERE id=?", (old.id,))
    else:
        db.update_memory_status(old.id, "superseded", superseded_by=999)
    current = db.get_memory(old.id)
    with pytest.raises(ValueError):
        (svc.rollback_review if rollback else svc.approve_review)(rid)
    assert db.get_memory(old.id) == current
    assert db.get_review(rid).status == ("approved" if rollback else "pending")


@pytest.mark.parametrize("rollback", [False, True])
def test_failed_audit_reverts_all_writes(db, monkeypatch, rollback):
    old, new = [db.add_memory(MemoryRecord(U, x)) for x in "AB"]
    rid = conflict(db, old, new)
    svc = service(db)
    db.touch_memories([old.id, new.id])
    if rollback:
        svc.approve_review(rid)
    prior = db.get_memory(old.id), db.get_review(rid)
    original = db.set_review_status

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(db, "set_review_status", fail)
    with pytest.raises(sqlite3.OperationalError):
        (svc.rollback_review if rollback else svc.approve_review)(rid)
    assert (db.get_memory(old.id), db.get_review(rid)) == prior


def test_legacy_v8_rollback_and_pending_cue_survive_reopen(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    apply_unified_schema(conn)
    conn.execute("CREATE TABLE _sdk_schema_meta(key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version','8')")
    conn.execute("""INSERT INTO memories(umo,content,created_at,last_accessed_at,status,superseded_by)
                    VALUES (?,'old',1,1,'superseded',2),(?,'new',1,1,'active',NULL)""", (U, U))
    conn.execute("""INSERT INTO review_queue(umo,domain,kind,target_id,title,payload_json,before_json,status,created_at,updated_at)
                    VALUES (?,'memory','memory_conflict','1','legacy',?,?,'approved',1,2)""",
                 (U, json.dumps({"old_memory_id": 1, "new_memory_id": 2}), '{"status":"active"}'))
    key = _build_cue_key("event", "明天考试")
    conn.execute("""INSERT INTO followup_cues(umo,member_id,cue_key,summary,due_at,expires_at,created_at,updated_at)
                    VALUES (?,'u',?,'明天考试',20,40,1,1)""", (U, key))
    conn.commit()
    conn.close()
    store = UnifiedMemoryStore(path)
    try:
        store.init()
        service(store).rollback_review(1)
        assert store.get_memory(1).status == "active" and store.get_memory(1).superseded_by is None
        store.close()
        store.init()
        cue = FollowupQueueService(store)
        kw = dict(umo=U, member_id="u", summary="明天考试")
        assert cue.enqueue_cue(**kw, now=30) == 1
        assert cue.enqueue_cue(**kw, now=40) > 1
        assert store.fetchone("SELECT status,cue_key FROM followup_cues WHERE id=1") == {"status": "expired", "cue_key": key}
        assert store.fetchone("SELECT value FROM _sdk_schema_meta WHERE key='schema_version'")["value"] == "8"
    finally:
        store.close()


@pytest.mark.parametrize("provider", ["remote", "localhost/gemma-4-12b-it-qat"])
def test_all_providers_keep_evidence_personas_separate(db, provider):
    turns = [db.add_evidence(EvidenceTurn(U, "u", "我明天上午要去参加考试。", persona_id=p)) for p in ("a", "b", "")]
    for t in turns:
        db.add_memory(MemoryRecord(U, "已有" + t.persona_id, persona_id=t.persona_id))
    calls = []

    async def chat(prompt, **kwargs):
        data = json.loads(prompt)
        ids = [e["id"] for e in data["evidence"]]
        calls.append((ids, [m["content"] for m in data["existing_memories"]]))
        return json.dumps({"memories": [{"content": "明天考试", "evidence_ids": ids}]})

    svc = service(db, chat, provider)
    for _ in turns:
        assert asyncio.run(svc.extract_pending_turns(U, persona_id="wrong", min_turns=1))["processed_turns"] == 1
    assert calls == [([t.id], ["已有" + t.persona_id]) for t in turns]
    with pytest.raises(ValueError):
        asyncio.run(svc.apply_extraction_payload(U, "a", turns, {}))
    assert [m["persona_id"] for m in db.fetchall("SELECT persona_id FROM memories WHERE content='明天考试' ORDER BY id")] == ["a", "b", ""]


def test_dedup_requires_same_persona_and_evidence(db):
    for i in range(3):
        db.add_evidence(EvidenceTurn(U, "user", f"source{i}"))
    for p, ids in [("a", [1, 2]), ("b", [1, 2]), ("a", [3]), ("a", [2, 1])]:
        db.add_memory(MemoryRecord(U, "同名同事", persona_id=p, evidence_ids=ids))
    assert service(db).run_maintenance(U)["deduped"] == 1
    assert db.get_memory(1).superseded_by == 4
    assert db.get_memory(2).status == db.get_memory(3).status == "active"


def test_cue_lifecycle_persona_limits_and_api_visibility(db):
    q = FollowupQueueService(db)
    now = time.time()
    start = now - 13 * 3600
    args = dict(umo=U, member_id="u", summary="明天考试")
    first = q.enqueue_cue(**args, persona_id="a", now=start)
    assert first == q.enqueue_cue(**args, persona_id="a", now=start + 2)
    assert first != q.enqueue_cue(**args, persona_id="b", now=start)
    for i in range(2):
        q.enqueue_cue(umo=U, member_id="u", summary=f"其他{i}", persona_id="b", now=start)
    assert q.build_reactive_followup_block(U, "u", persona_id="a", now=now)[1] == first
    assert q.build_reactive_followup_block(U, "u", now=now)[1] == 0
    assert q.mark_consumed(first, now=now)
    second = q.enqueue_cue(**args, persona_id="a", now=now, delay_hours=48, ttl_hours=12)
    row = db.fetchone("SELECT * FROM followup_cues WHERE id=?", (second,))
    assert second != first and row["due_at"] < row["expires_at"] <= now + 72 * 3600
    assert q.build_reactive_followup_block(U, "u", persona_id="a", now=row["expires_at"])[1] == 0
    assert q.enqueue_cue(**args, persona_id="a", now=row["expires_at"]) > second


def test_cue_source_age_replay_and_visibility(db):
    now = time.time()
    q = FollowupQueueService(db)
    routes = {}
    handle = SimpleNamespace(register_api=lambda method, path, fn, **kw: routes.update({path: fn}))
    register_autonomy_candidates_api(handle, db, args=lambda p, b: p, as_int=lambda v, d: int(v or d))

    def feed(persona):
        return asyncio.run(next(iter(routes.values()))({"umo": U, "persona_id": persona}))["items"]

    def event(hours):
        return db.add_evidence(EvidenceTurn(U, "u", "明天考试", persona_id="a", timestamp=now-hours*3600))

    def enqueue(ev):
        return q.enqueue_cue(umo=U, member_id="u", summary=ev.text, persona_id="a", source_evidence_ids=[ev.id], now=now)

    assert not enqueue(event(80))
    ev = event(18)
    cid = enqueue(ev)
    assert cid and not feed("b") and not feed("") and feed("a")[0]["cue_id"] == cid
    assert q.mark_consumed(cid, now=now)
    assert not enqueue(ev)
    newer = event(14)
    assert enqueue(newer) > cid
    db.delete_evidence(newer.id)
    assert not feed("a") and not q.build_reactive_followup_block(U, "u", persona_id="a")[1]


def test_candidate_lookup_cost_is_independent_of_unrelated_queue(db, monkeypatch):
    old, new = [db.add_memory(MemoryRecord(U, x)) for x in "AB"]
    rid = conflict(db, old, new)
    recall = HybridRecallService(db, None)
    monkeypatch.setattr(db, "list_reviews", lambda *a, **kw: pytest.fail("full queue pagination"))
    plans = []
    fetch = db.fetchall

    def trace(sql, params=()):
        if "review_queue" in sql:
            plans.extend(r["detail"] for r in fetch("EXPLAIN QUERY PLAN " + sql, params))
        return fetch(sql, params)

    monkeypatch.setattr(db, "fetchall", trace)

    def measure():
        steps = []
        hits = [RecallHit(m.id, m.content, 1.0) for m in (old, new)]
        with db.transaction() as conn:
            conn.set_progress_handler(lambda: steps.append(1), 10)
        try:
            asyncio.run(recall._attach_evidence_and_conflicts(U, hits, records={m.id: m for m in (old, new)}))
        finally:
            conn.set_progress_handler(None, 0)
        assert [[c["review_id"] for c in h.conflicts] for h in hits] == [[rid], [rid]]
        return len(steps)

    small = measure()
    db.executemany("""INSERT INTO review_queue(umo,domain,kind,target_id,title,payload_json,created_at,updated_at)
                      VALUES (?,'memory','memory_conflict',?,'other',?,1,1)""",
                   [(U, str(i), json.dumps({"new_memory_id": i+1})) for i in range(100, 10100)])
    large = measure()
    assert large <= small + 20
    assert all("SEARCH" in plan for plan in plans)
    assert all(any(index in plan for plan in plans) for index in ("idx_conflict_old", "idx_conflict_new"))
    print("SQLite progress callbacks per 10 instructions:", small, large)


@pytest.mark.parametrize("change", ["edit", "audit_failure"])
def test_correction_validates_original_snapshot_and_commits_atomically(db, change, monkeypatch):
    old = db.add_memory(MemoryRecord(U, "阿青住在上海"))
    event = TurnEvent(umo=U, group_id="one", sender_id="u", sender_name="阿青", text="记错了，我现在住杭州")
    ev = db.add_evidence(EvidenceTurn(U, "u", event.text))

    async def chat(prompt, **kw):
        if change == "edit":
            db.update_memory(old.id, content="已更改")
        return json.dumps({"self_corrections": [{"old_memory_id": old.id, "corrected_content": "阿青住在杭州"}]})

    def fail(item):
        raise sqlite3.OperationalError("audit failure")

    correction = MemoryCorrectionService(db, SimpleNamespace(llm=SimpleNamespace(chat=chat)), {"enable_vectors": False})
    call = correction.process_quoted_correction(event, evidence_id=ev.id,
                                               detection={"quoted_text": old.content, "linked_memory_ids": [old.id]})
    if change == "edit":
        assert asyncio.run(call)["self_corrected"] == 0
    else:
        monkeypatch.setattr(db, "enqueue_review", fail)
        with pytest.raises(sqlite3.OperationalError):
            asyncio.run(call)
    assert db.get_memory(old.id).status == "active"
    assert db.list_memories(U, status="all")["total"] == 1


def test_expired_plan_is_not_a_live_replacement(db):
    old = db.add_memory(MemoryRecord(U, "old"))
    new = db.add_memory(MemoryRecord(U, "tomorrow", atom_type="planned", ttl_days=1, created_at=time.time()-90000))
    rid = conflict(db, old, new)
    with pytest.raises(ValueError, match="Expired"):
        service(db).approve_review(rid)
    assert db.get_memory(old.id).status == "active"


def test_expired_quote_id_does_not_fall_back_to_duplicate_text(db):
    from chat_dynamics.sdk import ReplySentEvent

    correction = MemoryCorrectionService(db, None)
    for mid, ts in (("old", 1), ("recent", 40 * 86400)):
        correction.record_reply_memory_link(
            ReplySentEvent(umo=U, group_id="one", reply_text="相同的回复内容", segments=["相同的回复内容"],
                           metadata={"bot_msg_id": mid, "injected_memory_ids": [10]}), now=ts)
    event = TurnEvent(umo=U, group_id="one", sender_id="u", sender_name="阿青", text="记错了，我现在住杭州",
                      metadata={"reply_to_id": "old", "reply_to_bot": True, "reply_to_text": "相同的回复内容"})
    assert correction.find_reply_link(U, reply_to_id="recent", now=40*86400+1)
    assert correction.detect_quoted_correction(event, now=40*86400+1) is None
