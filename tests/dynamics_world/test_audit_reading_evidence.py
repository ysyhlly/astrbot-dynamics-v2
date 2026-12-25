"""W14: every public reading derivative needs a current, same-persona source."""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.models import DiscussionTopic, ReadingNote, StagedInterest
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.autonomy_reading import match_unread
from dynamics_world.services.life_threads import LifeThreadService

PID = "reader"
GROUP = "17"
ROOM = "demo:GroupMessage:17"
TOPIC = "星空摄影"
QUESTION = "你喜欢哪种星星？"


@pytest.fixture
def world(tmp_path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    try:
        yield rt
    finally:
        rt.dispose()
        reset_hub()


def read(world, monkeypatch, *, text="蓝色星星", question=QUESTION, now=None):
    proposal = {
        "digest": text, "reflection": "随感" + text,
        "discussion_questions": [{"topic": TOPIC, "question": question}],
        "staged_interest": {"topic": TOPIC, "summary": "兴趣" + text},
    }
    chat = AsyncMock(side_effect=[json.dumps(proposal), '{"verdict":"approve"}'])
    world.horizons.analysis_provider, world.horizons.review_provider = "read", "review"
    world.handle.hub.llm.bind_chat(chat)
    clip = world.horizons.add_clipping(PID, title="作品" + text, text=text + "的照片。")
    result = asyncio.run(world.horizons.run_idle_reading_cycle(
        PID, force=True, group_id=GROUP, target_umo=ROOM, candidate_id=clip["candidate_id"], now=now,
    ))
    assert result["note"]["review_state"] == "approved"
    return result["note"]["note_id"]


def contexts(world):
    return [
        world.horizons.build_context_block(PID, group_id=GROUP),
        world.commands.tool_query_horizons_topics(persona_id=PID, group_id=GROUP),
    ]


def candidates(world):
    return asyncio.run(world.api.autonomy_api.list_intents(
        params={"persona_id": PID, "for_autonomy": True},
    ))["data"]["items"]


@pytest.mark.parametrize("action", ["revoked", "held", "rejected", "pending_review", "delete", "direct"])
def test_w14_withdrawal_is_visible_in_all_readers_and_after_reload(world, monkeypatch, action):
    store = world.store
    nid = read(world, monkeypatch)
    assert all(QUESTION in block and TOPIC in block for block in contexts(world))
    assert [i["source_ref"] for i in candidates(world)] == [nid]
    assert store.list_interests(PID)[0].topic == TOPIC
    world.horizons.add_clipping(PID, title=TOPIC + "入门", text="相机。")
    threads = LifeThreadService(store)
    assert match_unread(store, PID, threads.list_threads(PID))
    # A group reinforcement alone is not a second independent source.
    api = world.api.horizons_api
    assert asyncio.run(api.mutate_interest(body={"persona_id": PID, "topic": TOPIC, "origin_umo": ROOM}))["ok"]
    if action == "direct":
        note = store.get_note(PID, nid)
        note.review_state = "revoked"
        store.save_note(note)
    else:
        response = asyncio.run(api.mutate_notes(body={
            "persona_id": PID, "action": "delete" if action == "delete" else "review", "state": action, "note_id": nid,
        }))
        assert response["ok"]
    store.close()
    assert not candidates(world)
    assert not store.list_discussions(PID, group_id=GROUP, status="all")
    assert not store.list_interests(PID)
    assert not world.horizons.list_interests(PID)
    assert all(QUESTION not in block and TOPIC not in block for block in contexts(world))
    assert not match_unread(store, PID, threads.list_threads(PID))
    assert "蓝色星星" not in str(world.clock.list_events(PID))
    assert not asyncio.run(api.mutate_interest(body={"persona_id": PID, "topic": TOPIC, "origin_umo": ROOM}))["ok"]


@pytest.mark.parametrize("remove_newest", [True, False])
def test_w14_multiple_sources_rebuild_summary_heat_and_question(world, monkeypatch, remove_newest):
    now = time.time()
    first = read(world, monkeypatch, now=now - 500)
    second = read(world, monkeypatch, text="红色星星", question="你喜欢拍流星吗？", now=now)
    combined = world.store.list_interests(PID)[0]
    assert combined.heat_score == pytest.approx(1.8)
    assert combined.summary == "兴趣红色星星"
    withdrawn, remaining = (second, first) if remove_newest else (first, second)
    world.horizons.review_note(PID, withdrawn, state="revoked")
    item, = world.store.list_interests(PID)
    assert item.interest_id == combined.interest_id
    assert item.summary == ("兴趣蓝色星星" if remove_newest else "兴趣红色星星")
    assert item.heat_score == pytest.approx(1.2)
    assert item.last_reinforced_at == (now - 500 if remove_newest else now)
    assert [d.note_id for d in world.store.list_discussions(PID)] == [remaining]
    assert [i["source_ref"] for i in candidates(world)] == [remaining]
    assert world.store.delete_note(remaining)
    assert not world.store.list_interests(PID)
    assert not world.store.list_discussions(PID)


def test_w14_keep_manual_support_and_scope_and_never_trust_orphan_discussions(world, monkeypatch):
    store = world.store
    manual = store.upsert_interest(StagedInterest(persona_id=PID, topic=TOPIC, summary="人工兴趣", heat_score=0.7))
    store.save_discussion(DiscussionTopic(persona_id=PID, topic="生活", question="手动问题"))
    other = store.save_note(ReadingNote(persona_id="other", title="其他角色"))
    store.save_discussion(DiscussionTopic(persona_id="other", note_id=other.note_id, question="另一角色问题"))
    for nid in ("orphan", other.note_id):
        store.save_discussion(DiscussionTopic(persona_id=PID, note_id=nid, question="不应展示"))
    recorded = read(world, monkeypatch)
    store.boost_interest(manual.interest_id, delta=0.2)
    world.horizons.review_note(PID, recorded, state="revoked")
    kept, = store.list_interests(PID)
    assert kept.interest_id == manual.interest_id
    assert kept.summary == "人工兴趣" and kept.heat_score == pytest.approx(0.9)
    assert [d.question for d in store.list_discussions(PID, status="all")] == ["手动问题"]
    assert [d.question for d in store.list_discussions("other")] == ["另一角色问题"]
    assert all("手动问题" in block and "不应展示" not in block and QUESTION not in block for block in contexts(world))


def test_w14_stale_discussion_inserted_after_revoke_is_filtered_before_limit(world):
    note = world.store.save_note(ReadingNote(persona_id=PID, review_state="held"))
    world.store.save_discussion(DiscussionTopic(persona_id=PID, question="可见"))
    for _ in range(35):
        world.store.save_discussion(DiscussionTopic(persona_id=PID, note_id=note.note_id, question="待审问题"))
    assert [d.question for d in world.store.list_discussions(PID)] == ["可见"]
    assert all("待审问题" not in block for block in contexts(world))


def test_w14_later_manual_interest_survives_retraction_and_explicit_deletion_wins(world, monkeypatch):
    nid = read(world, monkeypatch)
    manual = world.store.upsert_interest(StagedInterest(persona_id=PID, topic=TOPIC, summary="后加的手动兴趣", heat_score=0.5))
    world.horizons.review_note(PID, nid, state="revoked")
    item, = world.store.list_interests(PID)
    assert item.interest_id == manual.interest_id and item.summary == "后加的手动兴趣"
    assert item.heat_score == pytest.approx(0.5)
    next_note = read(world, monkeypatch, text="新照片")
    assert world.store.delete_interest(item.interest_id)
    world.horizons.review_note(PID, next_note, state="revoked")
    assert not world.store.list_interests(PID)


def test_w14_pending_proposal_not_lost_on_rollback_or_kept_after_delete(world, monkeypatch):
    world.horizons.review_mode = "human"
    chat = AsyncMock(return_value=json.dumps({
        "digest": "待审资料", "staged_interest": {"topic": TOPIC}, "discussion_questions": [{"question": QUESTION}],
    }))
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    nids = []
    for label in ["甲", "乙"]:
        clip = world.horizons.add_clipping(PID, title=label, text="待审资料" + label)
        result = asyncio.run(world.horizons.run_idle_reading_cycle(PID, candidate_id=clip["candidate_id"], force=True))
        nids.append(result["note"]["note_id"])
    assert world.store.delete_note(nids[0])
    with monkeypatch.context() as patch:
        def fail(_):
            raise RuntimeError("discussion failed")

        patch.setattr(world.store, "save_discussion", fail)
        with pytest.raises(RuntimeError, match="discussion failed"):
            world.horizons.review_note(PID, nids[1], state="approved")
    assert not world.store.list_interests(PID)
    assert world.store.get_note(PID, nids[1]).review_state == "pending_review"
    assert list(world.store.get_internal_state("pending_proposals", {})) == [nids[1]]
    world.horizons.review_note(PID, nids[1], state="approved")
    world.horizons.review_note(PID, nids[1], state="approved")
    assert world.store.get_internal_state("pending_proposals") == {}
    assert [d.question for d in world.store.list_discussions(PID)] == [QUESTION]
    assert [i.topic for i in world.store.list_interests(PID)] == [TOPIC]
