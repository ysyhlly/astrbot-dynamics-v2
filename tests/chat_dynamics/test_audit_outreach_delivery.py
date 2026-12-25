"""W01, W03. Exercise Core -> World with a local sender and deliberately lost acknowledgements."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
from test_autonomy_live_regressions import OTHER, PID, UMO, Scene
from test_reading_openers import GOOD, prepare

from chat_dynamics.sdk.growth import SCHEDULER_RECEIPT
from chat_dynamics.services.autonomy_delivery import draft_and_send
from chat_dynamics.services.autonomy_gate import candidate_groups, local_day


@pytest.mark.parametrize("stage", ["generation", "pacing", "second_segment", "multi_target", "control"])
def test_reading_is_rechecked_at_the_actual_delivery_boundary(tmp_path, stage):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            iid = s.decision["intent_id"]

            def unsubscribe():
                assert "已暂停" in s.world.commands.cmd_horizons_opt_out(scope_key=UMO)

            if stage == "generation":
                s.on_draft = unsubscribe
            if stage == "pacing":
                s.on_wait = unsubscribe
            checks = []
            if stage in {"second_segment", "multi_target"}:
                if stage == "multi_target":
                    s.world.store.execute("UPDATE outreach_intents SET target_umos_json=?,audience_scope='free' "
                                          "WHERE intent_id=?", (json.dumps([UMO, OTHER]), iid))
                # Real reading openers normally merge into one bubble. Exercise the
                # same before_segment contract twice, as for a later attachment.
                async def partial(**kwargs):
                    guard = kwargs["before_segment"]
                    checks.append(await guard())
                    unsubscribe()
                    checks.append(await guard())
                    return {"sent": checks[0], "sent_at": time.time(), "platform_msg_ids": ["first"],
                            "segments": ["已确认首段"]}

                s.sched.send_proactive_outreach = partial
            report = await s.run()
            if stage == "control":
                assert report["action"] == "speak" and len(s.captured) == 1
                assert s.ledger.get(iid)["status"] == "sent"
            elif stage in {"second_segment", "multi_target"}:
                assert checks == [True, False]
                assert report["draft_text"] == "已确认首段"
                assert s.ledger.get(iid)["status"] == "sent"
                assert s.ledger.get(iid)["sent_umo"] == UMO
            else:
                assert report["action"] == "stay" and report["reason"] != "cycle_error"
                assert not s.captured and not s.svc.repo.pending_outcomes_for_umo(UMO)
                assert not s.core.fetchone("SELECT * FROM autonomy_quota")
                assert s.ledger.get(iid)["status"] in {"dropped", "cancelled"}
        finally:
            await s.close()

    asyncio.run(run())


def lose_mark(s, *, after_commit=False):
    original = s.svc._call

    async def intercept(method, path, **kw):
        if (kw.get("body") or {}).get("action") == "mark_sent":
            if after_commit:
                await original(method, path, **kw)
            return None
        return await original(method, path, **kw)

    s.svc._call = intercept
    return original


def test_only_live_candidates_can_retire_a_newly_disallowed_reading(tmp_path):
    async def run():
        s = Scene(tmp_path, mode="shadow")
        try:
            prepare(s)
            iid = s.decision["intent_id"]
            original = s.ledger.get(iid)
            s.world.horizons.proactive_enabled = False
            assert not await s.svc._list_intents(PID)
            assert s.ledger.get(iid) == original
            s.sched.runtime_tuning.update(autonomy_mode="live")
            assert not await s.svc._list_intents(PID)
            s.world.horizons.proactive_enabled = True
            assert not await s.svc._list_intents(PID)
            assert s.ledger.get(iid)["status"] == "cancelled"
        finally:
            await s.close()

    asyncio.run(run())


def expire_lease(s, iid):
    s.world.store.execute("UPDATE outreach_intents SET claimed_at=? WHERE intent_id=?",
                          (time.time() - 301, iid))


@pytest.mark.parametrize("failure", ["lost_write", "lost_response", "already_recovered", "expired", "pruned"])
def test_no_reworded_replay_after_restart_and_lost_mark(tmp_path, failure):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            iid = s.decision["intent_id"]
            lose_mark(s, after_commit=failure == "lost_response")
            report = await s.run()
            assert report["action"] == "speak" and len(s.captured) == 1
            assert not report["decision"]["intent_settled"]
            cid = report["cycle_id"]
            receipt = s.svc.repo.pending_outcomes_for_umo(UMO)[0]
            sent = receipt["sent_at"]
            s.core.record_decision_snapshot(umo=UMO, msg_id="answer", user_id="member", sender_name="甲",
                                            trigger_text="我也常去小店", reply_to_id="platform-1", created_at=sent + 10)
            expire_lease(s, iid)
            if failure == "already_recovered":
                assert s.ledger.recover_stale_claims() == 1
            if failure == "expired":
                assert s.ledger.expire_due(PID, now=sent + 10000) == 1
            if failure == "pruned":
                s.svc.repo.prune_cycles(now=sent + 90000, retention_days=1)
        finally:
            await s.close()

        s = Scene(tmp_path)
        try:
            s.sched.runtime_tuning.update(autonomy_min_gap_minutes=15)
            s.now = sent + 31 * 60
            s.decision = {"action": "speak", "intent_id": iid, "group_id": "101"}
            s.draft = "说到踏实的饭，我喜欢巷口那碗热汤面，你们喜欢什么家常菜？"
            await s.run()
            assert not s.captured
            item = s.ledger.get(iid)
            assert item["status"] == "sent" and item["sent_umo"] == UMO
            assert item["sent_at"] == pytest.approx(sent, abs=0.0001, rel=0)
            rows = s.core.fetchall("SELECT * FROM autonomy_outcomes WHERE intent_id=?", (iid,))
            assert len(rows) == 1 and rows[0]["outcome"] == "replied"
            assert json.loads(rows[0]["detail_json"])["intent_settled"] is True
            if failure != "pruned":
                assert s.svc.repo.get_cycle(cid)["decision"]["intent_settled"] is True
            assert s.svc.repo.quota(UMO, local_day("Asia/Shanghai", sent))["sent"] == 1
            assert iid not in {it["intent_id"] for it in await s.svc._list_intents(PID)}
        finally:
            await s.close()

    asyncio.run(run())


def test_durable_core_receipt_vetoes_direct_send_even_while_world_is_unavailable(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            original = lose_mark(s)
            first = await s.run()
            iid = first["intent_id"]
            sent = s.svc.repo.pending_outcomes_for_umo(UMO)[0]["sent_at"]
            expire_lease(s, iid)
            assert s.ledger.recover_stale_claims() == 1
            s.sched.runtime_tuning.update(autonomy_min_gap_minutes=15)
            now = sent + 1860
            await s.svc._resolve_due_outcomes(now)
            assert not await s.svc._list_intents(PID)
            world = await s.svc._get_world_state(PID)
            groups = candidate_groups(s.sched, s.svc.repo, PID, tuning=s.svc.tuning, now=now, clock=world["clock"])
            group = next(g for g in groups if g["umo"] == UMO)
            stale = s.ledger.get(iid)
            assert s.world.api.autonomy_api._with_evidence(stale, PID)
            report = await draft_and_send(s.svc, pid=PID, mode="live", group=group, ws=world, cycle_id="second",
                                          now=now, started_mono=time.monotonic(), decision=s.decision, target=stale)
            assert report["action"] == "stay" and report["llm_calls"] == 0
            assert len(s.captured) == 1
            s.svc._call = original
            await s.svc._resolve_due_outcomes(now + 60)
            assert s.ledger.get(iid)["status"] == "sent"
        finally:
            await s.close()

    asyncio.run(run())


def test_repair_requires_matching_scope_and_must_not_take_over_a_different_lease(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            iid = s.decision["intent_id"]
            api = s.world.api.autonomy_api
            body = {"action": "mark_sent", "intent_id": iid, "persona_id": PID, "umo": UMO,
                    "claimed_by": "original", "sent_at": time.time(), "for_autonomy": True}
            assert s.ledger.claim(iid, "original")
            expire_lease(s, iid)
            assert s.ledger.recover_stale_claims() == 1
            for kw in ({"receipt": "SCHEDULER_RECEIPT"}, {}, {"receipt": True}):
                assert not (await api.mutate_intent(body=body, **kw))["ok"]
            for bad in ({"persona_id": "different"}, {"umo": OTHER}, {"umo": "demo:FriendMessage:5"}):
                assert not (await api.mutate_intent(body={**body, **bad}, receipt=SCHEDULER_RECEIPT))["ok"]
            assert s.ledger.claim(iid, "new_lease")
            assert not (await api.mutate_intent(body=body, receipt=SCHEDULER_RECEIPT))["ok"]
            assert s.ledger.get(iid)["claimed_by"] == "new_lease"
            expire_lease(s, iid)
            # An abandoned replacement claim cannot deadlock the original receipt.
            assert (await api.mutate_intent(body=body, receipt=SCHEDULER_RECEIPT))["ok"]
            assert s.ledger.recover_stale_claims() == 0
            assert (await api.mutate_intent(body=body, receipt=SCHEDULER_RECEIPT))["ok"]
            assert not (await api.mutate_intent(body={**body, "umo": OTHER}, receipt=SCHEDULER_RECEIPT))["ok"]
            assert s.ledger.get(iid)["sent_umo"] == UMO
        finally:
            await s.close()

    asyncio.run(run())


def test_legacy_receipt_survives_pruning_and_recovery_skips_only_known_deliveries(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            original = lose_mark(s)
            first = await s.run()
            iid = first["intent_id"]
            expire_lease(s, iid)
            # Prior Core versions persisted intent_settled only in the cycle.
            s.core.execute("UPDATE autonomy_outcomes SET detail_json=json_remove(detail_json, "
                           "'$.intent_settled','$.persona_id')")
            other = s.ledger.create(PID, topic="另一条未投递的意图", target_umo=OTHER)
            assert s.ledger.claim(other["intent_id"], "abandoned")
            expire_lease(s, other["intent_id"])
            check = await s.world.api.autonomy_api.mutate_intent(body={
                "action": "check", "claimed_by": "abandoned", "intent_id": other["intent_id"],
                "persona_id": PID, "for_autonomy": True,
            })
            assert not check["ok"]
            s.sched.runtime_tuning.update(autonomy_min_gap_minutes=15)
            s.now += 1860
            s.decision = {"action": "stay"}
            await s.run()
            assert s.ledger.get(iid)["status"] == "claimed"
            assert s.ledger.get(iid)["fail_count"] == 0
            assert s.ledger.get(other["intent_id"])["status"] == "pending"
            assert s.ledger.get(other["intent_id"])["fail_count"] == 1
            assert len(s.captured) == 1
            s.svc.repo.prune_cycles(now=s.now + 90000, retention_days=1)
            s.svc._call = original
            await s.svc._resolve_due_outcomes(s.now + 92000)
            assert s.ledger.get(iid)["status"] == "sent"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["before_commit", "lost_commit_response", "persistent_local_fault"])
def test_core_write_failure_retries_bookkeeping_only(tmp_path, failure):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            calls = []
            record = s.svc.repo.record_delivery

            def flaky_record(*args, **kwargs):
                calls.append(args[0])
                if failure == "lost_commit_response":
                    record(*args, **kwargs)
                    if len(calls) == 1:
                        raise sqlite3.OperationalError("lost commit acknowledgement")
                elif failure == "persistent_local_fault" or len(calls) == 1:
                    raise sqlite3.OperationalError("receipt unavailable")
                else:
                    record(*args, **kwargs)

            s.svc.repo.record_delivery = flaky_record
            result = await s.run()
            iid = s.decision["intent_id"]
            assert len(s.captured) == 1 and 1 <= len(calls) <= 2
            assert s.ledger.get(iid)["status"] == "sent"
            assert result["action"] == "speak", result
            if failure == "persistent_local_fault":
                assert result["decision"]["local_receipt_missing"]
                assert not s.svc.repo.pending_outcomes_for_umo(UMO)
            else:
                rows = s.svc.repo.pending_outcomes_for_umo(UMO)
                assert len(rows) == 1 and rows[0]["intent_id"] == iid
                day = json.loads(rows[0]["detail_json"])["day"]
                assert s.svc.repo.quota(UMO, day)["sent"] == 1
            assert not await s.svc._list_intents(PID)
        finally:
            await s.close()

    asyncio.run(run())


def test_recover_from_journal_when_both_receipt_writes_were_unavailable(tmp_path):
    async def run():
        s = Scene(tmp_path)
        try:
            prepare(s)
            s.draft = GOOD
            lose_mark(s)

            def unavailable(*args, **kw):
                raise sqlite3.OperationalError("simulated outcomes failure")

            s.svc.repo.add_outcome = unavailable
            sent = await s.run()
            iid = sent["intent_id"]
            assert len(s.captured) == 1 and sent["action"] == "speak"
            assert "_pending_receipt" not in sent["decision"]
            assert "platform-1" not in json.dumps(s.svc.repo.export_cycles(PID))
            assert not s.svc.repo.pending_outcomes_for_umo(UMO)
            expire_lease(s, iid)
            assert s.ledger.recover_stale_claims() == 1
        finally:
            await s.close()
        s = Scene(tmp_path)
        try:
            assert not await s.svc._list_intents(PID)
            await s.svc._resolve_due_outcomes(time.time() + 120)
            row = s.svc.repo.pending_outcomes_for_umo(UMO)[0]
            details = json.loads(row["detail_json"])
            assert row["intent_id"] == iid and details["platform_msg_ids"] == ["platform-1"]
            assert s.svc.repo.quota(UMO, details["day"])["sent"] == 1
            assert s.ledger.get(iid)["status"] == "sent"
            assert not s.core.fetchone("SELECT 1 FROM autonomy_cycles WHERE decision_json LIKE '%_pending_receipt%'")
            assert not s.captured
        finally:
            await s.close()

    asyncio.run(run())
