"""Local regressions for narrative budgets, configured clocks and physiological settling."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.life_options import inspect_world
from dynamics_world.services.persona_clock import PersonaClockService
from dynamics_world.services.schedule_rollover import settle_body_and_active_slot
from dynamics_world.services.works_schedule import WorksScheduleService
from dynamics_world.store import WorldSQLiteStore


@pytest.fixture
def clock():
    store = WorldSQLiteStore(":memory:")
    try:
        yield PersonaClockService(store)
    finally:
        store.close()


def _propose(clock, room, pid="p", **kwargs):
    return clock.propose_outreach(pid, target_umo=room, topic="近况", draft_text="草稿", **kwargs)


@pytest.mark.parametrize("budget", [1, 51, 60])
def test_w06_hourly_budget_per_persona_and_exact_target(clock, budget):
    clock.apply_config({"narrative_outreach_hourly_budget": budget})
    for room in ["qq:GroupMessage:123", "other:GroupMessage:123"]:
        for _ in range(budget):
            assert _propose(clock, room).target_umo == room
        with pytest.raises(ValueError, match="外联意图已达上限"):
            _propose(clock, "ignored", target_umos=[f" {room} "])
        assert _propose(clock, room, pid="other").persona_id == "other"
    assert len(clock.store.list_outreach("p")) == min(50, 2 * budget)


def test_w06_rolling_window_counts_all_statuses_without_display_pagination(clock, monkeypatch):
    now = 100_000.0
    monkeypatch.setattr("dynamics_world.services.persona_clock.time.time", lambda: now)
    clock.outreach_hourly_budget = 1
    first = _propose(clock, "a")
    clock.update_outreach_status("p", first.intent_id, "sent")
    now += 3599.99
    for i in range(55):
        _propose(clock, f"other-{i}")
    with pytest.raises(ValueError, match="外联意图已达上限"):
        _propose(clock, " a ")
    now = 103_600.0
    assert _propose(clock, "a").created_at == now
    clock.outreach_hourly_budget = 0
    assert _propose(clock, "a").target_umo == "a"


def test_w07_runtime_defaults_for_new_clock_persist_and_respect_individual_overrides(tmp_path):
    db = tmp_path / "configured-clock.db"
    config = {"timezone": "Asia/Tokyo", "quiet_hours": "23:00-07:00"}
    ts = datetime(2026, 12, 2, 22, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    for boot in range(2):
        reset_hub()
        runtime = DynamicsWorldRuntime(db_path=db, config=config)
        try:
            service = runtime.clock
            if boot == 0:
                service.transition("custom", timezone="Asia/Shanghai", quiet_hours="off")
            initial = service.get_state("p")
            assert (initial.timezone, initial.quiet_hours) == ("Asia/Tokyo", "23:00-07:00")
            state, _ = service.advance_tick("p", now=ts)
            assert state.state == "sleep"
            assert service.get_active_slot("p", now=ts)["start_label"] == "23:00"
            other, _ = service.advance_tick("custom", now=ts)
            assert (other.timezone, other.quiet_hours, other.state) == ("Asia/Shanghai", "off", "awake")
            if boot == 1:
                state, _ = service.advance_tick("p", now=ts + 3600)
                assert state.plan_date == "2026-12-03"
                runtime.config_service.update({"timezone": "UTC", "quiet_hours": "22:00-06:00"})
                custom = service.get_state("custom")
                assert (custom.timezone, custom.quiet_hours) == ("Asia/Shanghai", "off")
                assert service.get_state("new").timezone == "UTC"
        finally:
            runtime.dispose()
            reset_hub()


def test_w10_sleep_settlement_is_independent_of_heartbeat_frequency_across_saves(clock):
    start = datetime(2026, 12, 3, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    for seconds in [60, 3600]:
        pid = str(seconds)
        initial = clock.get_state(pid)
        initial.body = {"energy": 10, "satiety": 75, "hydration": 70, "settled_at": start}
        clock.store.save_clock(initial)
        for elapsed in range(seconds, 7 * 3600 + 1, seconds):
            clock.advance_tick(pid, now=start + elapsed)
            if elapsed == 6 * 3600:
                sub = SimpleNamespace(get_ecology=lambda *_a, **_kw: {"enabled": False})
                frame, _ = inspect_world(clock, sub, pid, start + elapsed)
                assert frame["satiety"] == 60
        actual = clock.get_state(pid)
        assert actual.state == "sleep"
        assert actual.body["settled_at"] == start + 7 * 3600
        assert actual.body["energy"] == pytest.approx(94)
        assert actual.body["satiety"] == pytest.approx(57.5)
        assert actual.body["hydration"] == pytest.approx(56)
        display = WorksScheduleService(clock.store, clock).get_schedule(pid)["body"]
        assert display["satiety"] == 57.5 and display["hydration"] == 56


def test_w10_elapsed_time_starting_at_zero_does_not_drop_first_interval(clock):
    state = clock.get_state("epoch")
    state.body = {"satiety": 75, "hydration": 70, "settled_at": 0}
    settle_body_and_active_slot(state, now=3600, is_quiet=True)
    assert state.body["satiety"] == 72.5
    assert state.body["hydration"] == 68
