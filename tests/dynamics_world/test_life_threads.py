"""M3 life-thread tests: persistent cross-day threads, evidence advances, statuses."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dynamics_world.services.life_threads import LifeThreadService
from dynamics_world.store import WorldSQLiteStore


def test_life_thread_advances_are_evidence_deduped_and_cross_day(tmp_path) -> None:
    store = WorldSQLiteStore(tmp_path / "world.db")
    svc = LifeThreadService(store)
    now = 50_000.0
    made = svc.create("anan", title="弄明白那本书的结尾", kind="reading", origin="horizons",
                      source_refs=["note-1"], note="先记下来", now=now)
    same = svc.create("anan", title="弄明白那本书的结尾", now=now + 10.0)
    assert same["thread_id"] == made["thread_id"]

    first = svc.advance(made["thread_id"], stage="reading:metadata_only", note="只看了简介",
                        evidence_ref="note-1", heat_delta=0.25, now=now + 100.0)
    assert first["progress"]["entries"][-1]["stage"] == "reading:metadata_only"
    count = len(first["progress"]["entries"])
    again = svc.advance(made["thread_id"], stage="reading:full", note="重复证据", evidence_ref="note-1", now=now + 200.0)
    assert len(again["progress"]["entries"]) == count
    second = svc.advance(made["thread_id"], stage="reading:full", note="读完了", evidence_ref="note-2",
                         heat_delta=0.25, now=now + 86400.0)
    assert len(second["progress"]["entries"]) == count + 1
    assert second["last_advanced_at"] == now + 86400.0
    assert second["heat"] > first["heat"]

    paused = svc.set_status(made["thread_id"], "paused", now=now + 90000.0, note="过几天再想")
    assert paused["status"] == "paused"
    completed = svc.set_status(made["thread_id"], "completed", now=now + 100000.0)
    assert completed["status"] == "completed"
    assert [t["thread_id"] for t in svc.list_threads("anan", status="completed")] == [made["thread_id"]]
    with pytest.raises(ValueError):
        svc.advance(made["thread_id"], stage="late", note="不能再推进", now=now + 100000.0)


def test_enroll_from_reading_links_evidence_and_reuses_thread(tmp_path) -> None:
    store = WorldSQLiteStore(tmp_path / "world.db")
    svc = LifeThreadService(store)
    now = 60_000.0
    note1 = SimpleNamespace(note_id="note-a", title="海边的书", digest="书里讲了潮汐", watch_mode="full_text")
    note2 = SimpleNamespace(note_id="note-b", title="海边的书", digest="后来又读了一章", watch_mode="full_text")
    first = svc.enroll_from_reading("anan", topic="海边的书", note=note1, now=now)
    assert first and first["progress"]["entries"][-1]["evidence_ref"] == "note-a"
    again = svc.enroll_from_reading("anan", topic="海边的书", note=note1, now=now + 10.0)
    assert again["thread_id"] == first["thread_id"] and len(again["progress"]["entries"]) == 1
    later = svc.enroll_from_reading("anan", topic="海边的书", note=note2, now=now + 86400.0)
    assert later["thread_id"] == first["thread_id"] and len(later["progress"]["entries"]) == 2
    assert later["progress"]["entries"][-1]["stage"] == "reading:full_text"


def test_life_thread_heat_decays_and_pauses_when_stale(tmp_path) -> None:
    store = WorldSQLiteStore(tmp_path / "world.db")
    svc = LifeThreadService(store)
    now = 70_000.0
    thread = svc.create("anan", title="最近在追的一本书", now=now)
    assert svc.effective_heat(thread, now=now) == 1.0
    assert svc.decay(now=now + 3600.0)["paused"] == 0
    stale = svc.decay(now=now + 60 * 86400.0)
    assert stale["paused"] == 1 and stale["paused_ids"] == [thread["thread_id"]]
    assert svc.get(thread["thread_id"])["status"] == "paused"
    # A freshly advanced thread survives the same clockspan.
    fresh = svc.create("anan", title="刚读过的话题", now=now)
    svc.advance(fresh["thread_id"], stage="reading:full_text", note="刚读完", evidence_ref="n-1", now=now + 59 * 86400.0)
    assert svc.decay(now=now + 60 * 86400.0)["paused"] == 0
