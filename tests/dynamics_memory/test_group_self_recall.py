"""Group recall with real SQLite search, sender attribution and ambiguous evidence."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.models import EvidenceTurn, MemoryRecord, RecallHit, ReviewItem
from dynamics_memory.services.recall import grounded_hits, passes_group_threshold
from dynamics_memory.services.recall_utils import direct_self_match
from dynamics_memory.services.runtime import DynamicsMemoryRuntime
from dynamics_memory.services.text_utils import index_text

GROUP = "test:GroupMessage:one"
QUESTION = "你还记得我家小猫的名字叫什么吗？"


@pytest.fixture()
def memory(tmp_path):
    hub = DynamicsHub()
    runtime = DynamicsMemoryRuntime(tmp_path / "memory.db", {}, hub=hub)
    runtime.config.update(enable_vectors=False, enable_rerank=False, learning_enabled=False,
                          impression_enabled=False, followup_queue_enabled=False,
                          filtering_settings_use_persona_filtering=True)
    try:
        yield runtime
    finally:
        runtime.dispose()


def _seed(memory, sender, name, text, *, umo=GROUP, persona="a", kind="factual", body=None,
          role="user", embedding=None, evidence_persona=None, evidence_umo=None):
    source = memory.store.add_evidence(EvidenceTurn(
        evidence_umo or umo, sender, text, sender_name=name, role=role,
        group_id=umo.split(":")[-1] if "GroupMessage" in umo else "",
        persona_id=persona if evidence_persona is None else evidence_persona,
    ), indexed_tokens=index_text(text))
    if body is None:
        body = name + text.removeprefix("我")
    return memory.store.add_memory(MemoryRecord(
        umo, body, persona_id=persona, evidence_ids=[source.id], atom_type=kind,
        importance=0.95, confidence=0.98,
    ), indexed_tokens=index_text(body), embedding=embedding)


async def _ask(memory, sender="me", name="小荷", query=QUESTION, *, umo=GROUP, persona="a"):
    ctx = ReplyContext(umo, umo.split(":")[-1] if "GroupMessage" in umo else "", persona, query, sender, name,
                       extra={"speculative_prefetch": True, "context_tier": "full"})
    result = await memory.handle.hub.bus.run_middleware("before_reply_context", ctx)
    ids = result.extra["memory_injected_ids"]
    assert [hit["memory_id"] for hit in result.extra["memory_hits"]] == ids
    return ids, "\n".join(result.system_blocks)


@pytest.mark.parametrize("rerank", [False, True])
@pytest.mark.parametrize("vectors", [False, True])
def test_same_topic_each_speaker_and_persona_keeps_own_quote(memory, rerank, vectors):
    async def embed(texts, **_):
        return [[1.0, 0.0] for _ in texts]

    memory.handle.hub.llm.bind_embed(embed)
    memory.config.update(enable_rerank=rerank, enable_vectors=vectors)
    scopes = [(GROUP, "a", "me", "小荷", "白糖"), ("test:GroupMessage:two", "a", "me", "小荷", "芝麻"),
              (GROUP, "b", "me", "小荷", "芋泥"), ("test:FriendMessage:me", "a", "me", "小荷", "海盐"),
              (GROUP, "a", "other", "阿灯", "核桃")]
    rows = [_seed(memory, sid, name, f"我家小猫的名字叫{tag}，这是我亲自取的名字。", umo=u, persona=p,
                  body=f"{name}家小猫的名字叫{tag}。", embedding=[1.0, 0.0] if vectors else None)
            for u, p, sid, name, tag in scopes]

    async def exercise():
        outputs = await asyncio.gather(*(_ask(memory, sid, name, umo=u, persona=p) for u, p, sid, name, _ in scopes))
        for i, (ids, prompt) in enumerate(outputs):
            assert ids == [rows[i].id]
            assert [j for j, s in enumerate(scopes) if s[-1] in prompt] == [i]
        assert not (await _ask(memory, "unknown", "小荷"))[0]
        for u, p, sid, name, _ in scopes:
            ids, actual = await _ask(memory, sid, name, umo=u, persona=p, query=QUESTION.replace("小猫", "小狗"))
            assert not ids and all(tag not in actual for *_, tag in scopes)
        memory.store.update_evidence(rows[0].evidence_ids[0], hidden=True)
        ids, prompt = await _ask(memory)
        assert not ids and "白糖" not in prompt and "核桃" not in prompt
        assert (await _ask(memory, "other", "阿灯"))[0] == [rows[-1].id]

    asyncio.run(exercise())


@pytest.mark.parametrize(("query", "text"), [
    ("你还记得我家小猫的名字叫什么吗？", "我家小猫的名字叫白糖。"),
    ("还记得我的第一台电脑是什么牌子吗", "我的第一台电脑是飞鸟。"),
    ("安安，你记不记得我以前住在哪里？", "我以前住在杭州。"),
    ("记得我看中的那把吉他是多少钱？", "我看中的那把吉他是三千元。"),
])
def test_floor_only_for_explicit_verbatim_self_lookup(query, text):
    ev = dict(id=2, text=text, sender_id="me", sender_name="荷", role="user")
    hit = RecallHit(9, "荷" + text[1:], 0.08, bm25_score=0.05, evidence=[ev], evidence_ids=[2])
    assert passes_group_threshold(hit, query, "me")
    assert not passes_group_threshold(hit, query, "other")
    assert not passes_group_threshold(hit, query, "")
    for changed in (replace(hit, evidence=[]), replace(hit, evidence_ids=[2, 3]),
                    replace(hit, evidence=[ev, dict(ev, id=3)]), replace(hit, evidence=[dict(ev, role="assistant")]),
                    replace(hit, evidence=[dict(ev, hidden=True)]), replace(hit, evidence=[dict(ev, text="转述「"+text+"」")]),
                    replace(hit, evidence=[dict(ev, text=query)]), replace(hit, evidence=[dict(ev, text="我养过乌龟。")]),
                    replace(hit, content="旁人的无关话题"), replace(hit, conflicts=[{"review_id": 2}]),
                    replace(hit, metadata={"recent_echo_suppressed": True}), replace(hit, atom_type="episodic"),
                    replace(hit, vector_score=0.01), replace(hit, bm25_score=None)):
        assert not passes_group_threshold(changed, query, "me")
    for vague in ("我是谁", "你还记得我吗", "你还记得我们家小猫叫什么吗？", "我之前说过什么", "帮我看看天气"):
        assert not passes_group_threshold(hit, vague, "me")


def test_competing_duplicate_with_same_display_name_does_not_win_tool_limit(memory):
    _seed(memory, "other", "小荷", "我家小猫的名字叫白糖。")
    mine = _seed(memory, "me", "小荷", "我家小猫的名字叫白糖。")
    hits = asyncio.run(memory.recall_service.recall(GROUP, QUESTION, sender_id="me", sender_name="小荷",
                                                   persona_id="a", top_k=1, touch=False))
    assert [h.memory_id for h in grounded_hits(hits, QUESTION, "me")] == [mine.id]
    assert direct_self_match(hits[0], QUESTION, "me")


@pytest.mark.parametrize("variant", ["own", "same_author", "reported", "ambiguous", "pending"])
def test_conflicting_preferences_require_verified_distinct_subjects(memory, variant):
    a = _seed(memory, "a", "小荷", "我喜欢喝抹茶拿铁。", kind="preference")
    sid, name = ("a", "小荷") if variant == "same_author" else ("b", "阿灯")
    b = _seed(memory, sid, name, "我不喜欢喝抹茶拿铁。" if variant != "reported" else "小荷不喜欢喝抹茶拿铁。",
              kind="preference", body=("小荷" if variant == "ambiguous" else name)+"不喜欢喝抹茶拿铁。")
    if variant == "pending":
        memory.store.enqueue_review(ReviewItem(GROUP, "memory", "memory_conflict", "review", {"new_memory_id": b.id},
                                              target_id=str(a.id), persona_id="a"))
    hits = asyncio.run(memory.recall_service.builtin_retrieve(GROUP, "喝抹茶拿铁", persona_id="a"))
    assert len(hits) == 2
    if variant == "own":
        assert not any(h.conflicts for h in hits)
        assert {h.memory_id for h in grounded_hits(hits, "大家喜欢喝抹茶拿铁吗", "c")} == {a.id, b.id}
        for who, rec in (("a", a), ("b", b)):
            assert [h.memory_id for h in grounded_hits(hits, "我喜欢抹茶吗", who)] == [rec.id]
    else:
        assert all(h.conflicts for h in hits)
        assert not grounded_hits(hits, "我喜欢抹茶吗", "a")


@pytest.mark.parametrize("origin,persona", [(GROUP, "b"), ("test:GroupMessage:two", "a"), ("test:FriendMessage:me", "a")])
def test_malformed_memory_evidence_link_does_not_inject(memory, origin, persona):
    _seed(memory, "me", "小荷", "我家小猫的名字叫白糖。", evidence_persona=persona, evidence_umo=origin)
    hits = asyncio.run(memory.recall_service.builtin_retrieve(GROUP, QUESTION, persona_id="a"))
    assert hits == []
    assert not asyncio.run(_ask(memory))[0]


def test_conflict_from_either_search_survives_speaker_merge(memory):
    ev = dict(id=1, text="我家小猫的名字叫白糖。", sender_id="me", sender_name="小荷", role="user")
    raw = RecallHit(1, "小荷家小猫的名字叫白糖。", 0.2, evidence=[ev], evidence_ids=[1],
                    conflicts=[{"other_memory_id": 9}])
    ext = memory.handle.hub.register_extension("test_recall", "1", title="fixture")
    ext.register_slot("memory.retriever", "two_results", lambda _, q, **kw: [raw if q == QUESTION else
                       replace(raw, score=.9, conflicts=[])], label="fixture")
    memory.handle.hub.update_slot("memory.retriever", "two_results")
    try:
        hits = asyncio.run(memory.recall_service.recall(GROUP, QUESTION, sender_id="me", sender_name="小荷", touch=False))
        assert hits and hits[0].conflicts and not grounded_hits(hits, QUESTION, "me")
    finally:
        ext.dispose()


def test_direct_recall_tool_requires_the_subject_in_the_speakers_actual_quote():
    unrelated = dict(id=11, text="我家小狗的名字叫汤圆。", sender_id="me", role="user")
    targeted = dict(id=12, text="我家小猫叫山竹。", sender_id="me", role="user")
    hit = RecallHit(9, "小荷家小猫的名字叫汤圆。", 0.98, rerank_score=.99, evidence=[unrelated], evidence_ids=[11])
    assert not grounded_hits([hit], QUESTION, "me")
    for ev in (dict(targeted, role="assistant"), dict(targeted, role="system"), dict(targeted, hidden=True),
               dict(targeted, sender_id="someone_else")):
        assert not grounded_hits([replace(hit, evidence=[unrelated, ev], evidence_ids=[11, 12])], QUESTION, "me")
    hits = grounded_hits([replace(hit, evidence=[unrelated, targeted], evidence_ids=[11, 12])], QUESTION, "me")
    assert len(hits) == 1 and hits[0].content == targeted["text"] and hits[0].evidence_ids == [12]
    assert grounded_hits([hit], "你还记得小荷家小狗的名字叫什么吗？", "someone_else")


def test_personal_question_in_private_requires_own_visible_source_even_in_authorized_groups(memory):
    private = "test:FriendMessage:me"
    memory.config.update(filtering_settings_enable_group_to_private_recall=True,
                         filtering_settings_private_shared_group_sources=GROUP,
                         filtering_settings_private_shared_group_instance_id="a")
    shared = _seed(memory, "me", "小荷", "我家小猫的名字叫白糖。")
    _seed(memory, "peer", "小荷", "我家小猫的名字叫雪糕。")
    _seed(memory, "me", "小荷", "我家小猫的名字叫烤梨。", umo="test:GroupMessage:two")
    _seed(memory, "me", "小荷", "我家小猫的名字叫菠萝。", persona="b")
    _seed(memory, "me", "小荷", "我家小狗的名字叫芝麻。", umo=private)
    _seed(memory, "me", "小荷", "我家小猫的名字叫白云。", umo="test:FriendMessage:else")

    async def exercise():
        ids, text = await _ask(memory, umo=private)
        assert ids == [shared.id] and "白糖" in text
        assert not any(t in text for t in ("烤梨", "菠萝", "芝麻", "白云", "雪糕"))
        assert not (await _ask(memory, query=QUESTION.replace("小猫", "小狗")))[0]
        assert not (await _ask(memory, umo=private, persona="b"))[0]
        memory.config["filtering_settings_enable_group_to_private_recall"] = False
        assert not (await _ask(memory, umo=private))[0]
        memory.config["filtering_settings_enable_group_to_private_recall"] = True
        memory.store.update_evidence(shared.evidence_ids[0], hidden=True)
        assert not (await _ask(memory, umo=private))[0]

    asyncio.run(exercise())
