"""Cross-day replay of editor and autonomy reservations against generated World plans."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from chat_dynamics.sdk import get_hub, reset_hub
from chat_dynamics.services.autonomy_actions import execute_action
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.event_helpers import sync_scene_with_clock
from dynamics_world.services.life_options import inspect_world
from dynamics_world.services.schedule_rollover import enrich_daily_plan_with_llm

PID = "writer"
TODAY = "2026-12-02"
TOMORROW = "2026-12-03"
FIELDS = ("place_id", "is_outing", "location", "activity_code", "mood")
POI = {"id": "cafe-1", "name": "蓝杯咖啡", "kind": "cafe"}


def at(day, h, m=0):
    return datetime(2026, 12, day, h, m, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


@pytest.fixture
def rt():
    reset_hub()
    runtime = DynamicsWorldRuntime(db_path=":memory:")
    try:
        yield runtime
    finally:
        runtime.dispose()
        reset_hub()


def save(**item):
    return asyncio.run(get_hub().panel.dispatch(
        "POST", "/api/dynamics/world/schedule",
        body={"persona_id": PID, "action": "upsert", "item": item},
    ))["data"]


def day(rt, date):
    return rt.works_schedule.get_schedule(PID, date=date, now=at(3, 10, 5))


def assert_unique(slots):
    assert len({s["id"] for s in slots}) == len(slots)
    assert all(s["end"] > s["start"] for s in slots)
    assert all(a["end"] <= b["start"] for a, b in zip(slots, slots[1:], strict=False))


def llm_plan():
    return [
        {"start": "00:00", "end": "08:00", "activity": "夜间熟睡"},
        {"start": "08:00", "end": "12:00", "activity": "窗边阅读"},
        {"start": "12:00", "end": "15:00", "activity": "准备午饭"},
        {"start": "15:00", "end": "19:00", "activity": "公园散步"},
    ]


def enrich(rt, now, items=None, callback=None):
    async def fake_chat(*args, **kwargs):
        if callback:
            callback()
        return json.dumps({"items": items or llm_plan()})

    handle = SimpleNamespace(llm=SimpleNamespace(chat=fake_chat))
    return asyncio.run(enrich_daily_plan_with_llm(handle, rt.clock, PID, now=now))


def test_w08_core_tomorrow_executes_through_rollover_regenerate_and_llm(rt):
    now = at(2, 20)
    rt.clock.advance_tick(PID, now=now)
    previous = rt.clock.get_state(PID).daily_plan

    async def call(method, path, *, params=None, body=None):
        return await get_hub().panel.dispatch(method, path, query=params, body=body)

    service = SimpleNamespace(
        tuning={"autonomy_actions_enabled": True, "autonomy_actions_write_enabled": True,
                "autonomy_actions_daily_limit": 2},
        scheduler=SimpleNamespace(store=SimpleNamespace(fetchone=lambda *_: {"c": 0})),
        _call=call,
    )
    result = asyncio.run(execute_action(service, "plan_tomorrow", PID, now=now, query="整理书架"))
    assert result["ok"]
    reservation = day(rt, TOMORROW)["daily_plan"][0]
    assert reservation["start"] == at(3, 10) and reservation["end"] == at(3, 10, 30)
    assert rt.clock.get_state(PID).daily_plan == previous
    save(date=TOMORROW, start_label="10:45", end_label="11:05", activity="手工修书")
    for mode in ("rollover", "regenerate", "llm"):
        if mode == "regenerate":
            rt.clock.regenerate_today_plan(PID, now=at(3, 10, 5))
        if mode == "llm":
            assert enrich(rt, at(3, 10, 5))
        st, _ = rt.clock.advance_tick(PID, now=at(3, 10, 5))
        assert st.activity_label == "整理书架"
        assert rt.clock.get_active_slot(PID, now=at(3, 10, 5))["id"] == reservation["id"]
        assert rt.clock.get_active_slot(PID, now=at(3, 10, 55))["activity"] == "手工修书"
        assert_unique(st.daily_plan)
        effective = day(rt, TOMORROW)
        assert effective["daily_plan"] == effective["agenda"]
    assert rt.clock.get_active_slot(PID, now=at(3, 10, 30))["activity"] == "窗边阅读"
    assert rt.clock.get_active_slot(PID, now=at(3, 11, 5))["activity"] == "窗边阅读"
    rt.clock.advance_tick(PID, now=at(4, 11))
    assert day(rt, TOMORROW)["daily_plan"] == effective["daily_plan"]
    assert len(day(rt, TODAY)["daily_plan"]) == len(previous)


def test_w08_reservations_before_first_heartbeat_and_legacy_items(rt):
    save(date=TOMORROW, start_label="10:00", end_label="10:30", activity="整理书架")
    st = rt.clock.get_state(PID)
    st.agenda.extend([
        {"id": "plan_abcdef012345", "date": TOMORROW, "activity": "以前的预约", "fact_kind": "plan",
         "start": at(3, 11), "end": at(3, 11, 10)},
        {"id": "plan_20261203_05", "date": TOMORROW, "activity": "锁定的约见", "fact_kind": "plan",
         "locked": True, "start": at(3, 12), "end": at(3, 13)},
        {"id": "plan_20261203_08", "date": TOMORROW, "activity": "约见", "fact_kind": "plan",
         "invitation_id": "invite", "start": at(3, 16), "end": at(3, 17)},
    ])
    rt.store.save_clock(st)
    st, _ = rt.clock.advance_tick(PID, now=at(3, 10, 5))
    assert st.activity_label == "整理书架"
    assert {"以前的预约", "锁定的约见", "约见", "夜间熟睡"} <= {s["activity"] for s in st.daily_plan}
    assert_unique(st.daily_plan)


def test_w09_only_final_generated_version_is_in_the_effective_history(rt):
    now = at(2, 9)
    initial, _ = rt.clock.advance_tick(PID, now=now)
    assert len(initial.daily_plan) == 13
    save(date="2026-12-04", start_label="10:00", end_label="10:30", activity="另一天")
    assert enrich(rt, now)
    assert len(day(rt, TODAY)["agenda"]) == 4
    rt.clock.advance_tick(PID, now=at(3, 10))
    old = day(rt, TODAY)
    assert [x["activity"] for x in old["daily_plan"]] == [row["activity"] for row in llm_plan()]
    assert old["agenda"] == old["daily_plan"]
    assert_unique(old["daily_plan"])
    assert day(rt, "2026-12-04")["daily_plan"][0]["activity"] == "另一天"
    reloaded = rt.clock.get_state(PID)
    assert reloaded.plan_versions[-1]["items"] == initial.daily_plan
    assert "plan_versions" not in reloaded.to_dict()


def test_w09_invalid_or_late_replacement_does_not_overwrite_an_edit_or_new_day(rt):
    now = at(2, 9)
    st, _ = rt.clock.advance_tick(PID, now=now)
    bad = llm_plan()
    bad[1]["start"] = "07:00"
    assert not enrich(rt, now, items=bad)
    assert rt.clock.get_state(PID).agenda == st.agenda

    def edit():
        rt.works_schedule.mutate_schedule(PID, action="upsert", item={
            "date": TODAY, "start_label": "09:30", "end_label": "09:45", "activity": "新增约见",
        })

    assert not enrich(rt, now, callback=edit)
    assert rt.clock.get_active_slot(PID, now=at(2, 9, 35))["activity"] == "新增约见"
    rt.clock.advance_tick(PID, now=at(3, 9))
    assert not enrich(rt, now)
    assert rt.clock.get_state(PID).plan_date == TOMORROW


def test_p07_edit_time_only_preserves_actual_outing_and_reinfers_only_after_content_change(rt):
    state, _ = rt.clock.advance_tick(PID, now=at(2, 9), nearby_pois=[POI])
    outing = next(s for s in state.daily_plan if s.get("place_id") == POI["id"])
    entry = next(s for s in day(rt, TODAY)["daily_plan"] if s["id"] == outing["id"])
    assert all(entry.get(k) == outing[k] for k in FIELDS)
    # Exactly the editable fields sent by the schedule drawer; metadata stays server-owned.
    save(id=entry["id"], date=TODAY, start_label="15:35", end_label=entry["end_label"],
         activity=entry["activity"], fact_kind=entry["fact_kind"])
    saved = day(rt, TODAY)
    assert_unique(saved["daily_plan"])
    for source in (saved["daily_plan"], saved["agenda"]):
        slot = next(x for x in source if x["id"] == entry["id"])
        assert all(slot[k] == outing[k] for k in FIELDS)
        assert slot["start"] == at(2, 15, 35)
    state, _ = rt.clock.advance_tick(PID, now=at(2, 15, 36))
    assert (state.location, state.activity_code, state.mood) == ("蓝杯咖啡", "walking", "轻快")
    scenes = Mock()
    sync_scene_with_clock(scenes, rt.geo_weather, PID, state, now=at(2, 15, 36))
    assert scenes.sync_with_clock_slot.call_args.kwargs["place_id"] == POI["id"]
    assert scenes.sync_with_clock_slot.call_args.kwargs["is_outing"] is True
    rt.clock.regenerate_today_plan(PID, now=at(2, 15, 36))
    assert rt.clock.get_active_slot(PID, now=at(2, 15, 36))["place_id"] == POI["id"]
    save(id=entry["id"], activity="在书房阅读", place_id="untrusted", is_outing=True)
    changed = rt.clock.get_active_slot(PID, now=at(2, 15, 36))
    assert [changed[k] for k in FIELDS] == ["home", False, "书房", "reading", "沉静"]


def test_p07_partial_and_historical_time_edits_keep_only_original_slot_metadata(rt):
    state, _ = rt.clock.advance_tick(PID, now=at(2, 9), nearby_pois=[POI])
    old = next(s for s in state.daily_plan if s.get("is_outing"))
    active, _ = rt.clock.advance_tick(PID, now=at(3, 9))
    save(id=old["id"], start_label="15:55")
    reread = next(s for s in day(rt, TODAY)["daily_plan"] if s["id"] == old["id"])
    assert reread["start"] == at(2, 15, 55) and reread["end"] == old["end"]
    assert all(reread[k] == old[k] for k in FIELDS)
    assert rt.clock.get_state(PID).daily_plan == active.daily_plan


def test_w08_legacy_agenda_only_plan_is_not_mistaken_for_a_fully_generated_day(rt):
    state = rt.clock.get_state(PID)
    state.plan_date = TOMORROW
    state.daily_plan = [{
        "id": "plan_fa123456789a", "activity": "整理书架", "fact_kind": "plan", "date": TOMORROW,
        "start": at(3, 10), "end": at(3, 10, 30),
    }]
    state.agenda = list(state.daily_plan)
    state.body = {"energy": 20, "settled_at": at(3, 10, 5)}
    rt.store.save_clock(state)
    state, _ = rt.clock.advance_tick(PID, now=at(3, 10, 5))
    assert state.activity_label == "整理书架"
    assert len(state.daily_plan) > 1
    _, options = inspect_world(rt.clock, rt.subsystems, PID, at(3, 10, 5))
    assert "life_pause" not in options


def test_w08_conflicting_reservation_cannot_displace_an_existing_one(rt):
    rt.clock.advance_tick(PID, now=at(2, 9))
    save(date=TOMORROW, activity="预约甲", start_label="10:00", end_label="11:00")
    before = rt.clock.get_state(PID)
    with pytest.raises(ValueError, match="预约重叠"):
        save(date=TOMORROW, activity="预约乙", start_label="09:30", end_label="10:01")
    assert rt.clock.get_state(PID) == before
    save(date=TOMORROW, activity="预约丙", start_label="11:00", end_label="11:20")
    st, _ = rt.clock.advance_tick(PID, now=at(3, 11))
    assert_unique(st.daily_plan)
    assert st.activity_label == "预约丙"


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_w09_previous_mixed_agenda_is_read_without_losing_stored_versions(rt, change):
    start = at(2, 9)
    initial, _ = rt.clock.advance_tick(PID, now=start)
    assert enrich(rt, start)
    model = rt.clock.get_state(PID)
    current, _ = rt.clock.advance_tick(PID, now=at(3, 9))
    # Rebuild the pre-fix representation. Old archives had only generated IDs, no plan_source.
    legacy = [dict(s) for s in initial.daily_plan + model.daily_plan]
    for s in legacy:
        s.pop("plan_source", None)
    manual = {"id": "plan_abcdef123456", "activity": "补充预约", "fact_kind": "plan",
              "date": TODAY, "start": at(2, 20), "end": at(2, 21)}
    current.agenda = [*legacy, manual, *current.daily_plan]
    current.plan_versions = []
    rt.store.save_clock(current)
    history = day(rt, TODAY)
    assert [s["activity"] for s in history["daily_plan"]] == [s["activity"] for s in model.daily_plan] + ["补充预约"]
    assert history["agenda"] == history["daily_plan"]
    assert rt.clock.get_state(PID).agenda == current.agenda
    if change == "edit":
        save(id=model.daily_plan[1]["id"], start_label="08:15")
    else:
        rt.works_schedule.mutate_schedule(PID, action="delete", item={"id": model.daily_plan[1]["id"]})
    changed = day(rt, TODAY)
    assert changed["daily_plan"] == changed["agenda"]
    if change == "edit":
        assert len(changed["daily_plan"]) == 5 and changed["daily_plan"][1]["start_label"] == "08:15"
    else:
        assert len(changed["daily_plan"]) == 4 and all(s["activity"] != "窗边阅读" for s in changed["daily_plan"])
    assert_unique(changed["daily_plan"])
    assert len(rt.clock.get_state(PID).plan_versions[-1]["items"]) == 13


def test_w09_repeated_llm_replacement_and_regeneration_keep_other_days_and_only_one_current_version(rt):
    now = at(2, 8)
    rt.clock.advance_tick(PID, now=now)
    assert enrich(rt, now)
    revised = llm_plan()
    revised[1]["activity"] = "午前写作"
    assert enrich(rt, now, revised)
    assert len(day(rt, TODAY)["agenda"]) == 4
    assert rt.clock.get_active_slot(PID, now=at(2, 10))["activity"] == "午前写作"
    reset = rt.clock.regenerate_today_plan(PID, now=now)
    assert len(reset.daily_plan) == len(day(rt, TODAY)["agenda"]) == 13
    assert len(reset.plan_versions) == 3
    assert all("_llm_" not in slot["id"] for slot in reset.agenda)


def test_p07_move_edited_outing_to_tomorrow_and_change_to_different_cached_poi(rt):
    st, _ = rt.clock.advance_tick(PID, now=at(2, 9), nearby_pois=[POI])
    orig = next(s for s in st.daily_plan if s.get("is_outing"))
    slot = next(s for s in day(rt, TODAY)["daily_plan"] if s["id"] == orig["id"])
    save(**{**slot, "date": TOMORROW, "start_label": "15:25"})
    assert orig["id"] not in {s["id"] for s in day(rt, TODAY)["daily_plan"]}
    rt.clock.regenerate_today_plan(PID, now=at(2, 10))
    assert day(rt, TOMORROW)["daily_plan"][0]["id"] == orig["id"]
    st, _ = rt.clock.advance_tick(PID, now=at(3, 15, 30))
    assert_unique(st.daily_plan)
    assert st.location == POI["name"] and st.activity_code == "walking"
    rt.works_schedule.mutate_schedule(
        PID, action="upsert", item={"id": orig["id"], "activity": "去望江书店看书"},
        nearby_pois=[{"id": "shop", "name": "望江书店"}, POI],
    )
    updated = rt.clock.get_active_slot(PID, now=at(3, 15, 30))
    assert updated["place_id"] == "shop" and updated["location"] == "望江书店"
    assert updated["is_outing"] and updated["activity_code"] == "walking"


def test_w08_reconcile_unapplied_reservation_after_upgrade_does_not_redraw_other_slots(rt):
    before, _ = rt.clock.advance_tick(PID, now=at(2, 9), nearby_pois=[POI])
    for slot in [*before.daily_plan, *before.agenda]:
        slot.pop("plan_source", None)
    before.agenda.append({
        "id": "plan_ab0123456789", "date": TODAY, "activity": "旧版插入的预约",
        "start": at(2, 10), "end": at(2, 10, 30), "fact_kind": "plan",
    })
    rt.store.save_clock(before)
    after, _, rolled = rt.clock.advance_tick_detailed(PID, now=at(2, 10, 5))
    assert not rolled
    assert after.activity_label == "旧版插入的预约"
    assert_unique(after.daily_plan)
    assert rt.clock.get_active_slot(PID, now=at(2, 16))["place_id"] == POI["id"]
    assert day(rt, TODAY)["daily_plan"] == day(rt, TODAY)["agenda"]
    repeat, _, rolled = rt.clock.advance_tick_detailed(PID, now=at(2, 10, 6))
    assert not rolled and repeat.revision == after.revision and repeat.daily_plan == after.daily_plan
