"""One clock advance for the entire persona, independent of session insertion order."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import IdleTickEvent, get_hub, reset_hub
from chat_dynamics.services import tuning_sync
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.schedule_rollover import parse_slot_ts, tz_of


@pytest.mark.parametrize("order", [(0, 1, 2), (1, 2, 0), (2, 0, 1)])
def test_per_session_events_and_one_clock_per_persona(tmp_path, monkeypatch, order):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"persona_id": "anna"})
    hub = get_hub()
    ts = parse_slot_ts("2026-12-17", "15:00", tz_of("Asia/Shanghai"))
    reads, updates, seen = [], [], []
    monkeypatch.setattr(rt, "start_heartbeat", lambda: True)
    monkeypatch.setattr(rt, "_schedule_idle_read", lambda *a: reads.append(a))
    monkeypatch.setattr(rt, "_sync_scene_with_clock", lambda pid, state, **kw: updates.append((pid, state.state)))
    monkeypatch.setattr(rt, "_schedule_llm_schedule_enrich", lambda *a: None)
    monkeypatch.setattr("time.time", lambda: ts)
    rt.handle.on("on_idle_tick", lambda e: seen.append(e.umo), priority=70)
    sessions = [
        SimpleNamespace(umo=f"qq:GroupMessage:{idx}", group_id=str(idx), persona_id=pid, last_activity=ts - age)
        for idx, (pid, age) in enumerate([("anna", 4000), ("default", 18), ("beth", 5000)])
    ]
    core = SimpleNamespace(_sessions={sessions[i].umo: sessions[i] for i in order}, hub=hub)
    try:
        rt.clock.note_interaction("unbound", now=ts - 5000)
        assert asyncio.run(tuning_sync.emit_idle_ticks(core, default_persona_id="anna")) == 3
        assert seen == list(core._sessions)
        assert sorted(updates) == [("anna", "awake"), ("beth", "idle"), ("unbound", "idle")]
        assert not rt.store.list_life_events("anna", kind="clock.transition")
        assert rt._last_active_session == {"anna": (sessions[1].umo, "1"), "beth": (sessions[2].umo, "2")}
        assert sorted(reads) == [("beth", "2", sessions[2].umo, ts), ("unbound", "", "", ts)]
        asyncio.run(rt.on_idle_tick(IdleTickEvent(umo=sessions[0].umo, persona_id="anna", now=ts, idle_seconds=4000)))
        assert len(updates) == 3
        # A missing end marker cannot contaminate the next heartbeat.
        asyncio.run(
            rt.on_idle_tick(
                IdleTickEvent(
                    umo="old", persona_id="anna", now=ts + 1, idle_seconds=0, metadata={"idle_batch_end": False}
                )
            )
        )
        asyncio.run(
            rt.on_idle_tick(
                IdleTickEvent(
                    umo="new", persona_id="anna", now=ts + 2, idle_seconds=3500, metadata={"idle_batch_end": True}
                )
            )
        )
        assert rt._last_active_session["anna"][0] == "new"
        assert len(rt.store.list_life_events("anna", kind="clock.transition")) == 1
    finally:
        rt.dispose()
        reset_hub()
