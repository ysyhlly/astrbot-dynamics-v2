"""M4 action-registry tests: risk tiers, daily budget, executors and AutonomyService act flow."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from chat_dynamics.services import autonomy_actions
from chat_dynamics.services.autonomy_decision import parse_decision
from chat_dynamics.services.autonomy_service import AutonomyService
from chat_dynamics.store import CoreSessionStore
from chat_dynamics.store.autonomy_store import AutonomyRepository


def _svc(tmp_path: Any, tuning: dict[str, Any] | None = None) -> SimpleNamespace:
    store = CoreSessionStore(tmp_path / "core.db")
    store.init()
    return SimpleNamespace(scheduler=SimpleNamespace(store=store), tuning=tuning or {}, store=store)


def _act_cycle(repo: AutonomyRepository, cid: str, now: float) -> None:
    repo.insert_cycle(cycle_id=cid, persona_id="anan", started_at=now, mode="shadow")
    repo.finish_cycle(cid, action="act", created_at=now)


def test_action_catalog_risk_tiers_and_daily_budget(tmp_path: Any) -> None:
    svc = _svc(tmp_path, {"autonomy_actions_enabled": True, "autonomy_actions_write_enabled": False,
                           "autonomy_actions_daily_limit": 2})
    now = 90_000.0
    names = [a["name"] for a in autonomy_actions.action_catalog(svc, "anan", now)]
    assert names == ["read_horizons", "wiki_search"]
    svc.tuning["autonomy_actions_write_enabled"] = True
    assert "take_snapshot" in [a["name"] for a in autonomy_actions.action_catalog(svc, "anan", now)]

    repo = AutonomyRepository(svc.store)
    _act_cycle(repo, "c1", now - 100.0)
    _act_cycle(repo, "c2", now - 50.0)
    assert autonomy_actions.action_catalog(svc, "anan", now) == []
    svc.tuning["autonomy_actions_daily_limit"] = 5
    assert autonomy_actions.action_catalog(svc, "anan", now)
    svc.tuning["autonomy_actions_enabled"] = False
    assert autonomy_actions.action_catalog(svc, "anan", now) == []


def test_execute_action_routes_and_write_gate(tmp_path: Any) -> None:
    async def run() -> None:
        calls: list[tuple[str, str, dict]] = []

        async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((method, path, kwargs))
            if path == "/api/dynamics/wiki/sources":
                return {"ok": True, "items": [{"game_id": "abc", "name": "示例游戏", "aliases_text": "样例"}]}
            if path == "/api/dynamics/wiki/search":
                return {"ok": True, "hits": [{"title": "潮汐机制"}]}
            return {"ok": True, "data": {"status": "ok"}}

        svc = _svc(tmp_path, {"autonomy_actions_enabled": True, "autonomy_actions_write_enabled": False,
                               "autonomy_actions_daily_limit": 3})
        svc._call = fake_call
        now = 91_000.0
        res = await autonomy_actions.execute_action(svc, "read_horizons", "anan", now=now)
        assert res["ok"] is True and res["name"] == "read_horizons"
        assert calls[-1][1] == autonomy_actions.WORLD_HORIZONS_NOTES_PATH
        assert calls[-1][2]["body"]["action"] == "read_now"

        missing = await autonomy_actions.execute_action(svc, "wiki_search", "anan", now=now)
        assert missing["ok"] is False and missing["reason"] == "query_required"
        wiki = await autonomy_actions.execute_action(svc, "wiki_search", "anan", now=now, query="示例游戏|潮汐")
        assert wiki["ok"] is True and wiki["count"] == 1
        assert calls[-1][1] == autonomy_actions.GAME_WIKI_SEARCH_PATH
        assert calls[-1][2]["query"] == {"q": "潮汐", "game": "abc", "limit": 5}
        assert (await autonomy_actions.execute_action(svc,"wiki_search","anan",now=now,query="未知|潮汐"))["ok"] is False

        blocked = await autonomy_actions.execute_action(svc, "take_snapshot", "anan", now=now)
        assert blocked["ok"] is False and blocked["reason"] == "write_actions_disabled"
        svc.tuning["autonomy_actions_write_enabled"] = True
        snap = await autonomy_actions.execute_action(svc, "take_snapshot", "anan", now=now, query="窗外的雨")
        assert snap["ok"] is True and snap["name"] == "take_snapshot"
        assert calls[-1][1] == autonomy_actions.WORLD_SNAPSHOT_PATH
        assert calls[-1][2]["body"]["shot_hint"] == "窗外的雨"
        reflection = await autonomy_actions.execute_action(svc, "reflect", "anan", now=now)
        assert reflection["ok"] is True and reflection["name"] == "reflect"
        assert calls[-1][1] == autonomy_actions.MEMORY_GROWTH_REFLECT_PATH

        repo = AutonomyRepository(svc.store)
        for i in range(3):
            _act_cycle(repo, f"a{i}", now - 10.0)
        exhausted = await autonomy_actions.execute_action(svc, "read_horizons", "anan", now=now)
        assert exhausted["ok"] is False and exhausted["reason"] == "action_budget_exhausted"

    asyncio.run(run())


def test_parse_decision_act_requires_known_action_name() -> None:
    raw = json.dumps({"action": "act", "action_name": "read_horizons", "reason": "读点东西"})
    got = parse_decision(raw, allowed_group_ids={}, intent_ids=set(), action_names={"read_horizons"})
    assert got is not None and got["action"] == "act" and got["action_name"] == "read_horizons"
    assert parse_decision(raw, allowed_group_ids={}, intent_ids=set(), action_names={"take_snapshot"}) is None


def test_cycle_act_executes_registered_action(tmp_path: Any) -> None:
    async def run() -> None:
        svc_obj = _svc(tmp_path, {"autonomy_mode": "live", "autonomy_actions_enabled": True,
                                  "autonomy_actions_daily_limit": 3, "autonomy_actions_write_enabled": False})
        store = svc_obj.store
        svc_obj.store = store
        now = 92_000.0
        store.upsert_session("qq:group:1", group_id="1", persona_id="anan", vibe_mode="chill_fade",
                             cooldown_until=0.0, last_activity=now - 3600.0, turn_count=5, reply_count=2, state={})

        class Cfg:
            decision_provider = ""
            reply_provider = ""

            def is_scope_enabled(self, gid: str, *, is_private: bool = False) -> bool:
                return True

        class Sched:
            runtime_tuning = svc_obj.tuning
            config = Cfg()
            _sessions: dict = {}
            _outreach_timestamps: dict = {}

            def __init__(self, st) -> None:
                self.store = st

            def is_shadow_mode_for(self, gid: str) -> bool:
                return False

            def resolve_reply_provider_id(self, *, is_private: bool = False) -> str:
                return ""

            async def send_proactive_outreach(self, **kwargs: Any) -> dict:
                raise AssertionError("act must not send")

        sched = Sched(store)
        service = AutonomyService(sched, handle=None)
        calls: list[tuple[str, str, dict]] = []

        async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((method, path, kwargs))
            if path.endswith("/world/autonomy/state"):
                return {"ok": True, "data": {
                    "autonomy": {"boredom": 60.0, "social_drive": 60.0, "curiosity": 60.0, "focus": 40.0},
                    "clock": {"state": "awake", "activity_code": "resting", "quiet_now": False,
                              "timezone": "UTC", "energy": 70.0, "activity_label": "发呆", "mood": "平静"},
                }}
            if path.endswith("/world/autonomy/intents") or path.endswith("/world/autonomy/threads"):
                return {"ok": True, "data": {"items": []}}
            if "memory/autonomy/candidates" in path:
                return {"items": []}
            if path.endswith("/horizons/notes"):
                return {"ok": True, "data": {"status": "ok", "note_id": "n1"}}
            return {"ok": True, "data": {}}

        async def fake_llm(**kwargs: Any) -> str:
            return json.dumps({"action": "act", "action_name": "read_horizons", "reason": "想读点新东西"}, ensure_ascii=False)

        service._call = fake_call  # type: ignore[method-assign]
        service._call_llm = fake_llm  # type: ignore[method-assign]
        await service.step(force=True, only_persona="anan", now=now)
        cycles = service.repo.list_cycles("anan")["items"]
        assert len(cycles) == 1 and cycles[0]["action"] == "act"
        assert cycles[0]["reason"] == "act:read_horizons"
        assert cycles[0]["decision"]["action_result"]["ok"] is True
        assert any(c[1].endswith("/horizons/notes") for c in calls)
        reads_before = len([c for c in calls if c[1].endswith("/horizons/notes")])

        sched.runtime_tuning["autonomy_mode"] = "shadow"
        await service.step(force=True, only_persona="anan", now=now + 1.0)
        latest = service.repo.list_cycles("anan")["items"][0]
        assert latest["action"] == "act" and latest["reason"] == "shadow_candidate"
        assert latest["decision"]["shadow"] is True
        assert len([c for c in calls if c[1].endswith("/horizons/notes")]) == reads_before

    asyncio.run(run())


def test_project_and_plan_actions(tmp_path: Any) -> None:
    async def run() -> None:
        calls: list[tuple[str, str, dict]] = []

        async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((method, path, kwargs))
            if path == autonomy_actions.WORLD_PROJECTS_PATH and method == "GET":
                return {"ok": True, "data": {"items": [{"project_id": "proj-1", "status": "active", "title": "海边故事"}]}}
            if path == autonomy_actions.WORLD_PROJECTS_PATH:
                return {"ok": True, "data": {"project_id": "proj-1", "title": "海边故事"}}
            if path == autonomy_actions.WORLD_STATE_PATH:
                return {"ok": True, "data": {"clock": {"timezone": "UTC"}}}
            if path == autonomy_actions.WORLD_SCHEDULE_PATH:
                return {"ok": True, "data": {"schedule_count": 1}}
            return {"ok": True, "data": {}}

        svc = _svc(tmp_path, {"autonomy_actions_enabled": True, "autonomy_actions_write_enabled": True,
                               "autonomy_actions_daily_limit": 5})
        svc._call = fake_call
        now = 93_000.0
        assert (await autonomy_actions.execute_action(svc, "continue_project", "anan", now=now))["reason"] == "query_required"
        cont = await autonomy_actions.execute_action(svc, "continue_project", "anan", now=now, query="她推开了门。")
        assert cont["ok"] is True
        assert calls[-1][1] == autonomy_actions.WORLD_PROJECTS_PATH
        assert calls[-1][2]["body"]["action"] == "write" and calls[-1][2]["body"]["project_id"] == "proj-1"
        assert calls[-1][2]["body"]["text"] == "她推开了门。"

        plan = await autonomy_actions.execute_action(svc, "plan_tomorrow", "anan", now=now, query="整理书架")
        assert plan["ok"] is True
        assert calls[-1][1] == autonomy_actions.WORLD_SCHEDULE_PATH
        item = calls[-1][2]["body"]["item"]
        assert item["activity"] == "整理书架" and len(item["date"]) == 10 and item["start_label"] == "10:00"

        # With no active project, continue_project fails cleanly instead of writing elsewhere.
        async def empty_projects(method: str, path: str, **kwargs: Any) -> Any:
            return {"ok": True, "data": {"items": []}}

        svc._call = empty_projects
        missing = await autonomy_actions.execute_action(svc, "continue_project", "anan", now=now, query="继续写")
        assert missing["ok"] is False and missing["reason"] == "no_active_project"

    asyncio.run(run())
