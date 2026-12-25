"""W13, W16 and P08: book cursor, review evidence and manual changes are independent."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.horizons import HorizonsService

PID = "reader"
BOOK = "book"
UNVERIFIED = "未通过的线索X"


@pytest.fixture
def world(tmp_path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    rt.store.save_book(PID, {
        "book_id": BOOK, "title": "航海", "total_chapters": 5,
        "chapters": [{"label": f"第{i}章", "text": f"航程 {i}。"} for i in range(1, 6)],
    })
    try:
        yield rt
    finally:
        rt.dispose()
        reset_hub()


def chapter(world, **kwargs):
    return asyncio.run(world.horizons.run_idle_reading_cycle(PID, book_id=BOOK, force=True, **kwargs))


def progress(world, **kwargs):
    return asyncio.run(world.api.horizons_api.mutate_bookshelf(
        body={"persona_id": PID, "book_id": BOOK, "action": "update_progress", **kwargs}
    ))["data"]


def proposal(summary, **extra):
    return json.dumps({"digest": f"摘要{summary}", "continuity": {"summary": summary, **extra}}, ensure_ascii=False)


@pytest.mark.parametrize(("mode", "verdict", "state"), [
    ("llm", "reject", "rejected"), ("llm", "hold", "held"), ("human", "", "pending_review"),
    ("llm_then_human", "approve", "pending_review"), ("llm", "approve", "approved"),
])
def test_w13_only_approved_continuity_reaches_model(world, monkeypatch, mode, verdict, state):
    answers = [proposal(UNVERIFIED, characters="船长X", open_questions="宝藏X")]
    if verdict:
        answers.append(json.dumps({"verdict": verdict}))
    answers.append('{"worth_recording":false}')
    chat = AsyncMock(side_effect=answers)
    world.horizons.analysis_provider, world.horizons.review_provider = "read", "review"
    world.handle.hub.llm.bind_chat(chat)
    world.horizons.review_mode = mode
    assert chapter(world)["note"]["review_state"] == state
    first = world.store.list_books(PID)[0]
    assert first["chapter_index"] == 1
    assert (UNVERIFIED in str(first["continuity"])) == (state == "approved")
    assert chapter(world)["reason"] == "not_worth_recording"
    prompt = chat.await_args.args[0]
    for marker in ("已核验前文摘要", UNVERIFIED, "船长X", "宝藏X"):
        assert (marker in prompt) == (state == "approved")
    assert world.store.list_books(PID)[0]["chapter_index"] == 2


@pytest.mark.parametrize("retract", ["revoked", "delete"])
def test_w13_delayed_approval_restart_out_of_order_and_retraction(world, monkeypatch, retract):
    chat = AsyncMock(side_effect=[
        proposal("第一章港口", characters="船长甲"), proposal("第二章海湾"),
        '{"worth_recording":false}', '{"worth_recording":false}',
    ])
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    world.horizons.review_mode = "human"
    first = chapter(world)["note"]["note_id"]
    second = chapter(world)["note"]["note_id"]
    assert "第一章港口" not in chat.await_args.args[0]
    world.store.close()
    world.horizons = HorizonsService(world.store, world.clock, world.handle)
    for note_id in (second, first):
        assert world.horizons.review_note(PID, note_id, state="approved")["review_state"] == "approved"
    assert world.store.list_books(PID)[0]["chapter_index"] == 2
    chapter(world)
    prompt = chat.await_args.args[0]
    assert "第二章海湾" in prompt and "第一章港口" not in prompt and "船长甲" in prompt
    if retract == "delete":
        assert world.store.delete_note(second)
    else:
        world.horizons.review_note(PID, second, state="revoked")
    chapter(world)
    prompt = chat.await_args.args[0]
    assert "第一章港口" in prompt and "第二章海湾" not in prompt
    assert world.store.list_books(PID)[0]["chapter_index"] == 4


def test_w13_manual_summary_wins_over_late_approval(world, monkeypatch):
    chat = AsyncMock(side_effect=[proposal(UNVERIFIED), '{"worth_recording":false}'])
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    world.horizons.review_mode = "human"
    nid = chapter(world)["note"]["note_id"]
    progress(world, continuity={"summary": "人工前情"})
    world.horizons.review_note(PID, nid, state="approved")
    chapter(world)
    assert "人工前情" in chat.await_args.args[0] and UNVERIFIED not in chat.await_args.args[0]


def test_w13_progress_and_proposal_rollback_if_note_cannot_be_saved(world, monkeypatch):
    world.horizons.review_mode = "human"
    monkeypatch.setattr(world.handle.hub.llm, "chat", AsyncMock(return_value=proposal(UNVERIFIED)))
    before = world.store.list_books(PID)
    with monkeypatch.context() as patch:
        def fail(_):
            raise RuntimeError("storage unavailable")

        patch.setattr(world.store, "save_note", fail)
        with pytest.raises(RuntimeError, match="storage unavailable"):
            chapter(world)
    assert world.store.list_books(PID) == before
    assert world.store.count_reads_since(PID, 0) == 0
    assert not world.store.fetchall("SELECT * FROM horizon_book_continuity WHERE note_id<>''")
    assert world.clock.get_state(PID).last_idle_read_at == 0
    assert chapter(world)["note"]["review_state"] == "pending_review"


def test_w13_rewind_does_not_disclose_later_chapters_or_late_approvals(world, monkeypatch):
    world.horizons.review_mode = "human"
    chat = AsyncMock(side_effect=[proposal("初到海边"), proposal("大结局"), '{"worth_recording":false}'])
    monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
    first = chapter(world)["note"]["note_id"]
    world.horizons.review_note(PID, first, state="approved")
    second = chapter(world)["note"]["note_id"]
    assert progress(world, chapter_index=0)["continuity"] == {}
    world.horizons.review_note(PID, second, state="approved")
    chapter(world)
    assert "已核验前文摘要" not in chat.await_args.args[0]


@pytest.mark.parametrize("stage", ["read", "review", "skip"])
@pytest.mark.parametrize(("cursor", "status"), [(4, "dropped"), (5, "finished"), (0, "reading")])
def test_w16_inflight_completion_never_reverts_book(world, monkeypatch, stage, cursor, status):
    begun, release = asyncio.Event(), asyncio.Event()
    manual = {"summary": "人工设定的前情", "characters": "编辑"}
    api = world.api.horizons_api

    async def chat(prompt, **kwargs):
        reviewing = "proposal" in prompt
        if reviewing == (stage == "review"):
            begun.set()
            await release.wait()
        if reviewing:
            return '{"verdict":"approve"}'
        return '{"worth_recording":false}' if stage == "skip" else proposal(UNVERIFIED)

    world.horizons.analysis_provider, world.horizons.review_provider = "read", "review"
    world.handle.hub.llm.bind_chat(chat)

    async def run():
        task = asyncio.create_task(world.horizons.run_idle_reading_cycle(PID, book_id=BOOK, force=True))
        await asyncio.wait_for(begun.wait(), timeout=2)
        await api.mutate_bookshelf(body={
            "persona_id": PID, "book_id": BOOK, "action": "update_progress",
            "chapter_index": cursor, "status": status, "continuity": manual,
        })
        edited = world.store.list_books(PID)[0]
        release.set()
        await asyncio.wait_for(task, timeout=2)
        book = world.store.list_books(PID)[0]
        assert (book["chapter_index"], book["status"], book["continuity"]) == (cursor, status, manual)
        assert edited == book
        assert not world.store.list_notes(PID)
        assert not world.store.list_interests(PID)
        assert world.store.count_reads_since(PID, 0) == 1

    asyncio.run(run())


def test_p08_finished_cursor_rewinds_to_first_chapter_and_resumes(world, monkeypatch):
    book = world.horizons.upload_book(PID, filename="海.txt", raw_bytes="第一章 潮汐\n月亮。\n第二章 海湾\n远航。".encode())
    api = world.api.horizons_api
    bid = book["book_id"]
    assert book["total_chapters"] == 2
    monkeypatch.setattr(world.handle.hub.llm, "chat", AsyncMock(return_value='{"worth_recording":false}'))

    async def run():
        async def action(name, **kw):
            return (await api.mutate_bookshelf(body={"action": name, "book_id": bid, "persona_id": PID, **kw}))["data"]

        await action("read_next")
        await action("read_next")
        meta = (await api.list_book_chapters(params={"book_id": bid, "persona_id": PID}))["data"]
        assert (meta["chapter_index"], meta["status"]) == (2, "finished")
        last = (await api.get_book_chapter(params={"book_id": bid, "index": 1, "persona_id": PID}))["data"]
        assert "远航" in last["text"]
        rewound = await action("update_progress", chapter_index=0)
        assert (rewound["chapter_index"], rewound["status"]) == (0, "reading")
        assert (await action("read_next"))["reason"] == "not_worth_recording"
        assert world.store.get_book_chapters_meta(bid)["chapter_index"] == 1
        assert (await action("update_progress", chapter_index=99))["status"] == "finished"
        assert (await action("update_progress", chapter_index=1, status="dropped"))["status"] == "dropped"

    asyncio.run(run())
