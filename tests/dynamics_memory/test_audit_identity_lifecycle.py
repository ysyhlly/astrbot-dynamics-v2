"""Source-scoped follow-ups, event time, and bounded maintenance regression cases."""
import asyncio
import time
from datetime import datetime, timedelta

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord, RecallHit
from dynamics_memory.store.memory_conflicts import expired_plan

ROOM = "qq:GroupMessage:42"
FEED = "/api/dynamics/memory/autonomy/candidates"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=True)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def extract(rt, *, text="我明天考试", hours=13, extra=False, importance=0.5):
    ts = time.time() - hours * 3600
    t = rt.store.add_evidence(EvidenceTurn(ROOM, "101", text, sender_name="甲同学", group_id="42",
                                          persona_id="p", timestamp=ts))
    turns = [t]
    if extra:
        turns.append(rt.store.add_evidence(EvidenceTurn(ROOM, "101", "今天来聊点别的", group_id="42",
                                                       persona_id="p", timestamp=time.time() - 100)))
    payload = {"memories": [{"atom_type": "planned", "content": text, "evidence_ids": [e.id for e in turns],
                             "importance": importance}]}
    stats = asyncio.run(rt.extraction_service.apply_extraction_payload(ROOM, "p", turns, payload, acknowledge=True))
    assert stats["memories_added"] == 1
    return t, rt.store.get_memory(1)


def candidates(rt):
    return asyncio.run(rt.handle.panel.dispatch("GET", FEED, params={"umo": ROOM, "persona_id": "p"}))["items"]


def block(rt):
    ctx = ReplyContext(ROOM, "42", "p", "考试怎么样", "101", "甲同学",
                       extra={"context_tier": "full", "speculative_prefetch": True})
    asyncio.run(rt._before_reply_context(ctx))
    return [b for b in ctx.system_blocks if b.startswith("[followup_cue]")]


@pytest.mark.parametrize("action", ["forget", "replace", "revise", "restore", "remove", "edit_evidence", "move"])
def test_m08_revoke_derived_cue_in_all_readers(rt, action):
    ev, mem = extract(rt)
    cid = candidates(rt)[0]["cue_id"]
    assert "考试" in block(rt)[0]
    rt.store.touch_memories([mem.id])
    assert candidates(rt)[0]["cue_id"] == cid
    if action == "forget":
        assert "已遗忘" in asyncio.run(rt.commands.cmd_forget_memory(ROOM, str(mem.id)))
        assert rt.store.get_memory(mem.id).status == "forgotten"
    elif action == "replace":
        replacement = rt.store.add_memory(MemoryRecord(ROOM, "考试取消", persona_id="p"))
        rt.store.update_memory_status(mem.id, "superseded", superseded_by=replacement.id)
    elif action in ("revise", "restore"):
        rt.store.update_memory(mem.id, content="我明天上班")
        if action == "restore":
            rt.store.update_memory(mem.id, content=mem.content)
    elif action == "remove":
        rt.store.delete_memory(mem.id)
    elif action == "edit_evidence":
        rt.store.update_evidence(ev.id, text="我明天上班")
        rt.store.update_evidence(ev.id, text=ev.text)
    else:
        rt.store.execute("UPDATE memories SET persona_id='other' WHERE id=?", (mem.id,))
    rt.store.close()
    rt.store.init()
    assert not candidates(rt)
    assert not block(rt)
    assert not rt.followup_queue.mark_consumed(cid, umo=ROOM, member_id="101", persona_id="p")
    assert rt.followup_queue.enqueue_cue(umo=ROOM, persona_id="p", member_id="101", summary="周末再开黑",
                                         now=time.time() - 13 * 3600)
    assert [c["summary"] for c in candidates(rt)] == ["周末再开黑"]


