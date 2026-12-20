"""Exercise the final compound paths without sending QQ or contacting external services."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from test_autonomy_growth import METHOD, NEW, NEXT, OTHER, PID, REV, UMO, WRITE, Trial

from chat_dynamics.services import autonomy_actions as actions
from chat_dynamics.services import group_interaction, growth_planning
from chat_dynamics.services.growth_context import frame
from chat_dynamics.services.growth_review import REVIEW


def test_empty_room_does_not_starve_another_and_no_scope_can_see_both(tmp_path: Path) -> None:
    async def run():
        s = Trial(tmp_path)
        try:
            s.sched.runtime_tuning["autonomy_groups"] = ["101", "102"]
            # 102 is most recent, but has no material. Its first turn should become a personal one.
            first = await s.step({"choice": "leave"})
            assert first["umo"] == "" and first["state"]["sampled_umo"] == OTHER
            assert "施工" not in s.prompts[-1][1]
            second = await s.step(NEW)
            assert second["umo"] == UMO and "施工" in s.prompts[-1][1]
            s.from_room("烘焙比赛有十种糖霜", umo=OTHER)
            third = await s.step({"choice":"leave"})
            assert third["umo"] == OTHER and "糖霜" in s.prompts[-1][1]
            assert "施工" not in s.prompts[-1][1] and NEW["motive"] not in s.prompts[-1][1]
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_older_observation_and_saturated_goal_do_not_require_loss_of_provenance(tmp_path: Path) -> None:
    async def run():
        s = Trial(tmp_path)
        try:
            for i in range(60):
                s.from_room(f"今天在花园画了第 {i} 张花瓣草图", uid=f"artist_{i}")
            current = await frame(s.svc, PID, UMO)
            ctx = growth_planning.prepare(current, {}, s.now, lane=UMO, lessons=[])
            assert len([v for v in ctx["sources"].values() if v.get("encounter")]) == 1
            assert len(ctx["sources"]) <= 6
            created = await s.drive(NEW)
            assert created["action"] == "grow"
            current = await frame(s.svc, PID, UMO)
            fixed = current["goals"][0]
            actual = s.mem.store.fetchall("SELECT * FROM evidence WHERE umo=? ORDER BY id ASC LIMIT 48", (UMO,))
            from chat_dynamics.sdk.growth import stamp
            fixed["refs"] = ["msg:{}:{}".format(r["id"], stamp(PID, UMO, r["id"], r["sender_id"],
                              r["message_id"], r["text"])) for r in actual]
            oldest = growth_planning.prepare(current, {}, s.now + 7200, lane=UMO, lessons=[])
            assert oldest["goals"]["g1"]["thread_id"] == fixed["thread_id"]
            assert set(oldest["refs"]) == set(fixed["refs"])
            assert all(row["ref"] in fixed["refs"] for row in oldest["sources"].values())
        finally:
            await s.close()
    asyncio.run(run())


def test_wiki_receipt_flows_into_next_choice_and_reading_stays_attributed(tmp_path: Path) -> None:
    async def run():
        s = Trial(tmp_path, room=False)
        try:
            wiki = s.hub.register_extension("test_wiki", "2.0.0")
            calls = []
            wiki.register_api("GET", actions.GAME_WIKI_SOURCES_PATH, lambda: {
                "ok":True, "items":[{"game_id":"island","name":"岛屿"}]})
            async def search(**kwargs):
                calls.append(kwargs)
                return {"ok":True, "hits":[{"title":"水文", "snippet":"海水在满月附近涨落幅度变大"}]}
            wiki.register_api("GET",actions.GAME_WIKI_SEARCH_PATH,search)
            await s.drive(NEW)
            await s.work({"operation":"wiki_search","query":"岛屿|水文"})
            assert calls[0]["query"] == {"game":"island","q":"水文","limit":5}
            await s.work({"operation":"read","sources":["s1"]})
            assert "涨落幅度变大" in s.prompts[-2][1] and "未阅读全文" in s.prompts[-2][1]
            await s.work(WRITE)
            assert "metadata_only" in s.prompts[-2][1]
            assert not s.captured
            s.from_room("有人想研究潮汐", umo=UMO)
            scoped = await s.step(NEW)
            assert scoped["umo"] == UMO
            s.scope = UMO
            denied = await s.drive(NEXT, {"operation":"wiki_search","query":"岛屿|水文"})
            assert denied["reason"] == "unsupported_operation"
            assert len(calls) == 1
        finally:
            await s.close()
    asyncio.run(run())


def test_lost_practice_permission_in_model_wait_cancels_use(tmp_path: Path) -> None:
    async def run():
        s = Trial(tmp_path)
        try:
            await s.drive(NEW)
            await s.work(WRITE)
            await s.work(REV)
            await s.work(METHOD)
            key = s.book.practices.list(PID, UMO, now=time.time())[0]["practice_id"]
            s.callbacks.extend([lambda: None, lambda: s.book.practices.control(PID, UMO, key, "disable", time.time())])
            r = await s.drive(NEXT, {**REV, "method_id":"m1", "text":"这个修改不会生效"})
            assert r["reason"] == "method_changed"
            assert s.goal()["work_revision"] == 2 and not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_each_project_can_only_receive_its_own_draft(tmp_path: Path) -> None:
    async def run():
        s = Trial(tmp_path)
        try:
            a = s.world.clock.start_project(PID, title="工程小传", target_parts=3)
            b = s.world.clock.start_project(PID, title="岛屿", target_parts=3)
            result = await actions.execute_action(s.svc,"continue_project",PID,now=s.now,query="试写一行")
            assert not result["ok"] and result["reason"]=="choose_project"
            good = await actions.execute_action(s.svc,"continue_project",PID,now=s.now,
                                                query="给工地写一句话", project_id=a.project_id)
            assert good["ok"] and good["project_id"] == a.project_id
            assert s.world.store.get_project(a.project_id).parts[0]["text"] == "给工地写一句话"
            assert not s.world.store.get_project(b.project_id).parts
            bad = await actions.execute_action(s.svc,"continue_project","other",now=s.now,
                                               query="不得续写",project_id=a.project_id)
            assert not bad["ok"]
        finally:
            await s.close()
    asyncio.run(run())


def test_review_sampling_is_per_request_and_normal_chat_is_unchanged(tmp_path: Path) -> None:
    async def run():
        s = Trial(tmp_path)
        try:
            called = []
            class Provider:
                provider_config = {"custom_extra_body":{"temperature":0.12,"max_tokens":100}}
                async def text_chat(self,**kwargs):
                    called.append(self.provider_config["custom_extra_body"])
                    return '{"operation":"leave"}'
            provider = Provider()
            async def plain(**kw):
                raise AssertionError("Unexpected default adapter")
            async def adapter(prompt, *, system, **kw):
                assert system == REVIEW and kw["group_sampling"] == "growth_review"
                return await group_interaction.generate(SimpleNamespace(get_provider_by_id=lambda _:provider), plain,
                    {"chat_provider_id":"localhost/gemma-4-12b-it-qat","prompt":prompt,"system_prompt":system},
                    kw["group_sampling"])
            s.hub.llm.bind_chat(adapter)
            response = await s.svc._call_llm(system=REVIEW,prompt="test",provider_id="",umo=UMO,timeout=5)
            assert json.loads(response)["operation"] == "leave"
            assert called[0]["response_format"]["type"] == "json_schema"
            assert len(called[0]["response_format"]["json_schema"]["schema"]["anyOf"]) == 2
            assert provider.provider_config == {"custom_extra_body":{"temperature":0.12,"max_tokens":100}}
        finally:
            await s.close()
    asyncio.run(run())

def test_only_scheduler_receipts_can_count_as_progress_while_manual_pause_still_works(tmp_path):
    async def run():
        s = Trial(tmp_path)
        try:
            await s.drive(NEW)
            before = s.goal()
            base = {"persona_id":PID,"umo":UMO,"thread_id":before["thread_id"],"revision":before["revision"]}
            url = "/api/dynamics/world/autonomy/goals"
            invalid = await s.hub.panel.dispatch("POST",url,body={**base, "action":"commit", "operation":"wiki_search",
                "event_id":"test_bad", "result":"never happened", "receipt":True})
            assert not invalid["ok"] and s.goal()["revision"] == before["revision"]
            denied = await s.hub.panel.dispatch("POST","/api/dynamics/memory/persona_growth/scoped", body={
                **base,"operation":"opinion","topic":"随意","position":"虚构观点","refs":before["refs"],"reason":"测试"})
            assert not denied["ok"] and not s.mem.store.list_reviews(domain="persona")["items"]
            assert (await s.hub.panel.dispatch("POST",url,body={**base,"action":"pause"}))["ok"]
            assert s.goal()["status"] == "paused"
            assert not (await s.hub.panel.dispatch("POST",url,body={**base,"action":"resume"}))["ok"]
        finally:
            await s.close()
    asyncio.run(run())

def test_limited_production_scope_retains_old_projects_and_shows_real_readiness(tmp_path, caplog):
    from chat_dynamics.services.growth_health import startup

    async def run():
        s = Trial(tmp_path, room=False)
        try:
            old = s.world.clock.start_project(PID, title="已有作品", target_parts=2)
            s.sched.runtime_tuning.update(autonomy_growth_writes_only=True, autonomy_daily_limit_per_group=0)
            with caplog.at_level("INFO"):
                await startup(s.svc)
                await startup(s.svc)
            assert s.svc._growth_diagnosed and not s.prompts and not s.captured
            assert [a["name"] for a in actions.action_catalog(s.svc,PID,s.now)] == ["read_horizons", "wiki_search"]
            for name in ("continue_project", "take_snapshot", "plan_tomorrow", "reflect"):
                result = await actions.execute_action(s.svc, name, PID, now=s.now, query="不该执行")
                assert result["reason"] == "write_actions_disabled"
            await s.drive(NEW)
            await s.work({"operation":"start_project","work_title":"另一篇短文","text":"工地上的人们"})
            await s.work({"operation":"continue_project","text":"架子一拆，桥就安静了。"})
            assert not s.world.store.get_project(old.project_id).parts
            assert s.world.store.get_project(s.goal()["project_id"]).parts[0]["text"].startswith("架子")
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())
