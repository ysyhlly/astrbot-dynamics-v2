"""Tests for live daily schedule rollover, quiet-hours sleep, body settling, multi-persona tick, and manual regenerate."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from chat_dynamics.sdk import IdleTickEvent, get_hub, reset_hub
from dynamics_world.main import DynamicsWorldRuntime
from dynamics_world.models import CreativeProject

SH = ZoneInfo("Asia/Shanghai")


def _ts(y: int, m: int, d: int, hh: int, mm: int) -> float:
    return datetime(y, m, d, hh, mm, tzinfo=SH).timestamp()


def test_midnight_rollover_quiet_hours_sleep_and_history_preservation(tmp_path: Path) -> None:
    reset_hub()
    hub = get_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "rollover.db")
    try:
        pid = "wb_natsuume_anan"
        rt.store.save_project(CreativeProject(
            project_id="proj_hand", persona_id=pid, title="会抖的那只手",
            status="active", stage="revision", target_parts=4,
        ))
        clk = rt.clock.get_state(pid)
        clk.plan_date = "2026-12-01"
        clk.state = "awake"
        clk.activity_code = "resting"
        clk.activity_label = "休息"
        clk.subjective_state = "昨天中午吃完沙拉有点困。"
        clk.updated_at = _ts(2026, 12, 1, 23, 30)
        clk.body = {
            "energy": 0.72,
            "satiety": 0.45,
            "hydration": 0.55,
            "settled_at": _ts(2026, 12, 1, 23, 30),
            "reasons": [{"kind": "chores", "text": "昨天忙了一天"}],
        }
        clk.daily_plan = [
            {"id": "old_1", "date": "2026-12-01", "start": _ts(2026, 12, 1, 9, 0), "end": _ts(2026, 12, 1, 10, 30), "activity": "昨日晨间浇花"},
            {"id": "old_2", "date": "2026-12-01", "start": _ts(2026, 12, 1, 12, 0), "end": _ts(2026, 12, 1, 13, 0), "activity": "昨日午饭"},
        ]
        rt.store.save_clock(clk)

        # Core emits IdleTickEvent with persona_id="default" at 2026-12-02 01:55 +08:00
        now_night = _ts(2026, 12, 2, 1, 55)
        asyncio.run(rt.on_idle_tick(IdleTickEvent(umo="", persona_id="default", now=now_night, idle_seconds=1200.0)))

        updated = rt.clock.get_state(pid)
        assert updated.plan_date == "2026-12-02"
        assert updated.state == "sleep"
        assert updated.activity_code == "sleeping"
        assert updated.activity_label == "深夜熟睡"
        assert updated.location == "小屋卧室"
        assert updated.outfit == "睡衣"
        assert "熟睡" in updated.subjective_state and "昨天中午" not in updated.subjective_state
        # Energy recovered during ~2.4h of sleep (> 72.0); reasons clean list[str]
        assert float(updated.body["energy"]) > 75.0
        assert all(isinstance(r, str) for r in updated.body["reasons"])
        # Active creative project incorporated into fresh 2026-12-02 daily_plan
        assert any("会抖的那只手" in s["activity"] for s in updated.daily_plan)
        assert len(updated.timeline_keyframes) >= 1

        # Historical 2026-12-01 schedule is preserved in agenda & available_dates!
        sched = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/schedule", query={"persona_id": pid}))["data"]
        assert sched["plan_date"] == "2026-12-02"
        assert "2026-12-02" in sched["available_dates"] and "2026-12-01" in sched["available_dates"]
        sched_old = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/schedule", query={"persona_id": pid, "date": "2026-12-01"}))["data"]
        assert any(item["activity"] == "昨日晨间浇花" for item in sched_old["daily_plan"])

        # Daytime slot execution (10:45 writing slot, then 12:20 lunch slot)
        rt.clock.advance_tick(pid, now=_ts(2026, 12, 2, 10, 45), idle_seconds=0.0, weather_label="晴")
        day_clk = rt.clock.get_state(pid)
        assert day_clk.state == "awake"
        assert day_clk.outfit != "睡衣"
        assert "会抖的那只手" in day_clk.activity_label
        sat_before_lunch = float(day_clk.body["satiety"])

        rt.clock.advance_tick(pid, now=_ts(2026, 12, 2, 12, 20), idle_seconds=0.0, weather_label="晴")
        lunch_clk = rt.clock.get_state(pid)
        assert lunch_clk.activity_code == "eating"
        assert float(lunch_clk.body["satiety"]) > sat_before_lunch
    finally:
        rt.dispose()
        reset_hub()


def test_startup_catchup_heartbeat_and_manual_regenerate(tmp_path: Path) -> None:
    db_file = tmp_path / "catchup.db"
    reset_hub()
    rt0 = DynamicsWorldRuntime(db_path=db_file)
    pid = "wb_natsuume_anan"
    clk = rt0.clock.get_state(pid)
    clk.plan_date = "2020-01-01"
    clk.daily_plan = [{"id": "legacy_1", "date": "2020-01-01", "start": _ts(2020, 1, 1, 9, 0), "end": _ts(2020, 1, 1, 10, 0), "activity": "旧日程"}]
    rt0.store.save_clock(clk)
    rt0.dispose()

    # Re-opening DB + startup initialize() triggers immediate catch-up rolling 2020-01-01 -> today
    reset_hub()
    hub = get_hub()
    rt = DynamicsWorldRuntime(db_path=db_file)
    try:
        rt.catch_up_all_personas()
        reloaded = rt.clock.get_state(pid)
        assert reloaded.plan_date != "2020-01-01"
        assert len(reloaded.daily_plan) >= 8
        assert any(a.get("id") == "legacy_1" for a in reloaded.agenda)

        # Manual regenerate (deterministic)
        res_det = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/schedule",
            body={"persona_id": pid, "action": "regenerate", "use_llm": False},
        ))["data"]
        assert res_det["plan_date"] == reloaded.plan_date and len(res_det["daily_plan"]) >= 8

        # Manual regenerate with mocked LLM enrichment via real SDK LLMGateway backend
        async def _fake_chat(*_a, **_kw) -> str:
            return (
                '{"items": ['
                '{"start": "00:00", "end": "08:00", "activity": "夜间熟睡"},'
                '{"start": "08:00", "end": "09:30", "activity": "窗边喝红茶听雨"},'
                '{"start": "09:30", "end": "12:00", "activity": "精修小说手稿"},'
                '{"start": "12:00", "end": "13:30", "activity": "享用自制南瓜汤"},'
                '{"start": "14:00", "end": "18:00", "activity": "花圃修枝与午后读书"}'
                ']}'
            )

        hub.llm.bind_chat(_fake_chat)
        res_llm = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/schedule",
            body={"persona_id": pid, "action": "regenerate", "use_llm": True},
        ))["data"]
        assert res_llm["llm_enriched"] is True
        assert any(s["activity"] == "精修小说手稿" for s in res_llm["daily_plan"])

        # Heartbeat start & clean cancel inside event loop
        async def _check_heartbeat() -> None:
            assert rt.start_heartbeat(interval_seconds=60.0) is True
            assert rt._heartbeat_task is not None and not rt._heartbeat_task.done()
            rt.stop_heartbeat()
            await asyncio.sleep(0)
            assert rt._heartbeat_task is None

        asyncio.run(_check_heartbeat())
    finally:
        rt.dispose()
        reset_hub()
