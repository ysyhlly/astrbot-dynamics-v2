"""Local Core/World acceptance tests for W01, W02, W03, W05 and W07."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_audit_outreach_feedback import refusal, send_work
from test_autonomy_growth import REV, Trial
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene
from test_reading_openers import GOOD, QUESTION, TOPIC

from chat_dynamics.sdk.growth import SCHEDULER_RECEIPT
from chat_dynamics.services import autonomy_feedback, autonomy_postscript
from chat_dynamics.services.autonomy_group_profile import feedback_counts, refresh_profile
from chat_dynamics.services.growth_context import GOALS
from chat_dynamics.store import autonomy_store
from dynamics_world.models import ReadingNote


def result(s, row):
    return s.core.fetchone("SELECT * FROM autonomy_outcomes WHERE cycle_id=?", (row["cycle_id"],))


@pytest.mark.parametrize("stage", ["generation", "pacing", "control"])
def test_closed_discussion_never_reaches_the_sender(tmp_path, stage):
    async def run():
        s = Scene(tmp_path)
        try:
            note = s.world.store.save_note(ReadingNote(persona_id=PID, title="美食手记"))
            s.world.horizons._materialize_approved_proposal(
                PID, note, {"discussion_questions": [{"topic": TOPIC, "question": QUESTION}]},
                group_id="101", target_umo=UMO,
            )
            item, = s.ledger.list(PID)
            tid = item["payload"]["topic_id"]
            s.decision = {"action": "speak", "group_id": "101", "intent_id": item["intent_id"]}
            s.draft = GOOD
            if stage == "generation":
                s.on_draft = lambda: s.world.store.delete_discussion(tid)
            if stage == "pacing":
                s.on_wait = lambda: s.world.store.update_discussion(tid, status="used")
            report = await s.run()
            if stage == "control":
                assert report["action"] == "speak" and len(s.captured) == 1
                s.world.store.delete_discussion(tid)
                assert s.ledger.get(item["intent_id"])["status"] == "sent"
            else:
                assert report["action"] == "stay" and report["reason"] != "cycle_error"
                assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
                assert s.ledger.get(item["intent_id"])["status"] == "cancelled"
                assert not s.core.fetchone("SELECT * FROM autonomy_quota")
        finally:
            await s.close()

    asyncio.run(run())


def reply(s, row, text="继续讲吧", **kwargs):
    s.core.record_decision_snapshot(umo=UMO, msg_id="comment", user_id="reader", sender_name="乙",
                                    trigger_text=text, reply_to_id="platform-1", explicit_reply_to_bot=True,
                                    created_at=row["sent_at"] + 10, **kwargs)


@pytest.mark.parametrize("kind", ["opening", "followup", "pruned"])
def test_quoted_stop_before_snapshot_is_one_room_one_receipt(tmp_path, kind):
    async def run():
        s = Scene(tmp_path)
        try:
            if kind == "followup":
                s.cue()
                s.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
                s.draft = "上次那台电脑修好了吗？"
            assert (await s.run())["action"] == "speak"
            row, = s.svc.repo.pending_outcomes_for_umo(UMO)
            at = row["sent_at"]
            day = json.loads(row["detail_json"])["day"]
            if kind == "pruned":
                s.svc.repo.prune_cycles(now=at + 90000, retention_days=1)
            for overrides in ({"reply_id": "other"}, {"umo": OTHER, "gid": "102"}, {"pid": "another"}):
                await autonomy_feedback.stop_on_quote(s.svc, refusal(at + 2, **overrides))
            event = refusal(at + 4)
            event.metadata["mentioned_ids"] = ["other-reader"]
            await autonomy_feedback.stop_on_quote(s.svc, event)
            assert result(s, row)["outcome"] == "pending"
            assert await s.sched.ingest_message(
                umo=UMO, group_id="101", user_id="reader", sender_name="乙", text="别再问了", persona_id=PID,
                timestamp=at + 10, msg_id="refusal", reply_to_id="platform-1",
            )
            stopped = result(s, row)
            assert not s.core.fetchone("SELECT 1 FROM decision_snapshots WHERE msg_id='refusal'")
            assert stopped["outcome"] == "negative" and "stop_settled" not in stopped["detail_json"]
            assert s.svc.repo.quota(UMO, day)["ignore_streak"] >= 2
            assert not s.svc.repo.quota(OTHER, day)["ignore_streak"]
            await autonomy_feedback.stop_on_quote(s.svc, refusal(at + 15))
            await s.svc._resolve_due_outcomes(row["window_ends_at"] + 1)
            assert result(s, row) == stopped
            assert len(s.captured) == 1 and not s.svc.repo.unsettled_stops()
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("words", [
    "我没说别再发了，继续吧", "他说别再发了是什么意思", "“别再发了”怎么翻译？", "别再发了，换个话题吧",
    "能解释一下别再问了吗", "不是让你别再分享，继续呀",
])
def test_ambiguous_quotes_do_not_retract_work_at_ingress_or_close(tmp_path, words):
    async def run():
        s = Trial(tmp_path)
        try:
            row = await send_work(s)
            event = refusal(row["sent_at"] + 10)
            event.text = words
            await autonomy_feedback.stop_on_quote(s.svc, event)
            assert result(s, row)["outcome"] == "pending"
            reply(s, row, words)
            await s.svc._resolve_due_outcomes(row["window_ends_at"] + 1)
            assert result(s, row)["outcome"] == "replied"
            assert s.goal()["visibility"] == "conversation" and not s.goal()["share_blocked"]
            assert not s.world.store.fetchone("SELECT 1 FROM autonomy_events WHERE event_id LIKE 'stop_%'")
        finally:
            await s.close()

    asyncio.run(run())


def test_manual_step_only_consumes_selected_personas_due_postscripts(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            other_pid = "demo-two"
            s.seed(OTHER, "102", s.now - 1200, other_pid)
            s.world.clock.transition(other_pid, state="awake", activity_code="resting", quiet_hours="00:00-00:00")
            for room, pid in [(UMO, PID), (OTHER, other_pid)]:
                event = SimpleNamespace(umo=room, group_id=room[-3:], persona_id=pid, timestamp=s.now - 60,
                                        reply_text="对了，刚才忘了说，汤面还差一点", metadata={})
                autonomy_postscript.on_reply_sent(s.svc, event)
                s.svc._postscripts[room]["due_at"] = s.now - 1
            original = dict(s.svc._postscripts[OTHER])
            s.draft = "对了，汤面还要撒一小把葱花"
            s.svc._run_cycle = AsyncMock()
            ov = await s.hub.panel.dispatch("GET", "/api/dynamics/core/autonomy/overview")
            rooms = {p["persona_id"]: p["rooms"] for p in ov["personas"]}
            assert rooms == {PID: [UMO], other_pid: [OTHER]}
            data = await s.hub.panel.dispatch("POST", "/api/dynamics/core/autonomy/run_now",
                                              body={"persona_id": PID, "mode": "live", "rooms": [UMO]})
            assert data["result"]["ran"] == [PID]
            post, = data["result"]["postscripts"]
            assert post["umo"] == UMO and post["action"] == "speak" and post["persona_id"] == PID
            assert s.svc._postscripts == {OTHER: original}
            assert len(s.prompts) == 1 and [m["umo"] for m in s.captured] == [UMO]
            assert not s.svc.repo.list_cycles(other_pid)["items"]
            s.draft = "对了，汤面用骨头熬的汤底更香。"
            await s.svc.step(now=s.now + 2)
            assert not s.svc._postscripts and [m["umo"] for m in s.captured] == [UMO, OTHER]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["delayed", "lost_success", "explicit_false", "withdraw", "revise", "missing"])
def test_delayed_work_feedback_is_idempotent_after_snapshot_and_journal_pruning(tmp_path, failure):
    async def run():
        s = Trial(tmp_path)
        try:
            original = s.svc._call
            failed = []
            active = True

            async def intercept(method, path, **kwargs):
                action = (kwargs.get("body") or {}).get("action")
                if active and action == "mark_sent" and failure in {"delayed", "missing"}:
                    return None
                if active and action == "outcome":
                    if failure == "lost_success":
                        failed.append(await original(method, path, **kwargs))
                        return None
                    if failure == "explicit_false":
                        return {"ok": False}
                return await original(method, path, **kwargs)

            s.svc._call = intercept
            row = await send_work(s)
            reply(s, row)
            iid, end = row["intent_id"], row["window_ends_at"]
            target = dict(persona_id=PID, umo=UMO, action="outcome", intent_id=iid, outcome="replied", work_revision=1)
            if failure == "delayed":
                assert (await original("POST", GOALS, body=target, receipt=SCHEDULER_RECEIPT))["status"] == "retry"
            if failure == "missing":
                s.world.store.delete_outreach(iid)
            if failure in {"withdraw", "revise"}:
                s.book.commit(PID, UMO, {"thread_id": s.goal()["thread_id"], "revision": s.goal()["revision"],
                                         "event_id": "manual_change",
                                         **(REV if failure == "revise" else {"operation": "withdraw"})})
            s.svc._adjust_state = AsyncMock()
            await s.svc._resolve_due_outcomes(end + 1)
            if failure not in {"withdraw", "revise"}:
                assert result(s, row)["outcome"] == "pending"
                assert "继续讲吧" not in result(s, row)["detail_json"]
                assert feedback_counts(s.core)["scored"] == 0
            s.core.execute("DELETE FROM decision_snapshots")
            s.svc.repo.prune_cycles(retention_days=1, now=end + 90000)
            active = False
            await asyncio.gather(*(s.svc._resolve_due_outcomes(end + 90001) for _ in range(2)))
            calls = AsyncMock(wraps=original)
            s.svc._call = calls
            await s.svc._resolve_due_outcomes(end + 90002)
            calls.assert_not_awaited()
            assert not s.svc.repo.unsettled_intents() and not s.svc.repo.unsettled_stops()
            assert len(s.captured) == 1 and s.svc.repo.delivered_intents([iid]) == {iid}
            events = s.world.store.fetchall("SELECT * FROM autonomy_events WHERE operation='feedback'")
            stats = feedback_counts(s.core)
            assert stats["sent"] == 1 and stats["pending"] == 0
            if failure in {"withdraw", "revise", "missing"}:
                assert stats["invalid"] == 1 and not stats["scored"] and not events
                s.svc._adjust_state.assert_not_awaited()
            else:
                if failure == "lost_success":
                    assert failed == [{"ok": True, "status": "recorded"}]
                assert stats["replied"] == stats["scored"] == len(events) == 1
                assert events[0]["event_id"] == "fb_" + iid and events[0]["work_revision"] == 1
                s.svc._adjust_state.assert_awaited_once()
                assert (await original("POST", GOALS, body=target, receipt=SCHEDULER_RECEIPT))["status"] == "duplicate"
                for bad in ({"work_revision": 2}, {"umo": OTHER}, {"persona_id": "other"}):
                    ack = await original("POST", GOALS, body={**target, **bad}, receipt=SCHEDULER_RECEIPT)
                    assert ack == {"ok": False, "status": "invalid"}
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["intent", "feedback", "stop"])
def test_permanent_bridge_failure_exhausts_durable_budget(tmp_path, monkeypatch, stage):
    async def run():
        s = Trial(tmp_path)
        try:
            monkeypatch.setattr(autonomy_store, "MAX_RECEIPT_ATTEMPTS", 3)
            original = s.svc._call

            async def offline(method, path, **kwargs):
                action = (kwargs.get("body") or {}).get("action")
                if action == ("mark_sent" if stage == "intent" else "outcome"):
                    return {"ok": False}
                return await original(method, path, **kwargs)

            s.svc._call = offline
            row = await send_work(s)
            if stage == "stop":
                await autonomy_feedback.stop_on_quote(s.svc, refusal(row["sent_at"] + 1))
            for n in range(4):
                await s.svc._resolve_due_outcomes(row["window_ends_at"] + n)
            after = result(s, row)
            assert json.loads(after["detail_json"])[stage + "_settled"] == "exhausted"
            assert after["outcome"] == ("negative" if stage == "stop" else "invalid")
            assert not s.svc.repo.unsettled_intents() and not s.svc.repo.unsettled_stops()
            s.svc._call = AsyncMock()
            await s.svc._resolve_due_outcomes(row["window_ends_at"] + 100)
            s.svc._call.assert_not_awaited()
            assert len(s.captured) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_outreach_stats_come_from_receipts_including_silent_windows(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            repo, now = s.svc.repo, time.time()
            for idx, kind in enumerate(["no_activity"] * 3 + ["no_direct_response"] * 3 + ["replied"] * 2):
                cid = f"cycle-{idx}"
                repo.insert_cycle(cycle_id=cid, persona_id=PID, mode="live", started_at=now - 90000)
                repo.finish_cycle(cid, action="speak", umo=UMO)
                repo.add_outcome(cid, UMO, f"id-{idx}", now - 90000, now - 88000)
                repo.finish_outcome(cid, "replied" if kind == "replied" else "ignored",
                                    detail={"signal": kind}, now=now - 88000)
                if not idx:
                    empty = refresh_profile(s.sched, repo, UMO, now=now)
                    assert empty["sent_14d"] == 1 and not empty["scored_14d"] and not empty["last_outcome"]
            assert repo.prune_cycles(retention_days=1, now=now) == 8
            profile = refresh_profile(s.sched, repo, UMO, now=now)
            assert profile["attempts_14d"] == profile["sent_14d"] == 8
            assert profile["scored_14d"] == 5 and profile["reply_rate"] == 0.4
            stats = (await s.hub.panel.dispatch("GET", "/api/dynamics/core/autonomy/overview"))["stats"]
            assert not stats["cycles"] and stats["speak_live"] == 8
            assert stats["outcomes_scored"] == 5 and stats["outcomes_replied"] == 2
            assert stats["outcomes_no_activity"] == stats["outcomes_no_direct_response"] == 3
            assert stats["outcomes_negative"] == 0
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("recorded", [False, True])
def test_old_prematurely_closed_feedback_can_be_verified_without_recounting(tmp_path, recorded):
    async def run():
        s = Trial(tmp_path)
        try:
            row = await send_work(s)
            if recorded:
                assert s.book.response(PID, UMO, row["intent_id"], "replied", time.time())
            s.svc.repo.finish_outcome(row["cycle_id"], "replied", now=row["window_ends_at"],
                                      detail={"signal": "quoted_id"})
            s.svc.repo.prune_cycles(retention_days=1, now=row["sent_at"] + 90000)
            before = feedback_counts(s.core)
            s.svc._adjust_state = AsyncMock()
            await s.svc._resolve_due_outcomes(row["sent_at"] + 90001)
            assert feedback_counts(s.core) == before
            assert len(s.world.store.fetchall("SELECT * FROM autonomy_events WHERE operation='feedback'")) == 1
            s.svc._adjust_state.assert_not_awaited()
            s.svc._call = AsyncMock()
            await s.svc._resolve_due_outcomes(row["sent_at"] + 90002)
            s.svc._call.assert_not_awaited()
        finally:
            await s.close()

    asyncio.run(run())