@pytest.mark.parametrize("extra", [False, True])
def test_m09_backlog_anchors_plan_to_original_event_not_extraction(rt, extra):
    before = time.time()
    ev, mem = extract(rt, text="我明天上午九点去西湖骑行", hours=240, extra=extra)
    assert mem.created_at == ev.timestamp and mem.last_accessed_at >= before
    assert before <= mem.stored_at <= time.time()
    rt.store.touch_memories([mem.id], now=before + 200)
    assert rt.store.get_memory(mem.id).stored_at == mem.stored_at
    assert expired_plan(mem) and mem.temporal_score() <= 0.1
    assert mem.metadata["event_day"] == (datetime.fromtimestamp(ev.timestamp) + timedelta(days=1)).date().isoformat()
    hit = RecallHit(mem.id, mem.content, 0.8, created_at=mem.created_at, atom_type=mem.atom_type)
    rendered = rt.recall_service.format_context_block([hit])
    assert "10天前" in rendered and "今天" not in rendered
    assert not rt.store.fetchall("SELECT * FROM followup_cues WHERE status='pending'")


def test_m09_plan_ttl_can_be_shorter_than_queue_ttl(rt):
    _, mem = extract(rt, hours=45, importance=0)
    assert expired_plan(mem)
    assert not rt.store.fetchall("SELECT * FROM followup_cues WHERE status='pending'")


def test_m22_eventually_dedup_low_priority_rows_across_restarts(rt):
    db = rt.store
    with db.transaction():
        early = db.add_memory(MemoryRecord(ROOM, "Alpha   很 棒", importance=0.1))
        for i in range(405):
            db.add_memory(MemoryRecord(ROOM, f"不同的内容{i}", importance=0.8))
        winner = db.add_memory(MemoryRecord(ROOM, "alpha 很 棒", importance=0.2))
        low = db.add_memory(MemoryRecord(ROOM, "完全相同", importance=0.1))
        last = db.add_memory(MemoryRecord(ROOM, "完全相同", importance=0.1))
        separate = db.add_memory(MemoryRecord(ROOM, "完全相同", persona_id="p2", importance=0.1))
    count = 0
    for _ in range(3):
        count += rt.extraction_service.run_maintenance(ROOM)["deduped"]
        db.close()
        db.init()
    assert count == 2
    assert db.get_memory(early.id).superseded_by == winner.id
    assert db.get_memory(low.id).superseded_by == last.id
    assert db.get_memory(separate.id).status == "active"


@pytest.mark.parametrize("archive", [False, True])
def test_m23_cleanup_separates_delete_archive_and_manual_forget(rt, archive):
    rt.config.update(forgetting_agent_auto_archived_enabled=archive, forgetting_agent_auto_cleanup_enabled=True,
                     forgetting_agent_cleanup_days_threshold=120, forgetting_agent_cleanup_importance_threshold=0.25)
    db = rt.store
    old = time.time() - 150 * 86400

    def add(text, **kw):
        attrs = {"umo": ROOM, "importance": 0.2, "created_at": old, "last_accessed_at": old, **kw}
        return db.add_memory(MemoryRecord(content=text, **attrs), embedding=[1.0, 2.0])

    target = add("特定归档内容")
    touched = add("访问过的旧内容", last_accessed_at=time.time())
    keep = [add("其他群", umo="qq:GroupMessage:43"), add("重要", importance=0.25),
            add("刚创建", created_at=time.time()), add("手工遗忘", status="forgotten")]
    version = db.vector_version
    stats = rt.extraction_service.run_maintenance(ROOM)
    assert stats["deleted"] == (0 if archive else 2) and stats["archived"] == (2 if archive else 0)
    assert db.vector_version > version
    db.close()
    db.init()
    for mem in keep:
        assert db.get_memory(mem.id) == mem
        assert db.fetchone("SELECT 1 FROM memories_fts WHERE memory_id=?", (mem.id,))
    assert not db.fetchone("SELECT 1 FROM memories_fts WHERE memory_id=?", (target.id,))
    assert not db.fetchone("SELECT 1 FROM memories_fts WHERE memory_id=?", (touched.id,))
    if archive:
        saved = db.get_memory(target.id)
        assert saved.status == "dormant" and saved.content == target.content
        assert db.get_memory(touched.id).status == "dormant"
        db.update_memory_status(touched.id, "active")
        assert db.search_memories_fts(ROOM, "内容")[0][0].id == touched.id
        db.update_memory(target.id, status="active")
        assert db.fetchone("SELECT 1 FROM memories_fts WHERE memory_id=?", (target.id,))
    else:
        assert db.get_memory(target.id) is None and db.get_memory(touched.id) is None


