"""Exercise multi-speaker turns, privacy controls and cold dispatch with no external services."""
import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace as NS

import pytest
from test_audit_core_lifecycle import ROOM, scene
from test_autonomy_live_regressions import PID, UMO, Scene
from test_rhythm_pacing_and_batch import _jev_answers

from chat_dynamics.sdk.member_preferences import MemberControls
from chat_dynamics.services import group_affairs, ingress
from chat_dynamics.services.admin_ops import compute_config_warnings, save_group_profile
from chat_dynamics.services.budget import AgentBudgetScheduler, BudgetBusyError
from chat_dynamics.services.console_ops import load_full_core_config, run_turn_replay, save_full_core_config
from chat_dynamics.services.decider import BuiltinParticipationDecider
from chat_dynamics.services.host_persona import resolve_persona
from chat_dynamics.services.quality_sample import quality_sample
from chat_dynamics.services.tuning_sync import sync_runtime_tuning
from dynamics_memory.services.runtime import DynamicsMemoryRuntime


@pytest.mark.parametrize("users", [("alice", "bob"), ("bob", "alice")])
def test_c01_merged_speakers_reach_snapshot_and_assistant_guards(tmp_path, users):
    async def run():
        async with scene(tmp_path) as s:
            async def evaluate(*args):
                return _jev_answers(join=.95, confidence=.95)

            core = s.core
            core.decider.decide = BuiltinParticipationDecider.decide.__get__(core.decider)
            core.decider.configure(backend="jev")
            core.decider.bind_jev_evaluator(evaluate)
            mem = DynamicsMemoryRuntime(tmp_path / "memory.db", hub=core.hub)
            mem.config.update(enable_vectors=False, enable_rerank=False, impression_enabled=False)
            try:
                MemberControls(core.handle, s.store).update(ROOM, "alice", {"remember": False})
                core.runtime_tuning["console_show_message_content"] = True
                for user in users:
                    text = "私有测试句子" if user == "alice" else "今晚一起打游戏吗？"
                    await s.enter(user, text, user=user, at=False, immediate=False)
                await core.debounce.flush_session(ROOM)
                assert s.events[0].metadata["speaker_ids"] == ["alice", "bob"]
                assert s.events[0].metadata["no_learning"] is True
                assert not s.store.list_decision_snapshots(umo=ROOM)
                host = NS(scheduler=core, store=s.store, handle=core.handle, hub=core.hub)
                assert not (await quality_sample(host))["items"]
                assert mem.store.fetchall("SELECT role,sender_id FROM evidence") == [{"role": "user", "sender_id": "bob"}]
                assert not mem.store.fetchone("SELECT 1 FROM utterance_feedback")
            finally:
                mem.dispose()

    asyncio.run(run())


def test_c02_preference_replay_across_restart_and_failed_write(tmp_path):
    def event(mid, value):
        return NS(get_group_id=lambda: "g", get_sender_id=lambda: "a", get_self_id=lambda: "bot",
                  unified_msg_origin=ROOM, message_id=mid, message_str="/群间偏好 记忆 " + value)

    async def run():
        for restart in (False, True):
            async with scene(tmp_path) as s:
                core = s.core
                core.member_controls = prefs = MemberControls(core.handle, s.store)
                plugin = NS(scheduler=core)
                if not restart:
                    assert "开启" in await ingress.command(plugin, event("10", "开"), "群间偏好")
                    assert "关闭" in await ingress.command(plugin, event("11", "关"), "群间偏好")
                assert not await ingress.command(plugin, event("10", "开"), "群间偏好")
                assert not prefs.read(ROOM, "a")["remember"]
                if restart:
                    replay = event("10", "开")
                    replay.message_str = "可以主动找我聊天"
                    replay.send = lambda _: pytest.fail("Duplicate update was acknowledged as new")
                    prefs.update(ROOM, "a", {"proactive": False})
                    assert await ingress.direct_input(plugin, replay, replay.message_str,
                                                      {"reply_to_id": "", "mentioned_users": ["bot"], "msg_id": "10"},
                                                      "a", "bot", ROOM, False)
                    assert not prefs.read(ROOM, "a")["proactive"]
                    s.store.execute("CREATE TRIGGER fail_write BEFORE INSERT ON member_controls BEGIN SELECT RAISE(ABORT,'fail'); END")
                    with pytest.raises(sqlite3.IntegrityError):
                        prefs.apply_message(ROOM, "a", "12", {"remember": True})
                    assert not prefs.read(ROOM, "a")["remember"]
                    s.store.execute("DROP TRIGGER fail_write")
                    assert prefs.apply_message(ROOM, "a", "12", {"remember": True})
                    assert prefs.read(ROOM, "a")["remember"]

    asyncio.run(run())


def bind_account(s):
    peers = {"123": NS(closed=False)}
    platform = NS(meta=lambda: NS(name="aiocqhttp", id="demo"), bot=NS(_wsr_api_clients=peers))
    host = NS(get_platform_inst=lambda pid: platform if pid == "demo" else None)
    ingress.bind(NS(scheduler=s.sched, context=host, handle=s.sched.handle, store=s.core))
    return peers


