"""Reading races, existing databases, and the actual evidence supplied to a conversation."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import reset_hub
from chat_dynamics.sdk.growth import SCHEDULER_RECEIPT
from dynamics_world.models import HorizonCandidate, ReadingNote
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.reading_context import reading_cue
from dynamics_world.store import WorldSQLiteStore

PID, ROOM = "demo", "demo:GroupMessage:101"
PROPOSAL = {
    "digest": "鹿在湖边留下脚印", "reflection": "脚印通往哪里",
    "discussion_questions": [{"topic": "湖泊", "question": "你喜欢湖边的什么动物？"},
                              {"topic": "脚印", "question": "你见过鹿的脚印吗？"}],
}


@pytest.fixture
def world(tmp_path, monkeypatch):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"enable_idle_reading": False})
    monkeypatch.setattr(rt.horizons, "_deep_read", AsyncMock(return_value=(PROPOSAL, True)))
    monkeypatch.setattr(rt.horizons, "_independent_review", AsyncMock(return_value=("approved", "")))
    try:
        yield rt
    finally:
        rt.dispose()
        reset_hub()


def seed(world, title="湖畔"):
    return world.store.upsert_candidate(HorizonCandidate(
        persona_id=PID, candidate_id="selected", title=title, full_text="正文材料", content_ready=True,
        meta={"watch_mode": "full_text"},
    ))


async def read(world):
    return await world.horizons.run_idle_reading_cycle(
        PID, candidate_id="selected", group_id="101", target_umo=ROOM, force=True,
    )


def change(world, action):
    if action == "delete":
        world.store.delete_candidate("selected")
    elif action == "replace":
        world.store.delete_candidate("selected")
        seed(world)
    elif action == "edit":
        seed(world, "新标题")
    else:
        world.store.set_candidate_status("selected", "skipped")
        if action == "restore":
            world.store.set_candidate_status("selected", "new")


@pytest.mark.parametrize("stage", ["read", "review", "discard"])
@pytest.mark.parametrize("action", ["delete", "dismiss", "restore", "replace", "edit"])
def test_inflight_read_cannot_commit_against_replaced_candidate(world, monkeypatch, stage, action):
    async def run():
        seed(world)
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause(**_):
            entered.set()
            await release.wait()
            if stage == "review":
                return "approved", ""
            return ({"worth_recording": False} if stage == "discard" else PROPOSAL), True

        monkeypatch.setattr(world.horizons, "_independent_review" if stage == "review" else "_deep_read", pause)
        task = asyncio.create_task(read(world))
        await asyncio.wait_for(entered.wait(), 3)
        change(world, action)
        before = world.store.get_candidate("selected")
        release.set()
        assert await task == {"status": "skipped", "reason": "candidate_changed"}
        assert world.store.get_candidate("selected") == before
        assert not world.store.list_notes(PID) and not world.store.list_interests(PID)
        assert not world.store.list_discussions(PID) and not world.store.list_outreach(PID)
        assert world.store.count_reads_since(PID, 0) == 1
        if stage != "review":
            world.horizons._independent_review.assert_not_awaited()

    asyncio.run(run())


def materialized(world):
    seed(world)
    note = asyncio.run(read(world))["note"]
    item, = world.api.autonomy_api.intents.list(PID)
    assert item["payload"]["candidate_revision"] == note["candidate_revision"]
    assert item["payload"]["topic_revision"]
    return item, note


def check(world, item, action):
    body = {"action": action, "persona_id": PID, "intent_id": item["intent_id"], "claimed_by": "worker",
            "umo": ROOM, "group_id": "101", "for_autonomy": True}
    return asyncio.run(world.api.autonomy_api.mutate_intent(body=body))["ok"]


@pytest.mark.parametrize("stage", ["pending", "deferred", "claimed"])
@pytest.mark.parametrize("action", ["dismiss", "delete", "restore", "delete_topic", "used", "edit_topic", "revoke"])
def test_revoked_source_cancels_only_the_matching_offer(world, stage, action):
    item, note = materialized(world)
    ledger = world.api.autonomy_api.intents
    tid, iid = item["payload"]["topic_id"], item["intent_id"]
    manual = ledger.create(PID, target_umo=ROOM, topic=item["topic"])
    if stage == "claimed":
        assert check(world, item, "claim") and check(world, item, "check")
    if stage == "deferred":
        assert ledger.defer(iid, time.time() + 60)
    other = next(d for d in world.store.list_discussions(PID) if d.topic_id != tid)
    world.store.delete_discussion(other.topic_id)
    assert ledger.get(iid)["status"] == stage
    if action == "delete_topic":
        world.store.delete_discussion(tid)
    elif action == "used":
        world.store.update_discussion(tid, status="used")
        world.store.update_discussion(tid, status="open")
    elif action == "edit_topic":
        world.store.update_discussion(tid, question="完全不同的问题")
    elif action == "revoke":
        world.horizons.review_note(PID, note["note_id"], state="revoked")
        world.horizons.review_note(PID, note["note_id"], state="approved")
    else:
        change(world, action)
        assert not world.store.list_notes(PID, review_state="approved")
        assert not world.store.list_interests(PID)
        assert not world.store.list_discussions(PID)
    row = ledger.get(iid)
    assert row["status"] == "cancelled" and not row["claimed_by"] and not row["claimed_umo"]
    assert not check(world, item, "claim") and not check(world, item, "check") and not check(world, item, "release")
    assert ledger.get(manual["intent_id"])["status"] == "pending"
    assert not world.api.autonomy_api._with_evidence(item, PID)


def test_stale_approval_cannot_republish_or_reopen_history(world, monkeypatch):
    seed(world)
    monkeypatch.setattr(world.horizons, "_independent_review", AsyncMock(return_value=("pending_review", "")))
    nid = asyncio.run(read(world))["note"]["note_id"]
    change(world, "restore")
    assert not world.store.get_internal_state("pending_proposals", {})
    assert world.horizons.review_note(PID, nid, state="approved")["review_state"] == "revoked"
    assert not world.store.list_discussions(PID) and not world.store.list_outreach(PID)
    fresh = asyncio.run(read(world))["note"]
    assert fresh["note_id"] != nid
    world.horizons.review_note(PID, fresh["note_id"], state="approved")
    assert len(world.store.list_outreach(PID)) == 1
    assert world.horizons.review_note(PID, nid, state="approved")["review_state"] == "revoked"
    assert asyncio.run(read(world))["reason"] == "candidate_unavailable"


@pytest.mark.parametrize("target", ["candidate", "topic", "note"])
def test_revocation_rollback_and_independent_last_check(world, target):
    item, note = materialized(world)
    tid = item["payload"]["topic_id"]
    assert check(world, item, "claim")
    with pytest.raises(RuntimeError, match="abort"):
        with world.store.reading_transaction():
            if target == "candidate":
                change(world, "delete")
            elif target == "topic":
                world.store.delete_discussion(tid)
            else:
                world.horizons.review_note(PID, note["note_id"], state="revoked")
            assert not check(world, item, "check")
            raise RuntimeError("abort")
    assert check(world, item, "check")
    with closing(sqlite3.connect(world.store.db_path)) as external, external:
        if target == "candidate":
            external.execute("UPDATE horizon_candidates SET revision='changed'")
        elif target == "topic":
            external.execute("UPDATE discussion_topics SET revision='changed' WHERE topic_id=?", (tid,))
        else:
            external.execute("UPDATE reading_notes SET review_state='held'")
    assert not check(world, item, "check")
    assert world.api.autonomy_api.intents.get(item["intent_id"])["status"] == "cancelled"


def test_v12_upgrade_keeps_only_unambiguous_live_legacy_readings(tmp_path):
    path = tmp_path / "world.db"
    with closing(WorldSQLiteStore(path)) as store:
        store.execute("ALTER TABLE discussion_topics DROP COLUMN revision")
        store.execute("ALTER TABLE horizon_candidates DROP COLUMN revision")
        for col in ("candidate_revision", "chapter_number", "chapter_total"):
            store.execute(f"ALTER TABLE reading_notes DROP COLUMN {col}")
        store.execute("INSERT INTO horizon_candidates VALUES ('c',?,'src','test','rss','e','旧标题','','','','',0,'read',0,'{}')",
                      (PID,))
        store.execute("INSERT INTO reading_notes VALUES ('n',?,'c','rss','旧标题','','旧摘要','','metadata_only',"
                      "'approved','','external_media',0)", (PID,))
        store.execute("INSERT INTO discussion_topics VALUES ('t',?,'101','n','湖水','喜欢湖水吗','open',0)", (PID,))
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=path)
    try:
        api = rt.api.autonomy_api
        item = api.intents.create(PID, source="reading", kind="discussion", source_ref="n", topic="湖水",
                                  draft_text="喜欢湖水吗", dedupe_key="reading:n:0", target_umos=[ROOM])
        assert check(rt, item, "claim") and check(rt, item, "check")
        rt.store.execute("DELETE FROM discussion_topics")
        assert not check(rt, item, "check")
        assert not asyncio.run(api.list_intents(params={"persona_id": PID, "for_autonomy": True},
                                               receipt=SCHEDULER_RECEIPT))["data"]["items"]
        assert rt.store.get_candidate("c").status == "read"
        assert rt.store.get_note(PID, "n").watch_mode == "metadata_only"
        assert rt.store.fetchone("PRAGMA quick_check")["quick_check"] == "ok"
    finally:
        rt.dispose()
        reset_hub()


@pytest.mark.parametrize("length,mode", [(200, "book_chapter"), (3001, "book_excerpt")])
def test_only_reviewed_chapter_or_excerpt_reaches_chat(world, length, mode):
    world.store.save_book(PID, {"book_id": "book", "title": "湖畔", "total_chapters": 2,
                                "chapters": [{"label": "第一章", "text": "湖" * length},
                                             {"label": "第二章", "text": "尚未读到的远山"}]})
    note = asyncio.run(world.horizons.run_idle_reading_cycle(PID, book_id="book", force=True))["note"]
    assert (note["watch_mode"], note["chapter_number"], note["chapter_total"]) == (mode, 1, 2)
    cue = reading_cue(world, PID, ROOM, "101", "你最近读了什么书？")
    assert "第一章" in cue and "鹿在湖边留下脚印" in cue and "尚未读到" not in cue
    assert "全书" in cue and "不能声称" in cue and "没看过正片或正文" not in cue
    assert ("节选" in cue) == (mode == "book_excerpt")
    world.horizons.review_note(PID, note["note_id"], state="held")
    assert not reading_cue(world, PID, ROOM, "101", "你最近读了什么书？")


@pytest.mark.parametrize("kind,mode,restriction,summary", [
    ("ebook", "metadata_only", "只浏览过标题", False),
    ("bilibili", "metadata_only", "只浏览过标题", False),
    ("video_media", "subtitle_only", "只读过字幕", True),
    ("video", "keyframes_only", "关键帧索引", False),
    ("video", "keyframes_subtitle", "字幕和关键帧", True),
    ("video", "videoshot_only", "缩略图索引", False),
    ("bilibili", "native_video", "不能声称看过画面", False),
    ("video_media", "full_video", "看过完整视频", True),
])
def test_media_scope_is_evidence_specific(world, kind, mode, restriction, summary):
    note = ReadingNote(persona_id=PID, source_kind=kind, watch_mode=mode, title="海边日出", digest="天边泛红")
    world.store.save_note(note)
    query = "你最近读了什么书？" if kind == "ebook" else "你最近看了什么视频？"
    cue = reading_cue(world, PID, ROOM, "101", query)
    assert restriction in cue and ("天边泛红" in cue) == summary
    assert "天边泛红" not in json.dumps(world.store.list_outreach(PID), ensure_ascii=False)


@pytest.mark.parametrize("action", ["delete", "rewind", "drop"])
def test_book_changes_revoke_the_chapter_and_never_reopen_the_old_offer(world, action):
    world.store.save_book(PID, {"book_id": "book", "title": "湖畔", "total_chapters": 2,
                                "chapters": [{"label": "第一章", "text": "鹿"}, {"label": "第二章", "text": "鸟"}]})
    asyncio.run(world.horizons.run_idle_reading_cycle(PID, group_id="101", target_umo=ROOM, book_id="book", force=True))
    item, = world.api.autonomy_api.intents.list(PID)
    assert check(world, item, "claim")
    if action == "delete":
        world.store.delete_book("book")
    else:
        world.store.update_book_progress("book", chapter_index=0 if action == "rewind" else 1,
                                         status="reading" if action == "rewind" else "dropped", continuity={})
        world.store.update_book_progress("book", chapter_index=1, status="reading", continuity={})
    assert not reading_cue(world, PID, ROOM, "101", "你最近读了什么书？")
    assert not check(world, item, "check")
    assert not world.store.list_outreach(PID, status="pending")
    assert not world.store.list_discussions(PID)
