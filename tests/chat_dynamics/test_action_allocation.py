import asyncio
from types import SimpleNamespace

from test_agency import NEW, PID, REV, UMO, WRITE, Agency

from chat_dynamics.services.autonomy_actions import action_budget_left, action_catalog, growth_budget_left
from chat_dynamics.services.autonomy_choices import reserve_for_growth
from chat_dynamics.services.autonomy_group_profile import score_group
from chat_dynamics.store.group_activity import note_input, speakers


def test_growth_chain_preserves_one_slot_and_total(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            s.sched.runtime_tuning.update(autonomy_actions_daily_limit=3)
            assert growth_budget_left(s.svc, PID, s.now) == 2
            r = await s.drive({**NEW, "again": True}, {**WRITE, "again": True}, REV)
            assert r["reason"] == "grow:write" and s.queue == [REV]
            assert growth_budget_left(s.svc, PID, s.now) == 0
            assert action_budget_left(s.svc, PID, s.now) == 1
            assert not reserve_for_growth(s.svc, PID, s.now, 1)
            assert {a["name"] for a in action_catalog(s.svc, PID, s.now)} == {"read_horizons", "wiki_search"}
            s.svc.repo.insert_cycle(cycle_id="read", persona_id=PID, started_at=s.now, mode="live", trigger="scheduled")
            s.svc.repo.finish_cycle("read", action="act", decision_json={"action_name": "wiki_search"})
            assert action_budget_left(s.svc, PID, s.now) == 0
            assert not action_catalog(s.svc, PID, s.now)
            assert growth_budget_left(s.svc, PID, s.now + 86401) == 2
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_count_incomplete_and_preserve_read_or_growth_in_either_order(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            s.sched.runtime_tuning.update(autonomy_actions_daily_limit=3)
            s.svc.repo.insert_cycle(cycle_id="read", persona_id=PID, started_at=s.now, mode="live")
            s.svc.repo.finish_cycle("read", action="pursue")
            assert growth_budget_left(s.svc, PID, s.now) == 2
            s.svc.repo.insert_cycle(cycle_id="step", persona_id=PID, started_at=s.now, mode="live", trigger="growth")
            s.svc.repo.finish_cycle("step", action="stay", reason="action_incomplete")
            assert growth_budget_left(s.svc, PID, s.now) == 1
            assert action_budget_left(s.svc, PID, s.now) == 1
            assert growth_budget_left(s.svc, "other", s.now) == 2
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_speakers_are_a_small_room_scoped_bonus_only(tmp_path):
    async def run():
        s = Agency(tmp_path)
        try:
            room = SimpleNamespace(is_private=False, group_id="101", umo=UMO, persona_id=PID, bot_id="bot")
            s.sched.runtime_tuning["peer_bot_ids"] = ["peer"]
            for i, uid in enumerate(("a", "b", "b", "peer", "bot", "system")):
                note_input(s.sched, room, uid, f"m{i}", s.now-700)
            assert speakers(s.sched, UMO, PID, s.now) == 2
            assert speakers(s.sched, UMO, "another", s.now) == 0
            assert speakers(s.sched, UMO, PID, s.now + 3500) == 0
            base = {"turn_count": 10}
            assert score_group(base, now=s.now) == 1
            assert score_group({**base, "speakers_60m": 2}, now=s.now) == 1.05
            assert score_group({**base, "speakers_60m": 2, "last_outcome": "negative",
                                "last_outcome_at": s.now-120}, now=s.now) < 1
        finally:
            await s.close()
    asyncio.run(run())