async def quote(s, text="别发了", mid="stop", ref="platform-1"):
    await s.sched.ingest_message(umo=UMO, group_id="101", user_id="reader", sender_name="reader", text=text,
                                 msg_id=mid, persona_id=PID, bot_id="123", immediate=True, reply_to_id=ref,
                                 metadata={"reply_to_sender_id": "123"})


@pytest.mark.parametrize("phase", ["normal", "transport", "broadcast", "followup", "unavailable", "switched"])
def test_c03_c04_autonomy_cold_start_and_precise_early_stop(tmp_path, phase):
    async def run():
        s = Scene(tmp_path)
        try:
            peers = bind_account(s)
            if phase == "unavailable":
                peers.clear()
            if phase == "switched":
                s.on_wait = lambda: peers.update({"456": peers.pop("123")})
            if phase == "transport":
                async def sender(*args):
                    ids = await s.sender(*args)
                    await quote(s, mid="wrong", ref="other-message")
                    await quote(s)
                    return ids
                s.sched._segment_sender = sender
            observations = []
            if phase == "broadcast":
                async def after(event):
                    observations.append(bool(s.svc.repo.pending_outcomes_for_umo(UMO)))
                    await quote(s)
                s.sched.handle.on("after_reply_sent", after)
            first = await s.run()
            assert not s.svc.pending_stops
            if phase in {"unavailable", "switched"}:
                assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
                assert first["reason"].startswith("send_blocked:")
                return
            assert first["action"] == "speak"
            if phase == "broadcast":
                assert observations == [True]
            row = s.core.fetchone("SELECT * FROM autonomy_outcomes")
            assert json.loads(row["detail_json"])["bot_id"] == "123"
            if phase == "normal":
                await quote(s)
            elif phase == "followup":
                await quote(s, "我也想玩游戏")
            await s.svc._resolve_due_outcomes(row["window_ends_at"] + 1)
            feedback = s.svc.repo.get_cycle(first["cycle_id"])["feedback"]
            assert feedback["signal"] == "quoted_id"
            assert feedback["outcome"] == ("replied" if phase == "followup" else "negative")
            assert "platform-1" in s.sched._sessions[UMO].dag.nodes
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["reset", "switch"])
def test_c05_no_stale_outreach_callback_or_dag(tmp_path, action):
    async def run():
        s = Scene(tmp_path)
        try:
            bind_account(s)
            delivered = []
            s.sched.handle.on("after_reply_sent", delivered.append)

            async def change(*args):
                ids = await s.sender(*args)
                if action == "reset":
                    await s.sched.reset_session(UMO)
                else:
                    await s.sched.ingest_message(umo=UMO, group_id="101", user_id="a", sender_name="A",
                                                 text="新角色", msg_id="new", persona_id="other", bot_id="123")
                return ids

            s.sched._segment_sender = change
            first = await s.run()
            assert len(s.captured) == 1 and not delivered
            assert first["reason"] == "stale_receipt" and not first["draft_text"]
            assert s.ledger.get(first["intent_id"])["status"] == "sent"
            assert s.core.fetchone("SELECT outcome FROM autonomy_outcomes")["outcome"] == "stale"
            assert s.core.fetchone("SELECT sent FROM autonomy_quota")["sent"] == 1
            assert UMO not in s.sched._sessions or "platform-1" not in s.sched._sessions[UMO].dag.nodes
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["queue_full", "queue_timeout", "after_dispatch"])
def test_c06_only_retry_proven_preflight_rejection(tmp_path, reason):
    async def run():
        async with scene(tmp_path) as s:
            core = s.core
            core.budget = AgentBudgetScheduler(capacity=1, max_queue=1)
            core.affairs_persona = lambda umo: "p"
            active = core.budget.run
            calls = []

            async def busy(*args, **kwargs):
                if reason == "after_dispatch":
                    await active(*args, **kwargs)
                raise BudgetBusyError(reason=reason)

            async def send(*args):
                calls.append(args[2])
                return ["receipt"]

            core.budget.run = busy
            core._segment_sender = send
            scope = group_affairs._scope(ROOM, "g", "p")
            for mid, text in enumerate(("创建 活动 球赛 明天 13:00", "提醒我 1")):
                group_affairs._execute(s.store, scope, "alice", False, text, str(mid), time.time())
            due = s.store.fetchone("SELECT due FROM group_affairs")["due"]
            await group_affairs.tick_affairs(core, due)
            assert len(calls) == int(reason == "after_dispatch")
            core.budget.run = active
            await group_affairs.tick_affairs(core, due + 5)
            assert len(calls) == int(reason == "after_dispatch")
            await group_affairs.tick_affairs(core, due + 120)
            await group_affairs.tick_affairs(core, due + 240)
            assert len(calls) == 1

    asyncio.run(run())


