"""Regression checks for source holds, invalid rollbacks and teardown using synthetic material."""

import asyncio
import gc
import weakref
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services.source_verification import capture
from dynamics_memory.services.text_utils import build_fts_query, index_text
from dynamics_memory.store.source_checks import confirm_own

U = "qq:GroupMessage:42"
ALT = "other:GroupMessage:42"
PRIVATE = "小甲喜欢蓝色风铃"
UPDATED = "小甲讨厌蓝色风铃"
API = "/api/dynamics/memory/"


@pytest.fixture
def p(tmp_path):
    obj = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    obj.config.update(enable_vectors=False, enable_rerank=False)
    try:
        yield obj
    finally:
        obj.dispose()


def post(p, path, **kwargs):
    return asyncio.run(p.handle.panel.dispatch("POST", API + path, body=kwargs))


def listing(p, **kwargs):
    return asyncio.run(p.handle.panel.dispatch("GET", API + "memories", params={"umo": U, **kwargs}))


def add(p, n=1, **kwargs):
    turns = [p.store.add_evidence(EvidenceTurn(U, "a", PRIVATE, persona_id="p")) for _ in range(n)]
    rec = p.store.add_memory(MemoryRecord(U, PRIVATE, persona_id="p", evidence_ids=[e.id for e in turns],
                                         **kwargs), embedding=[1.0, 0], indexed_tokens=index_text(PRIVATE))
    return rec, turns


def expected(item):
    return dict(memory_id=item["id"], expected_umo=U, expected_persona="p", expected_revision=item["review_revision"])


@pytest.mark.parametrize("hide", [True, False])
def test_m01_command_never_echoes_content(p, hide):
    rec, _ = add(p)
    if hide:
        p.chronicle_store.hide_target(U, "member", "a")
    assert p.store.get_memory(rec.id).status == ("hidden" if hide else "active")

    async def run(room, admin):
        event = SimpleNamespace(unified_msg_origin=room, is_admin=lambda: admin, plain_result=str, stop_event=lambda: None)
        return "".join([x async for x in p.cmd_forget(event, str(rec.id))])

    assert "未找到" in asyncio.run(run(ALT, True))
    assert "仅管理员" in asyncio.run(run(U, False))
    for _ in range(2):
        reply = asyncio.run(run(U, True))
        assert PRIVATE not in reply and "已遗忘记忆 #1" in reply and "会话" in reply
    p.chronicle_store.unhide_target(U, "member", "a")
    assert p.store.get_memory(rec.id).status == "forgotten"


@pytest.mark.parametrize("n", [1, 2])
def test_m02_fulltext_vector_command_hold_and_positive_review(p, n):
    rec, turns = add(p, n)
    db = p.store
    other = db.add_memory(MemoryRecord(U, "其他事实", persona_id="p"), embedding=[0, 1])
    query = build_fts_query("蓝色风铃")
    assert db.search_memories_fts(U, query)
    guard = capture(p.runtime, U, "p")
    db.update_evidence(turns[0].id, text=PRIVATE)
    assert guard() and db.get_memory(rec.id).status == "active"
    db.update_evidence(turns[0].id, text=UPDATED)
    assert not guard() and db.get_memory(rec.id).status == "needs_review"
    assert not db.search_memories_fts(U, query)
    assert [r.id for r, _ in db.fetch_memories_with_vectors(U)] == [other.id]
    assert PRIVATE not in asyncio.run(p.commands.cmd_search_memory(U, "蓝色风铃", persona_id="p"))
    assert not db.fetchone("SELECT 1 FROM memories_fts WHERE memory_id=?", (rec.id,))
    with pytest.raises(ValueError, match="核验"):
        db.update_memory(rec.id, status="active")
    db.close()
    db.init()
    item = listing(p, status="needs_review")["items"][0]
    assert item["held"] and item["source_kind"] == "unknown" and item["evidence_ids"] == rec.evidence_ids
    scope = expected(item)
    detail = post(p, "memories/sources", **scope)
    assert len(detail["sources"]) == n and detail["sources"][0]["text"] == UPDATED
    payload = dict(**scope, confirmed=True, source_digest=detail["source_digest"], content=UPDATED)
    for bad in (dict(expected_umo=ALT), dict(expected_persona="other"), dict(expected_revision=0),
                dict(source_digest="wrong"), dict(confirmed=False)):
        with pytest.raises(ValueError):
            post(p, "memories/revalidate", **(payload | bad))
    result = post(p, "memories/revalidate", **payload)
    assert result["memory"]["status"] == "active" and not result["vector_ready"]
    assert db.search_memories_fts(U, query)[0][0].content == UPDATED
    assert [r.id for r, _ in db.fetch_memories_with_vectors(U)] == [other.id]
    with pytest.raises(ValueError):
        post(p, "memories/revalidate", **payload)
    current = next(i for i in listing(p)["items"] if i["id"] == rec.id)
    versions = post(p, "memories/sources", **expected(current))["versions"]
    assert len(versions) == 1 and versions[0]["content"] == PRIVATE


