"""W02 and W05. Negative outcomes of real sends outlive mode switches and lost acknowledgements."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from test_autonomy_growth import NEW, WRITE, Trial
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene

from chat_dynamics.sdk import TurnEvent
from chat_dynamics.services import autonomy_feedback, autonomy_life
from chat_dynamics.services.autonomy_gate import candidate_groups, local_day
from chat_dynamics.services.growth_context import GOALS

OFFER = {"operation": "offer", "proactive": True, "reason": "今天想分享小桥碑文"}


async def send_work(s):
    await s.drive(NEW)
    await s.work(WRITE)
    await s.work(OFFER)
    item = s.ledger.list(PID)[0]
    s.decision = {"action": "speak", "intent_id": item["intent_id"], "group_id": "101"}
    s.draft = WRITE["text"]
    s.now = time.time() + 3
    s.sched.runtime_tuning["autonomy_growth_interval_hours"] = 48
    await s.run()
    assert len(s.captured) == 1
    assert s.goal()["visibility"] == "conversation" and not s.goal()["share_blocked"]
    return s.svc.repo.pending_outcomes_for_umo(UMO)[0]


def refusal(at, *, reply_id="platform-1", umo=UMO, gid="101", sender="reader", pid=PID):
    return TurnEvent(umo, gid, sender, "乙", "别再发了", timestamp=at, persona_id=pid,
                     metadata={"reply_to_id": reply_id})


def snapshot(s, at):
    s.core.record_decision_snapshot(umo=UMO, msg_id="stop", user_id="reader", sender_name="乙",
                                    trigger_text="别再发了", reply_to_id="platform-1",
                                    explicit_reply_to_bot=True, created_at=at)


def assert_stopped(s, row):
    assert s.goal()["visibility"] == "private" and s.goal()["share_blocked"] == 1
    assert s.world.store.fetchone("SELECT count(*) n FROM autonomy_events WHERE event_id=?",
                                  ("stop_" + row["intent_id"],))["n"] == 1
    current = s.core.fetchone("SELECT * FROM autonomy_outcomes WHERE cycle_id=?", (row["cycle_id"],))
    assert current["outcome"] == "negative"
    detail = json.loads(current["detail_json"])
    assert detail["signal"] == "quoted_id" and detail["stop_settled"] is True
    assert "别再发了" not in current["detail_json"]


@pytest.mark.parametrize("mode", ["live", "shadow", "off"])
@pytest.mark.parametrize("path", ["ingress", "window", "after_window"])
def test_real_delivery_stop_is_independent_of_current_mode(tmp_path, mode, path):
    async def run():
        s = Trial(tmp_path)
        try:
            row = await send_work(s)
            at = row["sent_at"]
            s.sched.runtime_tuning.update(autonomy_mode=mode)
            s.svc._call_llm = AsyncMock(side_effect=AssertionError("No generation while settling receipts"))
            if path == "window":
                snapshot(s, at + 10)
                s.svc.repo.set_runtime(PID, next_due_at=at + 7200, now=at)
                await s.svc.step(now=at + 1860, only_persona=PID)
            else:
                if path == "after_window":
                    await s.svc._resolve_due_outcomes(at + 1850)
                event = refusal(at + (3700 if path == "after_window" else 10))
                await s.sched.ingest_message(umo=UMO, group_id="101", user_id=event.sender_id, sender_name="乙",
                                             text=event.text, persona_id=PID, timestamp=event.timestamp,
                                             msg_id="stop", reply_to_id="platform-1")
            assert_stopped(s, row)
            s.sched.runtime_tuning.update(autonomy_mode="live")
            await autonomy_feedback.stop_on_quote(s.svc, refusal(at + 3900))
            await s.svc._resolve_due_outcomes(at + 4100)
            assert_stopped(s, row)
            assert len(s.captured) == 1
            s.svc._call_llm.assert_not_awaited()
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("lost", ["before", "after", "rejected", "legacy", "mark_sent", "pruned"])
def test_stop_retry_is_durable_without_chat_text_or_another_quote(tmp_path, lost):
    async def run():
        s = Trial(tmp_path)
        try:
            original = s.svc._call

            async def disconnect(method, path, **kw):
                action = (kw.get("body") or {}).get("action")
                if lost == "mark_sent" and action == "mark_sent":
                    return None
                if path == GOALS and action == "outcome":
                    if lost == "after":
                        await original(method, path, **kw)
                    return {"ok": False} if lost == "rejected" else None
                return await original(method, path, **kw)

            s.svc._call = disconnect
            row = await send_work(s)
            s.sched.runtime_tuning.update(autonomy_mode="shadow")
            at = row["sent_at"]
            if lost == "legacy":
                # Shape left by an old shadow settlement, already terminal in Core.
                s.core.execute("UPDATE autonomy_outcomes SET outcome='negative',outcome_at=?,"
                               "detail_json=json_set(detail_json,'$.signal','quoted_id')", (at + 10,))
            elif lost in {"rejected", "pruned"}:
                snapshot(s, at + 10)
                if lost == "pruned":
                    s.svc.repo.prune_cycles(now=at + 90000, retention_days=1)
                await s.svc._resolve_due_outcomes(at + 1900)
            else:
                await autonomy_feedback.stop_on_quote(s.svc, refusal(at + 10))
            if lost != "legacy":
                saved = s.core.fetchone("SELECT outcome,detail_json FROM autonomy_outcomes")
                assert saved["outcome"] == "negative"
                assert json.loads(saved["detail_json"])["stop_settled"] is False
                assert s.svc.repo.quota(UMO, json.loads(row["detail_json"])["day"])["ignore_streak"] >= 2
                # Retry relies on receipt metadata, not a retained cycle, snapshot or raw message.
                s.core.execute("DELETE FROM decision_snapshots")
                s.svc.repo.prune_cycles(now=at + 90000, retention_days=1)
            assert bool(s.goal()["share_blocked"]) == (lost == "after")
        finally:
            await s.close()

        s = Trial(tmp_path)
        try:
            s.sched.runtime_tuning.update(autonomy_mode="shadow")
            await s.svc._resolve_due_outcomes(at + 92000)
            assert_stopped(s, row)
            calls = AsyncMock(wraps=s.svc._call)
            s.svc._call = calls
            await s.svc._resolve_due_outcomes(at + 94000)
            calls.assert_not_awaited()
            assert not s.captured
        finally:
            await s.close()

    asyncio.run(run())


def test_shadow_cannot_forge_work_or_retract_another_room(tmp_path):
    async def run():
        s = Trial(tmp_path)
        try:
            row = await send_work(s)
            s.sched.runtime_tuning.update(autonomy_mode="shadow", peer_bot_ids=["bot-peer"], autonomy_groups=[])
            at = row["sent_at"] + 10
            for overrides in ({"umo": OTHER, "gid": "102"}, {"pid": "other"}, {"sender": "bot-peer"},
                              {"sender": "bot"}, {"reply_id": "wrong"}, {"gid": "102"}):
                await autonomy_feedback.stop_on_quote(s.svc, refusal(at, **overrides))
            assert not s.goal()["share_blocked"]
            s.core.execute("UPDATE autonomy_cycles SET mode='shadow' WHERE cycle_id=?", (row["cycle_id"],))
            await autonomy_feedback.stop_on_quote(s.svc, refusal(at))
            snapshot(s, at)
            await s.svc._resolve_due_outcomes(at + 1900)
            assert not s.goal()["share_blocked"]
            assert not s.world.store.fetchone("SELECT 1 FROM autonomy_events WHERE operation='feedback'")
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("path", ["immediate", "window", "legacy_day", "timezone_fallback", "late_positive"])
def test_stop_uses_persona_send_day_and_does_not_poison_tomorrow(tmp_path, path):
    async def run():
        s = Scene(tmp_path)
        try:
            repo = s.svc.repo
            s.sched.runtime_tuning.update(autonomy_min_gap_minutes=15, autonomy_ignore_streak_limit=3,
                                         autonomy_groups=["101"])
            sent = datetime(2026, 12, 1, 17, tzinfo=timezone.utc).timestamp()
            s.seed(UMO, "101", sent - 2000)
            day = local_day("UTC", sent)
            tomorrow = local_day("UTC", sent + 8 * 3600)
            assert day != tomorrow == local_day("Asia/Shanghai", sent)
            repo.insert_cycle(cycle_id="local", persona_id=PID, started_at=sent, mode="live")
            repo.finish_cycle("local", umo=UMO, intent_id="life", action="speak", finished_at=sent,
                              decision_json={"life_event": "event", "life_operation": "life_water"})
            detail = {"platform_msg_ids": ["platform-1"], "day": day, "timezone": "UTC"}
            if path == "legacy_day":
                detail.pop("timezone")
            if path == "timezone_fallback":
                detail.pop("day")
            repo.add_outcome("local", UMO, "life", sent, sent + 1800, detail=detail)
            repo.bump_quota(UMO, day, now=sent, sent=1, attempts=1)
            if path == "late_positive":
                repo.add_outcome("older", UMO, "previous", sent - 1000, sent + 800,
                                 detail={"platform_msg_ids": ["earlier"], "day": day})
                s.core.record_decision_snapshot(umo=UMO, msg_id="good", user_id="member", sender_name="甲",
                                                trigger_text="真不错", reply_to_id="earlier", created_at=sent - 999)
            if path == "window":
                snapshot(s, sent + 10)
                await s.svc._resolve_due_outcomes(sent + 1900)
            else:
                await autonomy_feedback.stop_on_quote(s.svc, refusal(sent + 10))
            await autonomy_feedback.stop_on_quote(s.svc, refusal(sent + 2000))
            await s.svc._resolve_due_outcomes(sent + 2100)
            if path == "late_positive":
                assert s.core.fetchone("SELECT outcome FROM autonomy_outcomes WHERE cycle_id='older'")["outcome"] == "replied"
            assert repo.quota(UMO, day)["ignore_streak"] == 3
            assert repo.quota(UMO, tomorrow)["ignore_streak"] == 0
            assert not candidate_groups(s.sched, repo, PID, tuning=s.svc.tuning, now=sent + 3600,
                                        clock={"timezone": "UTC"})
            next_day = candidate_groups(s.sched, repo, PID, tuning=s.svc.tuning, now=sent + 8 * 3600,
                                        clock={"timezone": "UTC"})
            assert [room["umo"] for room in next_day] == [UMO]
            assert autonomy_life.excluded(s.svc, PID, "life_water", sent + 8 * 3600) == {UMO}
            assert not autonomy_life.excluded(s.svc, PID, "life_cook", sent + 8 * 3600)
        finally:
            await s.close()

    asyncio.run(run())
