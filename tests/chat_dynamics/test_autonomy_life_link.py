"""Real Core + World + Memory, no network and only a local fake segment sender."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import autonomy_actions, autonomy_life
from chat_dynamics.services.autonomy_decision import clean_draft
from dynamics_world.models import CreativeProject


class Living(Scene):
    async def chat(self, prompt, *, system="", **kw):
        if system == autonomy_life.WRITE:
            assert kw["group_sampling"] == "life_story"
            assert kw["autonomy_schema"]["json_schema"]["name"] == "life_story"
            self.prompts.append((system, prompt))
            if self.on_draft:
                self.on_draft()
            return (
                json.dumps({"text": self.draft}, ensure_ascii=False) if self.draft != "cut" else '{"text":"断掉的手稿'
            )
        return await super().chat(prompt, system=system, **kw)

    def __init__(self, path, *, mode="live"):
        super().__init__(path, mode=mode)
        self.sched.runtime_tuning.update(
            autonomy_life_enabled=True,
            autonomy_life_sharing_enabled=True,
            autonomy_life_daily_limit=4,
            autonomy_actions_enabled=True,
            autonomy_actions_write_enabled=True,
            autonomy_growth_writes_only=False,
            autonomy_groups=["101"],
            autonomy_actions_daily_limit=1,
        )
        self.world.subsystems.set_ecology_enabled(PID, True)
        self.decision = {"action": "act", "action_name": "life_water", "reason": "看看窗边的花"}
        self.db = self.world.store

    async def reply(self, text, umo=UMO, **extra):
        ctx = ReplyContext(umo, umo.rsplit(":", 1)[1], PID, text, extra={"context_tier": "standard", **extra})
        ctx = await self.hub.bus.run_middleware("before_reply_context", ctx, concurrent=True)
        return "\n".join(b for b in ctx.system_blocks if b.startswith("[autonomy_life]"))

    def project(self):
        clock = self.world.clock.transition(PID, state="awake", activity_code="writing")
        clock.activity_label = "续写《河灯》"
        self.db.save_clock(clock)
        self.db.save_project(
            CreativeProject(
                project_id="proj_A",
                persona_id=PID,
                title="河灯",
                stage="draft",
                parts=[{"text": "私稿第一句，桥边的孩子抬头望向了河岸。"}],
                target_parts=3,
            )
        )
        self.decision = {"action": "act", "action_name": "life_story", "reason": "接着写"}
        self.draft = "天色一点一点暗下来，桥边的孩子从口袋里摸出蜡烛，望着最后一只纸船远去。"


def test_life_changes_world_then_reaches_chat_without_spending_growth_or_sending_at_once(tmp_path):
    async def run():
        s = Living(tmp_path)
        try:
            s.svc.repo.insert_cycle(
                cycle_id="prior", persona_id=PID, started_at=s.now - 10, mode="live", trigger="growth"
            )
            s.svc.repo.finish_cycle("prior", action="grow", finished_at=s.now - 9)
            assert autonomy_actions.action_budget_left(s.svc, PID, s.now) == 0
            row = await s.run()
            assert row["action"] == "life", row
            assert row["llm_calls"] == 1 and not s.captured
            assert row["state"]["available_actions"] == ["life_water"]
            receipt = row["decision"]["action_result"]
            assert receipt["event_id"] and receipt["intent_id"]
            assert s.world.subsystems.get_ecology(PID)["flowerbed"]["progress"] == 0.53
            assert "浇了水" in await s.reply("你的花圃浇水了吗")
            assert not await s.reply("显卡温度多少正常")
            assert not await s.reply("你的花圃浇水了吗", OTHER)
            assert not await s.reply("你最近在忙什么", is_private=True)
            assert not await s.reply("你最近在忙什么", multi_speaker_ambient=True)
            assert not await s.reply("你最近在忙什么", "demo:FriendMessage:101")
            assert autonomy_actions.action_count_today(s.svc, PID, s.now) == 1
            ov = await s.hub.panel.dispatch("GET", "/api/dynamics/core/autonomy/overview")
            info = next(p for p in ov["personas"] if p["persona_id"] == PID)["life"]
            assert info["used"] == 1 and info["left"] == 3 and info["blocked"] == "cooldown"
            assert "writing" not in str(info) and "fingerprint" not in str(info)
            s.now += 90
            s.decision = {"action": "speak", "group_id": "101", "intent_id": receipt["intent_id"]}
            s.draft = "花圃和菜畦都浇了水，感觉自己也该喝一口了。"
            sent = await s.run()
            assert sent["action"] == "speak", sent
            assert sent["decision"]["life_event"] == receipt["event_id"]
            assert s.ledger.get(receipt["intent_id"])["status"] == "sent"
            assert [e["umo"] for e in s.captured] == [UMO]
            assert "给花圃和菜畦浇了水" in s.prompts[-1][1]
            assert not s.db.fetchall("SELECT * FROM outreach_intents WHERE status='pending'")
        finally:
            await s.close()

    asyncio.run(run())


def test_exact_stop_blocks_only_the_same_persona_room_and_theme(tmp_path):
    from chat_dynamics.sdk import TurnEvent
    from chat_dynamics.services.autonomy_feedback import stop_on_quote
    from chat_dynamics.services.autonomy_gate import intent_allows_group

    async def run():
        s = Living(tmp_path)
        try:
            act = await s.run()
            ref = act["decision"]["action_result"]["intent_id"]
            s.decision = {"action": "speak", "group_id": "101", "intent_id": ref}
            s.draft = "花圃和菜畦都浇了水，感觉自己也该喝一口了。"
            s.now += 60
            sent = await s.run()
            assert sent["action"] == "speak" and sent["decision"]["life_operation"] == "life_water", sent
            timestamp = s.core.fetchone("SELECT sent_at FROM autonomy_outcomes WHERE cycle_id=?", (sent["cycle_id"],))[
                "sent_at"
            ]
            s.sched.runtime_tuning["autonomy_groups"] = ["101", "102"]
            event = TurnEvent(
                UMO,
                "101",
                "visitor",
                "u",
                "别再提这个了",
                timestamp=timestamp + 60,
                persona_id=PID,
                metadata={"reply_to_id": "wrong"},
            )
            await stop_on_quote(s.svc, event)
            assert not autonomy_life.excluded(s.svc, PID, "life_water", timestamp + 61)
            event.metadata["reply_to_id"] = "platform-1"
            await stop_on_quote(s.svc, event)
            assert autonomy_life.excluded(s.svc, PID, "life_water", timestamp + 61) == {UMO}
            assert not autonomy_life.excluded(s.svc, PID, "life_cook", timestamp + 61)
            assert not autonomy_life.excluded(s.svc, "another", "life_water", timestamp + 61)
            assert not await s.reply("花圃浇水了吗")
            assert "浇了水" in await s.reply("花圃浇水了吗", OTHER)
            scoped = autonomy_life.scope_offer(s.svc, s.ledger.get(ref), timestamp + 61)
            assert not intent_allows_group(scoped, umo=UMO, group_id="101")
            assert intent_allows_group(scoped, umo=OTHER, group_id="102")
            assert not autonomy_life.excluded(s.svc, PID, "life_water", timestamp + 31 * 86400)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["delete", "sharing", "eco", "scope"])
def test_no_stale_life_message_after_generation(tmp_path, change):
    async def run():
        s = Living(tmp_path)
        try:
            receipt = (await s.run())["decision"]["action_result"]
            s.now += 65
            s.decision = {"action": "speak", "group_id": "101", "intent_id": receipt["intent_id"]}
            s.draft = "花圃和菜畦都浇了水，感觉自己也该喝一口了。"

            def invalidate():
                if change == "delete":
                    s.db.delete_life_event(receipt["event_id"])
                elif change == "sharing":
                    s.sched.runtime_tuning["autonomy_life_sharing_enabled"] = False
                elif change == "scope":
                    s.sched.runtime_tuning["autonomy_groups"] = ["102"]
                else:
                    s.world.subsystems.set_ecology_enabled(PID, False)

            s.on_draft = invalidate
            result = await s.run()
            assert result["action"] == "stay" and not s.captured and result["llm_calls"] == 2, result
            assert not s.db.fetchall("SELECT * FROM outreach_intents WHERE status IN ('sent','claimed')")
            assert not await s.reply("你的花圃浇水了吗")
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "key,value,why",
    [
        ("autonomy_life_enabled", False, "disabled"),
        ("autonomy_growth_writes_only", True, "growth_only"),
        ("autonomy_actions_write_enabled", False, "writes_off"),
        ("autonomy_actions_enabled", False, "actions_off"),
        ("autonomy_actions_daily_limit", 0, "actions_off"),
        ("autonomy_life_daily_limit", 0, "daily_limit"),
    ],
)
def test_old_safety_settings_still_apply(tmp_path, key, value, why):
    async def run():
        s = Living(tmp_path)
        try:
            s.sched.runtime_tuning[key] = value
            assert (await autonomy_life.load(s.svc, PID))["blocked"] == why
            r = await s.run()
            assert "life_water" not in r["state"]["available_actions"]
            assert r["action"] == "stay" and not s.db.fetchall("SELECT * FROM autonomy_life")
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["ok", "shadow", "rev", "mode", "scope", "busy", "switch", "skip", "cut"])
def test_private_story_separate_call_and_final_revalidation(tmp_path, change):
    async def run():
        s = Living(tmp_path, mode="shadow" if change == "shadow" else "live")
        try:
            s.project()
            s.cue()

            def edit():
                if change == "rev":
                    s.world.clock.advance_project("proj_A", action="write", text="手动追加的版本")
                if change == "mode":
                    s.sched.runtime_tuning["autonomy_mode"] = "off"
                if change == "scope":
                    s.sched.runtime_tuning["autonomy_groups"] = ["999"]
                if change == "busy":
                    s.world.clock.transition(PID, state="busy", busy_seconds=120)
                if change == "switch":
                    s.sched.runtime_tuning["autonomy_growth_writes_only"] = True

            s.on_draft = edit
            if change == "skip":
                s.draft = "[SKIP]"
            if change == "cut":
                s.draft = "cut"
            row = await s.run()
            assert "私稿第一句" not in s.prompts[0][1]
            assert "life_story" in s.prompts[0][1]
            assert not s.captured
            assert "私稿第一句" not in json.dumps(row, ensure_ascii=False)
            if change == "shadow":
                assert row["action"] == "life" and row["reason"] == "shadow_life" and len(s.prompts) == 1
            else:
                assert len(s.prompts) == 2 and "私稿第一句" in s.prompts[1][1], s.prompts
                assert "demo:GroupMessage" not in s.prompts[1][1] and "修理" not in s.prompts[1][1]
            proj = s.db.get_project("proj_A")
            if change == "ok":
                assert row["action"] == "life" and row["llm_calls"] == 2, row
                assert proj.parts[-1]["text"] == s.draft and proj.revision == 2
                assert "私稿第一句" not in await s.reply("你最近写小说了吗")
                assert "续写" in await s.reply("你最近写小说了吗")
            else:
                assert not s.db.fetchall("SELECT * FROM autonomy_life"), row
                assert proj.parts[-1]["text"] != s.draft
        finally:
            await s.close()

    asyncio.run(run())


def test_life_draft_does_not_promote_a_plan_or_preparation_to_a_result():
    for evidence, text in [
        ("用储藏室的食材做了一份家常料理", "家常料理吃完了，味道还不错。"),
        ("给花圃和菜畦浇了水", "花圃收获了好多花，菜畦也是。"),
        ("看天气不适合出门，把稍后的外出改成了在家读书", "在家读书，终于读完了整本。"),
        ("修订了一段手稿，还没有定稿", "手稿终于定稿了。"),
    ]:
        _, error = clean_draft(text, intent={"source": "life_action", "draft_text": evidence}, prior=[])
        assert error == "unsupported_experience"


def test_independent_life_budget_tight_permissions_and_real_panel_patch(tmp_path):
    async def run():
        s = Living(tmp_path)
        try:
            path = "/api/dynamics/core/config"
            settings = dict(
                autonomy_mode="live",
                autonomy_life_enabled=True,
                autonomy_life_sharing_enabled=True,
                autonomy_actions_enabled=True,
                autonomy_actions_write_enabled=True,
                autonomy_growth_writes_only=False,
                autonomy_growth_life_writes_only=True,
                autonomy_life_daily_limit=4,
                autonomy_life_min_gap_minutes=75,
                autonomy_groups=["101"],
                autonomy_daily_limit_per_group=0,
            )
            saved = await s.hub.panel.dispatch("POST", path, body={"config": settings})
            assert all(saved["config"].get(k) == v for k, v in settings.items()), [
                k for k, v in settings.items() if saved["config"].get(k) != v
            ]
            assert autonomy_life.policy(s.svc) == {"live": True, "limit": 4, "gap": 75, "share": True}
            assert not await s.svc._list_intents(PID)
            for action in ("take_snapshot", "reflect", "plan_tomorrow", "continue_project"):
                result = await autonomy_actions.execute_action(s.svc, action, PID, now=s.now)
                assert result["reason"] == "write_actions_disabled"
            real = await s.run()
            assert real["action"] == "life", real
            assert not s.captured and not real["state"]["eligible_groups"]
            assert autonomy_actions.action_count_today(s.svc, PID, s.now) == 0
            persisted = await s.hub.panel.dispatch("GET", path)
            assert persisted["config"]["autonomy_life_enabled"]
            assert s.sched.runtime_tuning["autonomy_growth_life_writes_only"]
            await s.hub.panel.dispatch("POST", path, body={"config": {"autonomy_growth_writes_only": True}})
            assert autonomy_life.blocked(s.svc) == "growth_only" and not autonomy_life.sharing(s.svc)
        finally:
            await s.close()

    asyncio.run(run())


def test_life_relevance_has_no_extra_llm_no_cross_room_and_no_generic_fallback(tmp_path):
    from types import SimpleNamespace

    from chat_dynamics.models import RoutingResult

    async def run():
        s = Living(tmp_path)
        try:

            async def before(text, **kw):
                turn = SimpleNamespace(
                    umo=UMO,
                    group_id="101",
                    user_id="usr1",
                    persona_id=PID,
                    text=text,
                    is_private=False,
                    explicit_mention=False,
                    vocative_mention=False,
                    explicit_reply_to_bot=False,
                    ongoing_bot_thread=False,
                    routing=RoutingResult(),
                    context_blocks={},
                    extra={},
                )
                vars(turn).update(kw)
                await s.hub.bus.run_middleware("before_decision_context", turn, concurrent=True)
                return turn.context_blocks

            row = await s.run()
            stored = row["decision"]["action_result"]
            question = "你的花圃浇水了吗"
            hits = await before(question)
            assert "agency" in hits and "浇了水" not in str(hits["agency"])
            assert "agency" not in await before(question, routing=RoutingResult(addressee_ids=("peer",)))
            assert "agency" not in await before(question, umo=OTHER, group_id="102")
            assert "agency" not in await before(question, is_private=True)
            assert "agency" not in await before("别提这个花圃了")
            assert "agency" not in await before("喜欢哪张显卡")
            assert "浇了水" in await s.reply(question)
            assert not await s.reply(question, routing={"addressee_ids": ["peer"], "bot_is_addressee": False})
            assert not await s.reply("别提这个花圃了")
            assert not await s.reply("花圃里我养的猫生病了")
            s.sched.runtime_tuning["autonomy_life_sharing_enabled"] = False
            assert not await s.reply(question)
            assert "agency" not in await before(question)
            full = s.world.context_builder.build_reply_context_blocks(PID, trigger_text=question)
            assert "刚浇过水" not in str(full) and stored["summary"] not in str(full)
            s.sched.runtime_tuning["autonomy_life_sharing_enabled"] = True
            s.db.delete_life_event(stored["event_id"])
            assert "agency" not in await before(question)
            assert not await s.reply(question)
            assert len(s.prompts) == 1
        finally:
            await s.close()

    asyncio.run(run())