def test_c07_peer_failure_is_silent_then_recovers(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            async def fail(*args):
                raise RuntimeError("offline")

            async def send(*args):
                s.sent.append(args[2])
                return ["receipt"]

            core = s.core
            core.decider.decide = BuiltinParticipationDecider.decide.__get__(core.decider)
            core.runtime_tuning.update(peer_bot_ids=["peer"], peer_bot_max_rounds=1)
            core._segment_sender = send
            core._reply_generator = fail
            core.budget.circuit_threshold = 5
            for i in range(4):
                await s.enter(str(i), user="peer")
            assert not s.sent
            core._reply_generator = s.generate
            await s.enter("recover", user="peer")
            await s.enter("blocked", user="peer")
            assert s.sent == ["收到啦"]

    asyncio.run(run())


def test_c08_explicit_clear_and_absent_persona(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            await s.enter("a", persona_prompt="old")
            session = s.core._sessions[ROOM]
            graph = session.dag
            await s.enter("b", persona=None)
            assert session.persona_id == "p" and session.persona_prompt == "old"
            await s.enter("c", persona_prompt="")
            assert not session.persona_prompt and not s.contexts[-1].extra.get("_cached_persona_prompt")
            await s.enter("d", persona="", persona_prompt="")
            assert not session.persona_id and session.dag is not graph
            assert not s.contexts[-1].persona_id and not s.contexts[-1].history

            def fail(*args):
                raise TimeoutError

            host = NS(conversation_manager=NS(get_curr_conversation_id=fail, get_conversation=fail))
            assert (await resolve_persona(host, ROOM))[0] is None
            host = NS(persona_manager=NS(get_persona=lambda pid: {"name": pid, "prompt": ""}),
                      provider_manager=NS(selected_default_persona={"name": "other", "prompt": "wrong"}),
                      conversation_manager=NS(get_curr_conversation_id=lambda umo: "cid",
                                              get_conversation=lambda *args: NS(persona_id="p")))
            assert await resolve_persona(host, ROOM) == ("p", "")

    asyncio.run(run())


def test_c09_final_merged_turn_stays_bounded(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            for i, ch in enumerate("甲乙丙"):
                await s.enter(str(i), text=ch * 4000, immediate=False)
            await s.core.debounce.flush_session(ROOM)
            text = s.contexts[0].trigger_text
            assert text == s.decisions[0].text == s.core._sessions[ROOM].dag.nodes["2"].text
            assert len(text) <= 8000 and text.startswith("甲") and text.endswith("丙")

    asyncio.run(run())


def test_c10_c11_actual_cap_and_single_input_replay(tmp_path):
    async def run():
        for restart in (False, True):
            async with scene(tmp_path) as s:
                core = s.core
                if restart:
                    sync_runtime_tuning(core, load_full_core_config(core))
                else:
                    cfg = save_full_core_config(core, {"debounce_seconds": 2, "debounce_extended_cooldown": 5,
                                                       "debounce_max_cap": 3})
                    assert any(item["code"] == "debounce_cap" for item in compute_config_warnings(core.config, cfg))
                assert core.debounce.max_cap == 3
                for i, (text, ms) in enumerate([("帮我看看今天天气怎么样？", 350), ("我刚才想说因为", 3000)]):
                    await s.enter(f"{restart}-{i}", text=text, immediate=False)
                    slot = next(iter(core.debounce._slots.values()))
                    assert round(1000 * (slot.due_at - slot.start_time)) == ms
                    replay = await run_turn_replay(core, {"umo": ROOM, "text": text, "explicit_mention": True,
                                                          "draft_config": {"direct_tail_seconds": 2.0}})
                    assert replay["current"]["debounce_ms"] == replay["draft"]["debounce_ms"] == ms
                    await core.debounce.discard_user(ROOM, "a")
                save_group_profile(core, "g", umo=ROOM, debounce_seconds=0.2)
                replay = await run_turn_replay(core, {"umo": ROOM, "text": "几点开会？", "explicit_mention": True})
                assert replay["current"]["debounce_ms"] == 200
                save_group_profile(core, "g", umo=ROOM, debounce_seconds=2)

    asyncio.run(run())


def test_c12_receipt_is_observable_while_second_plan_generates(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            release = asyncio.Event()
            blocked = asyncio.Event()
            mem = DynamicsMemoryRuntime(tmp_path / "memory.db", hub=s.core.hub)
            mem.config.update(enable_vectors=False, enable_rerank=False, impression_enabled=False)

            async def generate(ctx, decision):
                if ctx.sender_id == "b":
                    blocked.set()
                    await release.wait()
                return "答复" + ctx.sender_id

            s.core._reply_generator = generate
            await s.enter("a1", user="a", immediate=False, dispatch_async=True)
            await s.enter("b1", user="b", immediate=False, dispatch_async=True)
            task = asyncio.create_task(s.core.debounce.flush_session(ROOM))
            try:
                await asyncio.wait_for(blocked.wait(), 3)
                assert [ev.reply_text for ev in s.events] == ["答复a"]
                assert mem.store.fetchone("SELECT text FROM evidence WHERE role='assistant'")["text"] == "答复a"
            finally:
                release.set()
                await task
                mem.dispose()
            assert [ev.reply_text for ev in s.events] == ["答复a", "答复b"]

    asyncio.run(run())