def test_m08_invalidate_private_claim_before_the_first_segment(rt, monkeypatch):
    from dynamics_memory.services import followup_queue as cues

    now = datetime.now().replace(hour=13, minute=0, second=0).timestamp()
    room = "qq:FriendMessage:101"
    ev = rt.store.add_evidence(EvidenceTurn(room, "101", "我明天考试", persona_id="p", timestamp=now - 14 * 3600))
    mem = rt.store.add_memory(MemoryRecord(room, ev.text, atom_type="planned", persona_id="p",
                                           evidence_ids=[ev.id], created_at=ev.timestamp))
    assert rt.followup_queue.capture_from_extraction(room, [ev], [mem], persona_id="p", now=now)
    checks = []

    async def stub(*, before_segment, **kwargs):
        rt.store.update_memory_status(mem.id, "forgotten")
        checks.append(await before_segment())
        return {"sent": False, "reason": "delivery_interrupted"}

    monkeypatch.setattr(cues, "compute_speaker_familiarity", lambda *a, **kw: {"level": "high"})
    host = rt.handle.hub.register_extension("chat_dynamics", "2.0.0", official=True)
    host.register_api("POST", cues.CORE_OUTREACH_DISPATCH_PATH, stub)
    outcome = asyncio.run(rt.followup_queue.maybe_dispatch_private_proactive(rt.handle, umo=room, persona_id="p", now=now))
    assert checks == [False] and not outcome["dispatched"]
    assert rt.followup_queue.build_reactive_followup_block(room, "101", persona_id="p", now=now) == ("", 0)


def test_m22_large_duplicate_set_advances_after_restart(rt):
    db = rt.store
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        conn.executemany("INSERT INTO memories(umo,content,created_at,last_accessed_at) VALUES(?,?,?,?)",
                         [(ROOM, "同一件事", now, now)] * 405)
    assert rt.extraction_service.run_maintenance(ROOM)["deduped"] == 400
    db.close()
    db.init()
    assert rt.extraction_service.run_maintenance(ROOM)["deduped"] == 4
    assert db.list_memories(ROOM)["total"] == 1
    assert db.fetchone("SELECT count(*) n FROM memories WHERE superseded_by=405")["n"] == 404


def test_m08_exact_legacy_cue_link_is_upgraded_once_without_touching_manual_cues(tmp_path):
    import sqlite3

    from dynamics_memory.services.followup_queue import FollowupQueueService
    from dynamics_memory.store import UnifiedMemoryStore
    from dynamics_memory.store.schema import apply_unified_schema

    path = tmp_path / "legacy.db"
    now = time.time()
    start = now - 13 * 3600
    raw = sqlite3.connect(path)
    try:
        apply_unified_schema(raw)
        raw.execute("CREATE TABLE _sdk_schema_meta(key TEXT PRIMARY KEY,value TEXT)")
        raw.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version','8')")
        raw.execute("""INSERT INTO evidence(umo,group_id,persona_id,sender_id,text,timestamp)
                       VALUES(?,'42','p','101','明天考试',?)""", (ROOM, start))
        raw.execute("""INSERT INTO memories(umo,persona_id,content,atom_type,evidence_ids_json,created_at,last_accessed_at)
                       VALUES(?,'p','明天考试','planned','[1]',?,?)""", (ROOM, start, start))
        raw.executemany("""INSERT INTO followup_cues(umo,persona_id,member_id,cue_key,summary,source_evidence_ids_json,
                            due_at,expires_at,created_at,updated_at) VALUES(?,'p','101',?,?,?,?,?,?,?)""",
                        [(ROOM, key, text, ids, now - 10, now + 800, start, start)
                         for key, text, ids in (("derived", "明天考试", "[1]"), ("manual", "准备开黑", "[]"))])
        raw.commit()
    finally:
        raw.close()
    store = UnifiedMemoryStore(path)
    try:
        store.init()
        q = FollowupQueueService(store)
        assert q.build_reactive_followup_block(ROOM, "101", persona_id="p", query="考试")[1] == 1
        store.update_memory_status(1, "forgotten")
        store.close()
        store.init()
        assert q.build_reactive_followup_block(ROOM, "101", persona_id="p", query="考试") == ("", 0)
        assert q.build_reactive_followup_block(ROOM, "101", persona_id="p", query="开黑")[1] == 2
    finally:
        store.close()
