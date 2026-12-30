"""Source-bound evidence grades and reversible updates for lean group memory."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord, ReviewItem
from dynamics_memory.services.memory_evidence import (
    assess,
    conflict_targets,
    effective_level,
    preference_key,
    refresh_edit,
)
from dynamics_memory.services.memory_relation import proposals
from dynamics_memory.store import UnifiedMemoryStore
from dynamics_memory.store.memory_conflicts import source_digest, transition

ROOM = "qq:GroupMessage:123456"
LOCAL = timezone(timedelta(hours=8))


@pytest.fixture
def store():
    db = UnifiedMemoryStore(":memory:")
    db.init()
    try:
        yield db
    finally:
        db.close()


def say(store, text, *, days=0, author="11", room=ROOM, persona="anan", **kwargs):
    at = (datetime.now(LOCAL) - timedelta(days=days)).replace(hour=0, minute=0, second=1)
    return store.add_evidence(EvidenceTurn(room, author, text, persona_id=persona, timestamp=at.timestamp(), **kwargs))


def candidate(turn, kind="preference", content=None):
    return MemoryRecord(turn.umo, content or turn.text, persona_id=turn.persona_id, atom_type=kind,
                        evidence_ids=[turn.id], created_at=turn.timestamp, confidence=1.0, importance=1.0)


def offer(store, old):
    digest = source_digest(store, old.umo, old.persona_id, old.evidence_ids)
    return {old.id: {**old.to_dict(), "evidence_hash": digest}}


def graded(store, turn, *, offered=None, kind="preference", content=None, allowed=None):
    record = candidate(turn, kind, content)
    level = assess(store, record, [turn], offered, allowed=allowed)
    assert level
    return store.add_memory(record)


@pytest.mark.parametrize("kind, text, level", [
    ("factual", "我住在成都", "confirmed"),
    ("factual", "安安，记住我生日是5月6日", "confirmed"),
    ("factual", "安安，记住我对花生过敏", "confirmed"),
    ("factual", "小葵，请记住我生日是5月6日", "confirmed"),
    ("factual", "听说，记住我对花生过敏", "impression"),
    ("factual", "小李说，记住我对花生过敏", "impression"),
    ("preference", "我一直喜欢绿茶", "confirmed"),
    ("preference", "我对花生过敏", "confirmed"),
    ("factual", "我喜欢绿茶", "impression"),
    ("preference", "我今天特别喜欢绿茶", "impression"),
    ("preference", "听说他喜欢绿茶", "impression"),
    ("preference", "我喜欢这个！", "impression"),
    ("preference", "我太喜欢🥒了", "impression"),
    ("planned", "我明天去参加读书会", "confirmed"),
    ("planned", "周五晚上八点一起打麻将", "confirmed"),
    ("planned", "我明天可能去读书会", "impression"),
    ("factual", "我住在成都吗？", "impression"),
    ("episodic", "读书会结束后大家一起合了影", "probable"),
])
def test_levels_follow_authors_words_instead_of_model_confidence(store, kind, text, level):
    rec = graded(store, say(store, text), kind=kind)
    assert rec.metadata["evidence_level"] == effective_level(store, rec) == level
    if level == "impression":
        assert rec.atom_type != "preference" and rec.confidence <= 0.5


def test_cross_day_promotion_uses_exact_source_and_downgrades_on_withdrawal(store):
    original = say(store, "我很喜欢绿茶！", days=1, message_id="m1")
    prior = graded(store, original)
    assert prior.atom_type == "episodic" and effective_level(store, prior) == "impression"
    latest = say(store, "我喜欢绿茶", message_id="m2")
    newer = graded(store, latest, offered=offer(store, prior))
    support = newer.metadata["evidence_support"]
    assert support["memory_id"] == prior.id and support["evidence_ids"] == [original.id]
    assert newer.evidence_ids == [latest.id] and newer.atom_type == "preference"
    assert effective_level(store, newer) == "probable"
    store.touch_memories([prior.id, newer.id])
    assert effective_level(store, newer) == "probable"
    assert effective_level(store, newer, allowed=lambda t: t.id != original.id) == "impression"
    store.update_evidence(original.id, hidden=True)
    assert effective_level(store, newer) == "impression"
    assert not effective_level(store, prior)
    store.update_evidence(latest.id, hidden=True)
    assert not effective_level(store, newer)


@pytest.mark.parametrize("other", [
    {"text": "我喜欢红茶"}, {"text": "我喜欢绿茶冰淇淋"}, {"text": "我讨厌绿茶"},
    {"text": "我喜欢绿茶", "author": "12"}, {"text": "我喜欢绿茶", "room": ROOM+"1"},
    {"text": "我喜欢绿茶", "persona": "else"}, {"text": "我喜欢绿茶", "role": "assistant"},
    {"text": "我喜欢绿茶", "days": 0}, {"text": "我喜欢绿茶", "metadata": {"reply_to_id": "q"}},
    {"text": "我喜欢绿茶", "days": 61}, {"text": "他说我喜欢绿茶"}, {"text": "我喜欢绿茶吗？"},
])
def test_weak_or_incompatible_evidence_cannot_upgrade(store, other):
    prior = graded(store, say(store, **{"days": 1, **other})) if other.get("days", 0) < 60 else store.add_memory(
        candidate(say(store, **other)))
    current = graded(store, say(store, "我喜欢绿茶"), offered=offer(store, prior))
    assert effective_level(store, current) == "impression"
    assert "evidence_support" not in current.metadata


def test_duplicate_delivery_never_counts_twice(store):
    earlier = say(store, "我喜欢茶", days=1, message_id="identical")
    prior = graded(store, earlier)
    replay = say(store, "我喜欢茶", message_id="identical")
    assert replay.id == earlier.id
    assert effective_level(store, graded(store, replay, offered=offer(store, prior))) == "impression"


def test_cross_day_support_in_one_batch(store):
    first = say(store, "我喜欢绿茶", days=1)
    second = say(store, "我很喜欢绿茶")
    record = candidate(second)
    record.evidence_ids = [first.id, second.id]
    assert assess(store, record, [first, second]) == "probable"
    assert effective_level(store, store.add_memory(record)) == "probable"


def test_old_support_is_bound_to_memory_revision_and_original_generation(store):
    first = say(store, "我喜欢绿茶", days=1)
    prior = graded(store, first)
    old = offer(store, prior)
    newer = graded(store, say(store, "我喜欢绿茶"), offered=old)
    store.update_memory(prior.id, content="我喜欢红茶")
    assert effective_level(store, newer) == "impression"
    assert effective_level(store, graded(store, say(store, "我喜欢绿茶"), offered=old)) == "impression"
    store.update_evidence(first.id, text="我喜欢红茶")
    store.update_evidence(first.id, text=first.text)
    assert not effective_level(store, prior)


def test_preference_conflicts_require_same_object_and_go_through_existing_review(store):
    prior = graded(store, say(store, "我喜欢茶", days=1))
    unrelated = graded(store, say(store, "我喜欢奶茶", days=1))
    offered = {**offer(store, prior), **offer(store, unrelated)}
    neg = say(store, "我讨厌茶")
    replacement = candidate(neg)
    targets = conflict_targets(store, replacement, [neg], offered, [unrelated.id])
    assert targets == [prior.id]
    conflicts = proposals(store, replacement, targets, offered, {"relations": {}})
    assert [old.id for old, _ in conflicts] == [prior.id]
    assert assess(store, replacement, [neg], offered, conflicts=conflicts) == "disputed"
    replacement = store.add_memory(replacement)
    review = store.enqueue_review(ReviewItem(
        ROOM, "memory", "memory_conflict", "偏好更正", persona_id=prior.persona_id, target_id=str(prior.id),
        payload={"old_memory_id": prior.id, "new_memory_id": replacement.id},
        before={"status": "active", "superseded_by": None}, evidence_ids=replacement.evidence_ids,
    ))
    assert effective_level(store, prior) == effective_level(store, replacement) == "disputed"
    transition(store, review.id, "approved", "reviewer")
    assert not effective_level(store, store.get_memory(prior.id))
    assert effective_level(store, store.get_memory(replacement.id)) == "confirmed"
    transition(store, review.id, "rolled_back", "reviewer")
    assert effective_level(store, store.get_memory(prior.id)) == "impression"
    assert not effective_level(store, store.get_memory(replacement.id))


def test_expired_plan_and_persona_boundaries(store):
    turn = say(store, "我明天参加读书会")
    rec = graded(store, turn, kind="planned")
    assert effective_level(store, rec, now=time.time()+90*86400) == ""
    rec.metadata["event_day"] = "2020-02-01"
    assert effective_level(store, rec) == ""
    wrong = candidate(turn)
    wrong.persona_id = "another"
    assert assess(store, wrong, [turn]) == ""
    assert preference_key(say(store, "我喜欢茶")) == ("11", "茶", 1)


def test_refresh_edit_cannot_inherit_evidence_or_override_conflicts(store):
    first = graded(store, say(store, "我喜欢绿茶", days=1))
    newer = graded(store, say(store, "我喜欢绿茶"), offered=offer(store, first))
    newer.content = "手工核对后改写的原话"
    assert not effective_level(store, newer)
    assert refresh_edit(store, newer)
    assert effective_level(store, newer) == "impression"
    assert "evidence_support" not in newer.metadata
    newer.metadata["evidence_level"] = "disputed"
    newer.content = "编辑不能替代审核"
    assert not refresh_edit(store, newer)
    assert not effective_level(store, newer)


@pytest.mark.parametrize("wrong", ["小月喜欢红茶", "小月不喜欢绿茶", "小月喜欢绿茶冰淇淋"])
def test_model_swapping_objects_or_polarity_cannot_gain_support(store, wrong):
    first = graded(store, say(store, "我喜欢绿茶", days=1))
    newer = graded(store, say(store, "我喜欢绿茶"), offered=offer(store, first), content=wrong)
    assert effective_level(store, newer) == "impression"


@pytest.mark.parametrize("text,summary", [
    ("安安，记住我生日是5月6日", "小月生日是7月6日"),
    ("我住在成都", "小月住在北京"),
    ("我对花生过敏", "小月对海鲜过敏"),
    ("我对花生过敏", "小月对花生不过敏"),
])
def test_shared_words_alone_cannot_confirm_wrong_values(store, text, summary):
    rec = graded(store, say(store, text), kind="factual", content=summary)
    assert effective_level(store, rec) != "confirmed"


@pytest.mark.parametrize("kind, text, summary", [
    ("planned", "我明天八点去考试", "小明明天九点去考试"),
    ("planned", "我明天去医院复诊", "小明后天去医院复诊"),
    ("planned", "我星期五上午八点去考试", "小明周五下午八点去考试"),
    ("planned", "我明天上午八点半去考试", "小明明天上午8:40去考试"),
    ("planned", "我今晚八点参加考试", "小明今晚不参加考试"),
    ("planned", "我不是周五考试，是周六考试", "小明周五考试"),
    ("planned", "我明天去复诊", "小明明天上午8点去复诊"),
    ("factual", "我对花生过敏", "小明对花生没有过敏反应"),
    ("factual", "我对花生没有过敏反应", "小明对花生过敏"),
    ("factual", "我叫小王", "小明不叫小王"),
    ("factual", "我不叫小王，我叫小张", "小明叫小王"),
    ("factual", "我家养了两只小猫", "小明家养了三只小猫"),
    ("factual", "我有20个苹果", "小明有18个苹果"),
])
def test_wrong_numbers_times_and_negated_values_never_confirm(store, kind, text, summary):
    rec = graded(store, say(store, text), kind=kind, content=summary)
    assert rec.metadata["evidence_level"] == effective_level(store, rec) == "impression"


@pytest.mark.parametrize("text,summary", [
    ("我明天八点去考试", "小明明天8:00去考试"),
    ("我明天上午八点半去考试", "小明明天上午8:30去考试"),
    ("我周五晚上八点去复诊", "小明星期五晚上8点去复诊"),
])
def test_equivalent_explicit_times_still_confirm(store, text, summary):
    rec = graded(store, say(store, text), kind="planned", content=summary)
    assert effective_level(store, rec) == "confirmed"


@pytest.mark.parametrize("summary,level", [
    ("小明明天晚上八点去攀岩", "confirmed"),
    ("小明明晚九点去攀岩", "impression"),
    ("小明明早八点去攀岩", "impression"),
    ("小明后天晚上八点去攀岩", "impression"),
    ("小明明晚八点不去攀岩", "impression"),
])
def test_short_acceptance_must_match_invitation(store, summary, level):
    invitation = say(store, "明晚八点一起去攀岩吗？", author="22", message_id="offer", extracted=True)
    reply = say(store, "好", metadata={"reply_to_id": "offer", "reply_to_sender_id": "22"})
    record = candidate(reply, kind="planned", content=summary)
    record.evidence_ids.append(invitation.id)
    record.metadata["reply_context"] = {str(reply.id): invitation.id}
    assert assess(store, record, [reply]) == level


@pytest.mark.parametrize("name,text,summary,expected", [
    ("小月", "我对花生过敏", "小月（123456789）对花生过敏", "confirmed"),
    ("小月", "我生日是5月6日", "小月 (123456789) 生日是5月6日", "confirmed"),
    ("不吃饭8号", "我生日是5月6日", "不吃饭8号（123456789）生日是5月6日", "confirmed"),
    ("不存在123", "我对花生过敏", "不存在123对花生过敏", "confirmed"),
    ("小月", "我对花生过敏", "小月（123456788）对花生过敏", "impression"),
    ("小月", "我对花生过敏", "小雨（123456789）对花生过敏", "impression"),
    ("小月", "我对花生过敏", "小雨对花生过敏", "impression"),
    ("小月", "我对花生过敏", "小月姐姐对花生过敏", "impression"),
    ("小月", "我对花生过敏", "小月姐姐（123456789）对花生过敏", "impression"),
    ("不吃饭8号", "我对花生过敏", "不吃饭8号（123456789）对花生没有过敏反应", "impression"),
    ("小月", "我叫小王", "小月（123456789）不叫小王", "impression"),
])
def test_only_matching_author_labels_are_excluded_from_value_checks(store, name, text, summary, expected):
    source = say(store, text, author="123456789", sender_name=name)
    rec = graded(store, source, kind="factual", content=summary)
    assert effective_level(store, rec) == expected


def test_no_followup_from_invented_clock_or_negated_summary(tmp_path, monkeypatch):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    plugin.config.update(raw_memory_groups=ROOM, lean_extraction_groups=ROOM, enable_vectors=False)
    try:
        seen = []

        def capture(umo, turns, memories, **kwargs):
            seen.extend(m.content for m in memories)
            return len(memories)

        monkeypatch.setattr(plugin.extraction_service.followup_queue, "capture_from_extraction", capture)
        exam = say(plugin.store, "我明天八点去考试", sender_name="小明")
        say(plugin.store, "明晚去攀岩吗？", author="22", message_id="offer", extracted=True)
        reply = say(plugin.store, "好", sender_name="小明", metadata={"reply_to_id": "offer", "reply_to_sender_id": "22"})
        doctor = say(plugin.store, "我明天去医院复诊", sender_name="小明")
        cases = [(exam.id, "小明明天九点去考试"), (reply.id, "小明明早去攀岩"),
                 (doctor.id, "小明明天不去医院复诊"), (exam.id, "小明明天八点去考试")]
        hub.llm.bind_chat(AsyncMock(return_value=json.dumps({"memories": [
            {"content": text, "atom_type": "planned", "evidence_ids": [eid]} for eid, text in cases
        ]})))
        result = asyncio.run(plugin.extraction_service.extract_pending_turns(ROOM, min_turns=1))
        assert result["memories_added"] == 4
        assert seen == ["小明明天八点去考试"]
    finally:
        plugin.dispose()


def test_an_unrepeated_summary_can_still_gain_and_lose_support(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    plugin.config.update(raw_memory_groups=ROOM, lean_extraction_groups=ROOM, enable_vectors=False)
    try:
        first = say(plugin.store, "我喜欢绿茶", days=2, extracted=True)
        old = graded(plugin.store, first)
        hub.llm.bind_chat(AsyncMock(return_value='{"memories":[]}'))
        for days, expected in ((2, "impression"), (1, "probable")):
            latest = say(plugin.store, "我很喜欢绿茶", days=days)
            result = asyncio.run(plugin.extraction_service.extract_pending_turns(ROOM, min_turns=1))
            assert result["processed_turns"] == 1 and result["memories_added"] == 0
            assert effective_level(plugin.store, plugin.store.get_memory(old.id)) == expected
        plugin.store.update_evidence(latest.id, hidden=True)
        assert effective_level(plugin.store, plugin.store.get_memory(old.id)) == "impression"
        assert plugin.store.get_evidence(first.id).text == first.text
    finally:
        plugin.dispose()


def test_full_extraction_preserves_raw_words_and_routes_conflict_to_human_review(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    plugin.config.update(raw_memory_groups=ROOM, lean_extraction_groups=ROOM, enable_vectors=False)
    try:
        seen = []
        for day, text, grade in [(2, "我喜欢茶", "impression"), (1, "我很喜欢茶", "probable"), (0, "我讨厌茶", "disputed")]:
            turn = say(plugin.store, text, days=day)
            chat = AsyncMock(return_value=json.dumps({"memories": [
                {"content": text, "atom_type": "preference", "evidence_ids": [turn.id]},
            ]}))
            hub.llm.bind_chat(chat)
            result = asyncio.run(plugin.extraction_service.extract_pending_turns(ROOM, min_turns=1))
            assert result["memories_added"] == 1
            item = plugin.store.fetchone("SELECT id FROM memories ORDER BY id DESC LIMIT 1")
            rec = plugin.store.get_memory(item["id"])
            assert effective_level(plugin.store, rec) == grade
            assert plugin.store.get_evidence(turn.id).text == text
            seen.append(rec.id)
        assert result["conflicts_queued"] == 2
        assert all(effective_level(plugin.store, m) == "disputed" for m in plugin.store.get_memories_by_ids(seen))
        decisions = plugin.store.list_reviews(ROOM, domain="memory")["items"]
        for item in decisions:
            plugin.extraction_service.approve_review(item["id"])
        assert effective_level(plugin.store, plugin.store.get_memory(seen[-1])) == "confirmed"
        for item in decisions:
            plugin.extraction_service.rollback_review(item["id"])
        assert not effective_level(plugin.store, plugin.store.get_memory(seen[-1]))
        assert effective_level(plugin.store, plugin.store.get_memory(seen[0])) == "impression"
    finally:
        plugin.dispose()