def test_m02_changed_back_or_unhidden_still_needs_review(p):
    rec, turns = add(p)
    p.chronicle_store.hide_target(U, "member", "a")
    p.store.update_evidence(turns[0].id, text=UPDATED)
    assert p.store.get_memory(rec.id).status == "hidden"
    p.chronicle_store.unhide_target(U, "member", "a")
    scope = expected(listing(p, status="needs_review")["items"][0])
    detail = post(p, "memories/sources", **scope)
    p.store.update_evidence(turns[0].id, text=PRIVATE)
    with pytest.raises(ValueError):
        post(p, "memories/revalidate", **scope, source_digest=detail["source_digest"], content=UPDATED, confirmed=True)
    assert p.store.get_memory(rec.id).status == "needs_review"
    p.store.update_evidence(turns[0].id, hidden=True)
    with pytest.raises(ValueError):
        post(p, "memories/sources", **expected(listing(p, status="needs_review")["items"][0]))


def test_m02_stale_result_after_rerank_and_replacement_after_embed(p, monkeypatch):
    rec, turns = add(p)
    original = p.handle.slots.invoke

    async def mutate(name, *args, **kwargs):
        out = await original(name, *args, **kwargs)
        if name == "memory.reranker":
            p.store.update_evidence(turns[0].id, text=UPDATED)
        return out

    monkeypatch.setattr(p.handle.slots, "invoke", mutate)
    assert not asyncio.run(p.recall_service.recall(U, "蓝色风铃", persona_id="p", use_rerank=True))
    scope = expected(listing(p, status="needs_review")["items"][0])
    detail = post(p, "memories/sources", **scope)
    p.config["enable_vectors"] = True
    p.recall_service.config["enable_vectors"] = True

    async def embed(*args, **kwargs):
        p.store.update_evidence(turns[0].id, text="第三版")
        return [[1, 2]]

    monkeypatch.setattr(type(p.handle.llm), "embed", embed)
    with pytest.raises(ValueError):
        post(p, "memories/revalidate", **scope, confirmed=True, source_digest=detail["source_digest"], content=UPDATED)
    assert p.store.get_memory(rec.id).status == "needs_review" and not p.store.fetch_memories_with_vectors(U)


def test_m03_omitted_is_not_invalid_and_revision_is_per_trait(p):
    def make(key):
        return p.learning_service.create_manual_trait(umo=U, persona_id="p", category="slang", trait_key=key,
                                                       value={"text": "开饭"})["trait"]["id"]
    tid, second = make("晚餐"), make("午餐")
    p.store.traits.update_trait(second, value={"text": "吃面"})
    before = p.store.get_trait(tid).to_dict()
    for bad in (2, 999, "two", True, 1.2, 0, -1, "", None, 2**64):
        with pytest.raises(ValueError):
            post(p, "traits/rollback", trait_id=tid, target_revision=bad)
        assert p.store.get_trait(tid).to_dict() == before
    assert post(p, "traits/rollback", trait_id=tid)["trait"]["status"] == "rolled_back"
    assert post(p, "traits/rollback", trait_id=second, target_revision="1")["trait"]["revision"] == 3


def test_m08_count_by_provenance_and_exact_member_confirmation(p):
    rec, turns = add(p)
    legacy, _ = add(p, 0, metadata={"v1_id": 41, "owner_id": "a"})
    unknown, _ = add(p, 0)
    post(p, "memories/create", umo=U, persona_id="p", content="人工填写")
    page = listing(p, limit=1)
    assert page["total"] == 4 and page["source_counts"] == dict(legacy=1, linked=1, unknown=1, manual=1)
    assert listing(p, source_kind="legacy")["items"][0]["id"] == legacy.id
    assert "可追溯" in asyncio.run(p.commands.cmd_search_memory(U, "蓝色风铃", persona_id="p"))
    p.store.add_memory(MemoryRecord(U, "上个月去森林公园", persona_id="p", metadata={"v1_id": 77}),
                       indexed_tokens=index_text("上个月去森林公园"))
    assert "旧版迁入" in asyncio.run(p.commands.cmd_search_memory(U, "森林公园", persona_id="p"))
    eid = turns[0].id
    assert not confirm_own(p.store, U, "p", "a", unknown.id, eid)
    for args in ((ALT, "p", "a"), (U, "other", "a"), (U, "p", "other")):
        assert not confirm_own(p.store, *args, legacy.id, eid)
    assert confirm_own(p.store, U, "p", "a", legacy.id, eid)
    assert confirm_own(p.store, U, "p", "a", rec.id, eid)
    assert listing(p)["source_counts"]["linked"] == 2
    assert p.store.get_memory(legacy.id).metadata["v1_id"] == 41
    p.chronicle_store.hide_target(U, "member", "a")
    assert not confirm_own(p.store, U, "p", "a", rec.id, eid)


def test_d05_current_owner_cleanup_and_weak_references(tmp_path):
    hub = DynamicsHub()
    for index in range(4):
        p = DynamicsMemoryPlugin(data_dir=tmp_path / str(index), hub=hub)
        old = weakref.ref(p.runtime)
        assert hub._member_summary[0] is p.handle
        p.dispose()
        assert not hasattr(hub, "_member_summary")
        del p
        gc.collect()
        assert old() is None
    older = hub.register_extension("older", "2")
    newer = hub.register_extension("newer", "2")
    hub._member_summary = (newer, lambda: "ok")
    older.dispose()
    assert hub._member_summary[1]() == "ok"
    newer.dispose()
    assert not hasattr(hub, "_member_summary")
