"""Production autonomy failure shapes, using isolated SDK stores and an in-memory sender."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import get_hub, reset_hub
from chat_dynamics.sdk.gateway import LLMGateway
from chat_dynamics.services import autonomy_actions, autonomy_postscript, group_interaction
from chat_dynamics.services.autonomy_decision import (
    AUTONOMY_DECISION_PROMPT,
    build_decision_prompt,
    clean_draft,
    parse_decision,
)
from chat_dynamics.services.autonomy_feedback import attribute
from chat_dynamics.services.autonomy_gate import candidate_groups, intent_allows_group, local_day
from chat_dynamics.services.autonomy_interest import active_group_topics
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore
from chat_dynamics.store.autonomy_store import AutonomyRepository
from dynamics_memory.services.runtime import DynamicsMemoryRuntime
from dynamics_world.main import DynamicsWorldRuntime
from dynamics_world.models import CharacterCard, HorizonCandidate, ReadingNote
from dynamics_world.services.autonomy_reading import match_unread, reading_block
from dynamics_world.services.autonomy_state import default_state, settle_state
from dynamics_world.services.intent_manager import IntentManager
from dynamics_world.services.life_threads import LifeThreadService

PID = "demo"
UMO = "demo:GroupMessage:101"
OTHER = "demo:GroupMessage:102"


class Scene:
    def __init__(self, path: Path, *, mode: str = "live") -> None:
        reset_hub()
        self.hub = get_hub()
        handle = self.hub.register_extension("chat_dynamics", "2.0.0", official=True)
        self.core = CoreSessionStore(path / "core.db")
        self.core.init()
        self.now = time.time()
        self.captured: list[dict[str, Any]] = []
        self.prompts: list[tuple[str, str]] = []
        self.decision = {"action": "speak", "group_id": "101", "new_thought": "想玩游戏，懒得刷重复关卡"}
        self.draft = "想打游戏，又不想上去打卡"
        self.on_draft: Any = None
        self.on_wait: Any = None
        self.sched = CoreDialogueScheduler(
            handle=handle, config=CoreConfig(enable=True, takeover_groups=["101", "102"]),
            store=self.core, segment_sender=self.sender, sleep_fn=self.no_wait,
        )
        self.host = CoreWebHost(handle=handle, scheduler=self.sched, store=self.core)
        self.svc = self.host.autonomy
        self.sched.runtime_tuning.update(autonomy_mode=mode, autonomy_actions_enabled=False)
        self.world = DynamicsWorldRuntime(db_path=path / "world.db", config={"enable_idle_reading": False})
        self.mem = DynamicsMemoryRuntime(path / "memory.db", hub=self.hub)
        self.world.store.save_card(CharacterCard(persona_id=PID, name="示例角色", personality="爱自己解谜，喜欢留白。"))
        self.world.clock.transition(PID, state="awake", activity_code="resting", quiet_hours="00:00-00:00")
        self.ledger = IntentManager(self.world.store)
        self.hub.llm.bind_chat(self.chat)
        self.seed(UMO, "101", self.now - 1500)
        self.seed(OTHER, "102", self.now - 1200)
        self.seed("demo:FriendMessage:7", "", self.now - 60, "private_persona")

    def seed(self, umo: str, gid: str, ts: float, persona: str = PID) -> None:
        self.core.upsert_session(umo, group_id=gid, persona_id=persona, vibe_mode="chill_fade",
                                 cooldown_until=0, last_activity=ts, turn_count=23, reply_count=4, state={})

    async def no_wait(self, _seconds: float) -> None:
        if self.on_wait:
            self.on_wait()

    async def sender(self, umo: str, gid: str, text: str, meta: dict[str, Any]) -> list[str]:
        self.captured.append({"umo": umo, "gid": gid, "text": text, "meta": meta})
        return [f"platform-{len(self.captured)}"]

    async def chat(self, prompt: str, *, system: str = "", **kw: Any) -> str:
        self.prompts.append((system, prompt))
        if system == AUTONOMY_DECISION_PROMPT:
            assert kw["group_sampling"] == "autonomy_choice"
            if self.decision.get("intent_id") == "pick":
                iid = re.search(r"\[(out_\w+|preview_\d+)\]", prompt)
                assert iid, prompt
                self.decision["intent_id"] = iid[1]
            return json.dumps(self.decision, ensure_ascii=False)
        assert "group_sampling" not in kw
        if self.on_draft:
            self.on_draft()
        return self.draft

    async def run(self) -> dict[str, Any]:
        await self.hub.panel.dispatch("POST", "/api/dynamics/world/autonomy/state", body={
            "action": "adjust", "persona_id": PID, "deltas": {"social_drive": 55},
        })
        await self.svc.step(now=self.now, force=True)
        return self.svc.repo.list_cycles(PID)["items"][0]

    def cue(self, *, umo: str = UMO, private: bool = False) -> int:
        return self.mem.followup_queue.enqueue_cue(
            umo=umo, member_id="u-1", persona_id=PID, summary="上次在这个群聊到电脑修理，后来怎么样了",
            group_id="101", is_private=private, now=self.now - 15 * 3600, delay_hours=12, ttl_hours=48,
        )

    async def close(self) -> None:
        await self.sched.close()
        self.mem.dispose()
        self.world.dispose()
        self.core.close()
        reset_hub()


def test_real_sdk_idle_opener_persists_receipt_and_continuation(tmp_path: Path) -> None:
    async def run() -> None:
        scene = Scene(tmp_path)
        try:
            assert scene.svc._collect_personas("default") == [PID]
            result = await scene.run()
            assert result["action"] == "speak", result
            assert result["llm_calls"] == 2
            assert len(scene.captured) == 1
            assert scene.captured[0]["umo"] == UMO
            assert "爱自己解谜" in scene.prompts[0][1] and "爱自己解谜" in scene.prompts[1][1]
            node = scene.sched._sessions[UMO].dag.nodes["platform-1"]
            assert node.is_bot and node.text == scene.draft
            assert scene.ledger.get(result["intent_id"])["status"] == "sent"
            row = scene.svc.repo.pending_outcomes_for_umo(UMO)[0]
            assert json.loads(row["detail_json"])["platform_msg_ids"] == ["platform-1"]
            assert result["feedback"]["outcome"] == "pending"
            scene.core.record_decision_snapshot(umo=UMO, msg_id="reply", user_id="member", sender_name="甲",
                trigger_text="我也懒得去", reply_to_id="platform-1", explicit_reply_to_bot=True, created_at=row["sent_at"] + 10)
            await scene.svc._resolve_due_outcomes(row["window_ends_at"] + 1)
            feedback = scene.svc.repo.get_cycle(result["cycle_id"])["feedback"]
            assert feedback["outcome"] == "replied" and feedback["signal"] == "quoted_id"
            assert feedback["delay_seconds"] == 10
            assert scene.svc.repo.quota(UMO, local_day("Asia/Shanghai", row["sent_at"]))["sent"] == 1
            status = await scene.hub.panel.dispatch("GET", "/api/dynamics/core/autonomy/overview")
            assert status["stats"]["outcomes_replied"] == 1
            assert status["personas"][0]["persona_id"] == PID
        finally:
            await scene.close()
    asyncio.run(run())


@pytest.mark.parametrize("event", ["during_generation", "during_pacing", "mode_off", "sleep", "busy", "quota", "sender_error"])
def test_live_revalidation_cancels_without_quota(tmp_path: Path, event: str) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            def incoming() -> None:
                s.seed(UMO, "101", time.time())
            if event == "during_generation":
                s.on_draft = incoming
            elif event == "during_pacing":
                s.on_wait = incoming
            elif event == "mode_off":
                s.on_draft = lambda: s.sched.runtime_tuning.update(autonomy_mode="off")
            elif event in {"sleep", "busy"}:
                s.on_draft = lambda: s.world.clock.transition(PID, state=event)
            elif event == "quota":
                s.on_draft = lambda: s.sched.runtime_tuning.update(autonomy_daily_limit_per_group=0)
            else:
                async def failing(*args: Any) -> None:
                    raise RuntimeError("simulated sender failure")
                s.sched._segment_sender = failing
            result = await s.run()
            assert result["action"] == "stay" and result["reason"] != "cycle_error", result
            assert not s.captured
            assert not s.ledger.list(PID, statuses=["pending","claimed","sent"])
            assert not s.svc.repo.pending_outcomes_for_umo(UMO)
            assert not s.core.fetchone("SELECT * FROM autonomy_quota")
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("choice", ["drop", "defer", "speak", "rest"])
def test_shadow_does_not_mutate_live_intents(tmp_path: Path, choice: str) -> None:
    async def run() -> None:
        s = Scene(tmp_path, mode="shadow")
        try:
            original = s.ledger.create(PID, topic="自己的念头", source="spontaneous", target_umos=[UMO])
            s.decision = {"action": choice, "intent_id": original["intent_id"], "group_id": "101"}
            s.cue()
            result = await s.run()
            assert result["action"] == choice and result["decision"]["shadow"], result
            assert not s.captured
            assert s.ledger.list(PID) == [original]
            assert not s.svc.repo.pending_outcomes_for_umo(UMO)
            assert s.svc.repo.export_cycles(mode="live") == []
        finally:
            await s.close()
    asyncio.run(run())


@pytest.mark.parametrize("choice", ["defer","drop"])
def test_existing_intent_can_change_without_group_id(tmp_path: Path, choice: str) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            intent = s.ledger.create(PID, topic="这本书好像有点意思", target_umos=[UMO], source="spontaneous")
            s.decision = {"action": choice, "intent_id": intent["intent_id"], "defer_minutes": 15}
            result = await s.run()
            assert result["action"] == choice and result["umo"] == UMO, result
            saved = s.ledger.get(intent["intent_id"])
            assert saved["status"] == ("deferred" if choice == "defer" else "dropped")
            assert not s.captured and len(s.prompts) == 1
        finally:
            await s.close()
    asyncio.run(run())


def test_followup_uses_same_group_and_consumes_memory_only_after_delivery(tmp_path: Path) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            cue_id = s.cue()
            assert cue_id
            s.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            s.draft = "上次那台电脑后来修好了没"
            result = await s.run()
            assert result["action"] == "speak", result
            assert "电脑修理" not in s.prompts[0][1]
            assert "电脑修理" in s.prompts[1][1]
            assert s.captured[0]["meta"]["followup_cue_id"] == cue_id
            row = s.mem.store.fetchone("SELECT status FROM followup_cues WHERE id=?", (cue_id,))
            assert row["status"] == "consumed"
        finally:
            await s.close()
    asyncio.run(run())


def test_followup_cancelled_while_drafting(tmp_path: Path) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            cid = s.cue()
            s.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            s.draft = "上次那台电脑修好了吗"
            s.on_draft = lambda: s.mem.followup_queue.mark_consumed(cid)
            result = await s.run()
            assert not s.captured and result["reason"] == "cue_unavailable", result
        finally:
            await s.close()
    asyncio.run(run())


def test_shadow_postscript_text_disabled_and_mode_change_discards_seed(tmp_path: Path) -> None:
    async def run() -> None:
        s = Scene(tmp_path, mode="shadow")
        try:
            s.sched.runtime_tuning["autonomy_shadow_generate_text"] = False
            event = SimpleNamespace(umo=UMO, group_id="101", persona_id=PID, timestamp=s.now - 70,
                                    reply_text="对了，刚才忘了说", metadata={})
            autonomy_postscript.on_reply_sent(s.svc, event)
            s.svc._postscripts[UMO]["due_at"] = s.now
            assert await autonomy_postscript.run_due(s.svc, s.now) == 1
            assert not s.prompts and not s.captured and s.ledger.list(PID) == []
            autonomy_postscript.on_reply_sent(s.svc, event)
            s.svc._postscripts[UMO]["due_at"] = s.now
            s.sched.runtime_tuning["autonomy_mode"] = "live"
            assert await autonomy_postscript.run_due(s.svc, s.now) == 0
            assert not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_closed_schema_and_scope_intersection() -> None:
    template = json.loads(AUTONOMY_DECISION_PROMPT.splitlines()[-1])
    assert {"thread_id","action_name","action_query"} <= template.keys()
    assert {"pursue","act","defer","drop"} <= set(template["action"].split("|"))
    keys = dict(allowed_group_ids={"101": UMO}, intent_ids={"it"}, thread_ids={"thr_abc"})
    assert parse_decision('{"action":"pursue","reason":"继续了解（thr_abc）"}', **keys)["thread_id"] == "thr_abc"
    assert parse_decision('{"action":"pursue","reason":"继续了解"}', **keys) is None
    assert parse_decision('{"action":"pursue","thread_id":"thr_wrong","reason":"thr_abc"}', **keys) is None
    assert parse_decision('{"action":"defer","new_thought":"等会儿说"}', **keys) is None
    assert parse_decision('{"action":"defer","new_thought":"等会儿说","group_id":"101"}', **keys)["group_id"] == "101"
    for scope in ("free","group:101","umo:" + UMO):
        assert not intent_allows_group({"audience_scope": scope, "target_umos": [OTHER]}, umo=UMO, group_id="101")
    assert not intent_allows_group({"audience_scope":"free","source":"memory"}, umo=UMO,group_id="101")
    intent = {"intent_id":"x", "source":"memory", "audience_scope":"group:101", "target_umos":[UMO],
              "topic":"群专属原话", "draft_text":"群专属原话"}
    prompt = build_decision_prompt(groups=[{"group_id":"101","umo":UMO},{"group_id":"102","umo":OTHER}],
                                   intents=[intent], clock={}, state={})
    assert "群专属原话" not in prompt and "可发往=101" in prompt and "可发往=102" not in prompt
    assert "公开约定、共同兴趣和有后续的旧话题" in prompt and "有人聊天也不等于在回应你" in prompt


def test_draft_filters_and_state_recovery() -> None:
    seed = {"source":"spontaneous"}
    assert clean_draft("想玩游戏，又有点懒得刷关",intent=seed,prior=[])[0]
    for unsafe in ("又打开游戏站了半天，重复关卡刷得我快睡着了", "你们在干嘛", "我先说一句 [skip]", "@大家", "/dynamics on"):
        assert not clean_draft(unsafe, intent=seed, prior=[])[0]
    assert not clean_draft("刚才吃饭时刷到的采访给我看笑了", intent={"source":"reading"}, prior=[])[0]
    assert not clean_draft("我好想吃薯片啊！", intent=seed, prior=["我好想吃薯片啊"])[0]
    assert not clean_draft("对了，说到底我好想吃薯片啊！", intent=seed, prior=["我好想吃薯片啊"])[0]
    cur = {**default_state(10000),"boredom":2,"social_drive":3}
    awake = settle_state(cur, clock={"state":"awake","activity_code":"resting"}, now=10000+3600*4)
    assert 20 < awake["social_drive"] < 45 and awake["boredom"] < awake["social_drive"]
    topics = {v:SimpleNamespace(label=v,updated_at=1200,message_ids=["a","b","c"]) for v in ("[图片]","[](%7Bxxx","他是谁啊","原声配器")}
    fake = SimpleNamespace(_sessions={UMO:SimpleNamespace(dag=SimpleNamespace(topics=topics))})
    assert [t["label"] for t in active_group_topics(fake,UMO,now=1250)] == ["原声配器"]


@pytest.mark.parametrize(("case", "expected"), [
    ("quoted_id", "replied"), ("quoted_text", "replied"), ("direct_topic", "replied"),
    ("topic_without_mention", "ignored"), ("late", "ignored"), ("unrelated_mention","ignored"),
    ("another_bot", "ignored"), ("different_group", "ignored"), ("wrong_id", "ignored"),
    ("other_thread", "ignored"), ("explicit_stop", "negative"), ("own_message","ignored"),
    ("stop_after_reply", "negative"),
])
def test_attribution_needs_evidence_in_exact_window(tmp_path: Path, case: str, expected: str) -> None:
    store = CoreSessionStore(tmp_path / "feedback.db")
    store.init()
    repo = AutonomyRepository(store)
    sent = time.time() - 2200
    text = "潮汐究竟是怎么形成的"
    try:
        repo.insert_cycle(cycle_id="c",persona_id=PID,started_at=sent,mode="live")
        repo.finish_cycle("c",umo=UMO,action="speak",draft_text=text)
        repo.add_outcome("c",UMO,"id",sent,sent+1800,detail={
            "platform_msg_ids":[] if case == "quoted_text" else ["p1"], "bot_id":"self",
        })
        msg = dict(umo=UMO,msg_id="a",user_id="human",sender_name="人",trigger_text="潮汐究竟是怎么回事呢",
                   reply_to_id="p1",explicit_reply_to_bot=True,created_at=sent+16)
        if case == "quoted_text":
            msg.update(reply_to_id="unknown",reply_to_text=text)
        if case in {"direct_topic","topic_without_mention","unrelated_mention","other_thread"}:
            msg.update(reply_to_id="",explicit_reply_to_bot=False,explicit_mention=case!="topic_without_mention")
        if case == "other_thread":
            store.record_decision_snapshot(umo=UMO,msg_id="other",user_id="other",sender_name="乙",
                                           trigger_text="说点别的",created_at=sent+3)
        if case == "late":
            msg["created_at"]=sent+1801
        if case == "unrelated_mention":
            msg["trigger_text"]="帮我查天气"
        if case == "another_bot":
            msg["user_id"]="peer"
        if case == "own_message":
            msg["user_id"]="self"
        if case == "different_group":
            msg["umo"]=OTHER
        if case == "wrong_id":
            msg.update(reply_to_id="p2",reply_to_text=text)
        if case == "stop_after_reply":
            store.record_decision_snapshot(**{**msg, "msg_id": "earlier", "created_at": sent + 3})
        if case in {"explicit_stop", "stop_after_reply"}:
            msg["trigger_text"]="别再问了"
        store.record_decision_snapshot(**msg)
        if case in {"another_bot", "own_message"}:
            store.record_decision(umo=UMO, msg_id="a", user_id=msg["user_id"], should_reply=False, action="ignore",
                                  reason="bot", backend="test", confidence=0, created_at=sent + 16)
        row = repo.due_outcomes(time.time())[0]
        observed = attribute(store,row,repo.get_cycle("c"),peer_bots={"peer"})
        assert observed["outcome"] == expected
        if expected=="replied":
            assert observed["signal"] == case
        elif expected == "ignored":
            quiet = case in {"late", "another_bot", "own_message", "different_group"}
            assert observed["signal"] == ("no_activity" if quiet else "no_direct_response")
    finally:
        store.close()


@pytest.mark.parametrize("case", ["no_activity", "no_direct_response", "negative"])
def test_feedback_strength_and_send_day_limits(tmp_path: Path, case: str) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            s.sched.runtime_tuning.update(autonomy_ignore_streak_limit=3)
            repo = s.svc.repo
            sent = 1767311940.0
            day, later = local_day("UTC", sent), local_day("UTC", sent + 2000)
            repo.insert_cycle(cycle_id="c", persona_id=PID, started_at=sent, mode="live")
            repo.finish_cycle("c", umo=UMO, action="speak", draft_text="上次那件事怎么样了")
            repo.add_outcome("c", UMO, "i", sent, sent + 1800, detail={"day": day, "platform_msg_ids": ["p"]})
            repo.bump_quota(UMO, day, now=sent, sent=1, attempts=1)
            repo.bump_quota(UMO, later, now=sent + 1900, ignore_streak=2)
            if case == "no_direct_response":
                # An unsampled decision log entry proves activity only, never a reply.
                s.core.record_decision(umo=UMO, msg_id="m", user_id="human", should_reply=False, action="ignore",
                                       reason="other", backend="test", confidence=0, created_at=sent + 16)
            if case == "negative":
                s.core.record_decision_snapshot(umo=UMO, msg_id="m", user_id="human", sender_name="甲",
                                                trigger_text="别再问了", reply_to_id="p", created_at=sent + 16)
            adjust = AsyncMock()
            s.svc._adjust_state = adjust
            await s.svc._resolve_due_outcomes(sent + 2000)
            await s.svc._resolve_due_outcomes(sent + 2100)
            if case == "no_activity":
                adjust.assert_not_awaited()
            elif case == "no_direct_response":
                adjust.assert_awaited_once_with(PID, {"social_drive": -2.0}, sent + 2000)
            else:
                adjust.assert_awaited_once_with(PID, {"social_drive": -10.0, "boredom": 1.0}, sent + 2000)
            q = repo.quota(UMO, day)
            assert q["sent"] == q["attempts"] == 1 and q["last_attempt_at"] == sent
            assert q["ignore_streak"] == (3 if case == "negative" else 1)
            assert repo.quota(UMO, later)["ignore_streak"] == 2
            stats = (await s.hub.panel.dispatch("GET", "/api/dynamics/core/autonomy/overview"))["stats"]
            assert stats["outcomes_ignored"] == int(case == "no_direct_response")
            assert stats["outcomes_replied"] == stats["outcomes_pending"] == 0
            for kind in ("no_activity", "no_direct_response", "negative"):
                assert stats[f"outcomes_{kind}"] == int(kind == case)
        finally:
            await s.close()
    asyncio.run(run())


def test_legacy_feedback_separated_and_gap_crosses_midnight(tmp_path: Path) -> None:
    async def run() -> None:
        s = Scene(tmp_path)
        try:
            sent = 1767311940.0
            day = local_day("UTC",sent)
            assert day != local_day("UTC",sent+2000)
            s.seed(UMO,"101",sent)
            s.svc.repo.bump_quota(UMO,day,sent=1,attempts=1,now=sent)
            groups = candidate_groups(s.sched,s.svc.repo,PID,tuning=s.sched.runtime_tuning,now=sent+2000,clock={"timezone":"UTC"})
            assert not any(g["umo"]==UMO for g in groups)
            s.svc.repo.add_outcome("legacy",UMO,"it",s.now-2200,s.now-400)
            s.svc.repo.finish_outcome("legacy","replied",detail={"last_activity":s.now-1000})
            status = await s.hub.panel.dispatch("GET","/api/dynamics/core/autonomy/overview")
            assert status["stats"]["outcomes_legacy"]==1 and status["stats"]["outcomes_replied"]==0
        finally:
            await s.close()
    asyncio.run(run())


def test_no_eligible_group_can_still_choose_own_activity(tmp_path: Path) -> None:
    async def run() -> None:
        s=Scene(tmp_path)
        try:
            s.sched.runtime_tuning.update(autonomy_mode="shadow",autonomy_actions_enabled=True,autonomy_daily_limit_per_group=0)
            s.world.horizons.idle_reading_enabled=True
            s.decision={"action":"act","action_name":"read_horizons"}
            result=await s.run()
            assert result["action"]=="act" and result["state"]["eligible_groups"]==0
            assert "没有可用的群" in s.prompts[0][1] and not s.captured
        finally:
            await s.close()
    asyncio.run(run())


def test_pursue_reads_only_related_unread_and_requires_current_review(tmp_path: Path) -> None:
    async def run() -> None:
        s=Scene(tmp_path)
        try:
            store=s.world.store
            s.world.horizons.idle_reading_enabled=True
            service=LifeThreadService(store)
            thread=service.create(PID,title="潮汐与月相",kind="reading",origin="horizons")
            unrelated=HorizonCandidate(persona_id=PID,title="如何选购电脑",summary="城市生活",candidate_id="unrelated",published_at=s.now)
            store.upsert_candidate(unrelated)
            store.upsert_candidate(HorizonCandidate(persona_id="other",title="潮汐与月相",candidate_id="other"))
            assert not match_unread(store,PID,[thread])
            assert not reading_block(s.world.horizons,PID)
            related=HorizonCandidate(persona_id=PID,title="看懂月相和潮汐的关系",candidate_id="related",external_id="moon",published_at=s.now-400)
            store.upsert_candidate(related)
            candidates = await s.svc._list_threads(PID)
            assert candidates[0]["next_read"]["candidate_id"]=="related"
            called=[]
            async def read(pid: str,**kwargs: Any) -> dict[str,Any]:
                called.append(kwargs)
                note=ReadingNote(persona_id=pid,candidate_id=kwargs["candidate_id"],review_state="approved",
                                 digest="潮汐和月相之间存在联系",watch_mode="metadata_only")
                store.save_note(note)
                return {"status":"ok","note":note.to_dict()}
            s.world.horizons.run_idle_reading_cycle=read
            s.sched.runtime_tuning.update(autonomy_actions_enabled=True)
            result=await autonomy_actions.pursue(s.svc,PID,candidates[0],now=s.now)
            assert result["ok"] and result["note_id"]
            assert called==[{"candidate_id":"related","autonomous":True}]
            latest=service.get(thread["thread_id"])["progress"]["entries"][-1]
            assert latest["evidence_ref"]==result["note_id"] and latest["note"]=="潮汐和月相之间存在联系"
            store.set_candidate_status("related","read")
            assert not (await autonomy_actions.pursue(s.svc,PID,candidates[0],now=s.now))["ok"]
            assert len(called)==1 and len(service.get(thread["thread_id"])["progress"]["entries"])==1
            s.world.horizons.daily_read_limit=1
            assert reading_block(s.world.horizons,PID)=="daily_limit_reached"
        finally:
            await s.close()
    asyncio.run(run())


def test_local_sampling_and_preemptible_budget_are_scoped() -> None:
    async def run() -> None:
        class Provider:
            provider_config={"custom_extra_body":{"other":True}}
            async def text_chat(self,**kw: Any) -> dict[str,Any]:
                return self.provider_config["custom_extra_body"]
        provider=Provider()
        kwargs={"chat_provider_id":"localhost/gemma-4-12b-it-qat","prompt":"test","system_prompt":"test"}
        context=SimpleNamespace(get_provider_by_id=lambda _id:provider)
        settings=await group_interaction.generate(context,None,kwargs,"autonomy_choice")
        assert settings["reasoning_effort"]=="none" and settings["max_tokens"]==320
        assert provider.provider_config=={"custom_extra_body":{"other":True}}
        ordinary=await group_interaction.generate(context,None,kwargs,"casual")
        assert "reasoning_effort" not in ordinary and "max_tokens" not in ordinary
        events=[]
        async def budget(purpose: str, fn: Any, **kw: Any) -> Any:
            events.append(purpose)
            return await fn()
        async def chat(prompt: str,**kw: Any) -> str:
            return prompt
        llm=LLMGateway()
        llm.bind_chat(chat)
        llm.bind_budget(SimpleNamespace(run=budget))
        assert await llm.chat("a",call_type="autonomy")=="a"
        assert await llm.chat("b",call_type="decision")=="b"
        assert events==["background","routing"]
    asyncio.run(run())


def test_busy_retry_is_bounded_and_does_not_count_as_generation(tmp_path: Path) -> None:
    from chat_dynamics.services.budget import BudgetBusyError

    async def run() -> None:
        s = Scene(tmp_path)
        try:
            async def busy(**kwargs: Any) -> str:
                raise BudgetBusyError("background slot full")
            s.svc._call_llm = busy
            for attempt in range(3):
                result = await s.run()
                assert result["reason"] == "budget_busy" and result["llm_calls"] == 0 and result["tokens_in"] == 0
                left = s.svc.repo.runtime(PID)["next_due_at"] - s.now
                if attempt < 2:
                    assert 59 <= left <= 125
                else:
                    assert left >= 1200
                s.now += 125
            assert not s.captured and not s.ledger.list(PID)
        finally:
            await s.close()
    asyncio.run(run())


def test_background_admission_and_heartbeat_never_overlap(tmp_path: Path) -> None:
    async def run() -> None:
        s = Scene(tmp_path, mode="shadow")
        try:
            await s.hub.panel.dispatch("POST","/api/dynamics/world/autonomy/state",body={
                "persona_id":PID,"action":"adjust","deltas":{"boredom":50},
            })
            queued,free = asyncio.Event(),asyncio.Event()
            calls=[]
            async def budget(purpose: str,fn: Any,**kw: Any) -> Any:
                assert purpose=="background" and 90 < kw["acquire_timeout"] <= 120
                calls.append(purpose)
                queued.set()
                await free.wait()
                return await fn()
            s.decision={"action":"stay","reason":"先歇歇"}
            s.sched.budget.run=budget
            s.svc.kick()
            await asyncio.wait_for(queued.wait(),timeout=3)
            worker=s.svc._worker
            s.svc.kick()
            assert worker is s.svc._worker and not worker.done()
            assert not s.prompts
            free.set()
            await asyncio.wait_for(worker,timeout=3)
            assert calls==["background"]
            assert s.svc.repo.list_cycles()["items"][0]["reason"]=="先歇歇"
            await s.svc.close()
            assert s.svc._worker is None
        finally:
            await s.close()
    asyncio.run(run())


def test_cue_expired_during_pacing_and_no_reopen_after_drop(tmp_path: Path) -> None:
    async def run() -> None:
        s=Scene(tmp_path)
        try:
            cid=s.cue()
            s.draft="上次那台电脑后来修好了没"
            s.decision={"action":"speak","group_id":"101","intent_id":"pick"}
            s.on_wait=lambda: s.mem.followup_queue.mark_consumed(cid)
            result=await s.run()
            assert result["reason"]=="send_blocked:delivery_interrupted",result
            assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
            saved=s.ledger.get(result["intent_id"])
            assert not saved["claimed_by"] and saved["fail_count"]==0
            s.ledger.drop(saved["intent_id"],"finished")
            assert not s.ledger.release(saved["intent_id"])
            assert s.ledger.get(saved["intent_id"])["status"]=="dropped"
        finally:
            await s.close()
    asyncio.run(run())


def test_rejected_reading_after_claim_never_leaves_the_process(tmp_path: Path) -> None:
    async def run() -> None:
        s=Scene(tmp_path)
        try:
            note=ReadingNote(persona_id=PID,review_state="approved",title="潮汐",digest="月球与潮汐")
            s.world.store.save_note(note)
            it=s.ledger.create(PID,source="reading",source_ref=note.note_id,target_umos=[UMO],topic="潮汐")
            s.decision={"action":"speak","group_id":"101","intent_id":it["intent_id"]}
            s.draft="潮汐这事真挺有意思"
            def revoke() -> None:
                note.review_state="revoked"
                s.world.store.save_note(note)
            s.on_wait=revoke
            result=await s.run()
            assert not s.captured and result["reason"]=="send_blocked:delivery_interrupted",result
            assert not await s.svc._list_intents(PID)
        finally:
            await s.close()
    asyncio.run(run())


def test_peeking_is_not_an_opener_and_unrelated_drafts_are_silent() -> None:
    dec=parse_decision(json.dumps({"action":"speak","group_id":"101","new_thought":"无聊到有点想翻翻群里的消息，看看大家在聊什么"}),
                       allowed_group_ids={"101":UMO},intent_ids=set())
    assert dec["action"]=="observe"
    for source,seed,text in (
        ("memory","上次有群友说电脑坏了，想知道后来修好没。","解谜最上头的地方是，回头再看才发现提示一开始就明摆在脸上。"),
        ("postscript","等等，我想想……","脑子里有个谜题的边角料，还没拼齐，等我想通了再说。"),
    ):
        assert clean_draft(text,intent={"source":source,"draft_text":seed},prior=[])==("","off_topic")
    assert clean_draft("对了，电脑修得咋样了",intent={"source":"memory","draft_text":"电脑拿去修了"},prior=[])[0]
    assert clean_draft("对了，龙船那段也删了",intent={"source":"postscript","draft_text":"还有一句……"},
                       prior=[],context=["[群友] 看过龙船那段吗"])[0]
