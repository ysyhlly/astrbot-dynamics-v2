"""W01 and R05. Use real World routes, upgrades and opt-out commands on temporary stores."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing

import pytest

from chat_dynamics.sdk import reset_hub
from dynamics_world.models import ReadingNote
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.intent_manager import IntentManager
from dynamics_world.store import WorldSQLiteStore
from dynamics_world.store.schema import SCHEMA_SQL, SCHEMA_V2_SQL, SCHEMA_V3_SQL, SCHEMA_V4_SQL

PID = "sample"
ROOM = "demo:GroupMessage:101"
OTHER = "demo:GroupMessage:102"


@pytest.fixture
def world(tmp_path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    try:
        yield rt
    finally:
        rt.dispose()
        reset_hub()


def offer(world, target=ROOM, topic="海鸥", *, pid=PID, title="白沙滩"):
    note = world.store.save_note(ReadingNote(persona_id=pid, title=title, digest="潮汐", creator="Aster"))
    world.horizons._materialize_approved_proposal(
        pid, note, {"discussion_questions": [{"topic": topic, "question": "你听过海浪的声音吗？"}]},
        group_id=target.rsplit(":", 1)[-1], target_umo=target,
    )
    return next(i for i in world.api.autonomy_api.intents.list(pid) if i["source_ref"] == note.note_id)


def visible(world, pid=PID):
    response = asyncio.run(world.api.autonomy_api.list_intents(
        params={"persona_id": pid, "for_autonomy": True, "status": "pending,deferred,claimed"},
    ))
    return {it["intent_id"] for it in response["data"]["items"]}


def mutate(world, item, action, **kwargs):
    body = {"persona_id": PID, "intent_id": item["intent_id"], "action": action, "for_autonomy": True,
            "claimed_by": "sample_cycle", **kwargs}
    return asyncio.run(world.api.autonomy_api.mutate_intent(body=body))


@pytest.mark.parametrize("stage", ["pending", "deferred", "claimed"])
@pytest.mark.parametrize("change", ["command", "topic", "disabled", "proactive_sessions", "horizons_sessions"])
def test_share_revocation_is_durable_and_scoped(world, stage, change):
    ledger = world.api.autonomy_api.intents
    item = offer(world)
    iid = item["intent_id"]
    other = offer(world, OTHER)
    manual = ledger.create(PID, target_umo=ROOM, topic="海鸥")
    assert iid in visible(world)
    if stage == "deferred":
        assert ledger.defer(iid, time.time() + 3600)
    elif stage == "claimed":
        assert mutate(world, item, "claim")["ok"]
        assert mutate(world, item, "check")["ok"]

    if change in {"command", "topic"}:
        topic = "海鸥" if change == "topic" else ""
        world.commands.cmd_horizons_opt_out(scope_key=ROOM, text=topic)
    else:
        world.config_service.update({"proactive_enabled": False} if change == "disabled" else {change: [OTHER]})
    assert iid not in visible(world)
    assert not mutate(world, item, "check" if stage == "claimed" else "claim")["ok"]
    assert ledger.get(iid)["status"] in {"cancelled", "dropped"}
    assert not ledger.get(iid)["claimed_by"]
    assert not mutate(world, item, "release")["ok"]
    assert manual["intent_id"] in visible(world)
    assert (other["intent_id"] in visible(world)) == (change != "disabled")

    if change in {"command", "topic"}:
        world.commands.cmd_horizons_opt_in(scope_key=ROOM)
    else:
        world.config_service.update({"proactive_enabled": True, "proactive_sessions": [], "horizons_sessions": []})
    assert iid not in visible(world)
    assert offer(world)["intent_id"] in visible(world)


@pytest.mark.parametrize("scope,topic", [("global", "潮汐"), ("101", "沙滩"), (ROOM, "ASTER"), (ROOM, "海浪")])
def test_muting_matches_note_and_question_without_a_poll_before_restore(world, scope, topic):
    item = offer(world)
    independent = world.store.save_note(ReadingNote(persona_id=PID, title="咖啡豆"))
    control = world.api.autonomy_api.intents.create(PID, source="reading", source_ref=independent.note_id,
                                                   target_umo=ROOM, topic="咖啡")
    world.commands.cmd_horizons_opt_out(text=topic, scope_key=scope)
    # Publication may finish after the command while a background read is in flight.
    late = offer(world)
    world.commands.cmd_horizons_opt_in(text=topic, scope_key=scope)
    assert visible(world) == {control["intent_id"]}
    assert not mutate(world, item, "claim")["ok"]
    assert not mutate(world, late, "claim")["ok"]


def test_live_check_uses_persisted_preferences_and_runtime_lists(world):
    item = offer(world)
    assert mutate(world, item, "claim")["ok"]
    world.store.set_internal_state("horizons_opt_outs", {OTHER: ["*"]})
    assert mutate(world, item, "check")["ok"]
    world.store.set_internal_state("horizons_opt_outs", {ROOM: ["白沙"]})
    assert not mutate(world, item, "check")["ok"]
    world.store.set_internal_state("horizons_opt_outs", {})
    assert not mutate(world, item, "check")["ok"]
    item = offer(world)
    world.horizons.proactive_sessions = {OTHER}
    assert not mutate(world, item, "claim")["ok"]
    world.horizons.proactive_sessions.clear()
    assert not mutate(world, item, "claim")["ok"]


def test_same_number_on_another_adapter_and_partial_audience(world):
    ledger = world.api.autonomy_api.intents
    source = offer(world)
    not_this_bot = "other:GroupMessage:101"
    other_bot = offer(world, not_this_bot)
    split_room = offer(world, "demo:GroupMessage:reader_101")
    bare = ledger.create(PID, source="reading", source_ref=source["source_ref"], target_umo="101",
                         audience_scope="group:101", topic="海岸")
    shared = ledger.create(PID, source="reading", source_ref=source["source_ref"], target_umos=[ROOM, OTHER],
                           audience_scope="free", topic="潮汐")
    world.commands.cmd_horizons_opt_out(scope_key=ROOM)
    assert visible(world) == {other_bot["intent_id"], shared["intent_id"]}
    assert not mutate(world, bare, "claim", umo=ROOM, group_id="101")["ok"]
    assert not mutate(world, split_room, "claim")["ok"]
    assert not mutate(world, shared, "claim", umo=ROOM, group_id="101")["ok"]
    picked = mutate(world, shared, "claim", umo=OTHER, group_id="102")
    assert picked["ok"] and picked["data"]["intent"]["target_umos"] == [OTHER]
    assert mutate(world, shared, "check", umo=OTHER, group_id="102")["ok"]
    world.commands.cmd_horizons_opt_in(scope_key=ROOM)
    assert visible(world) == {other_bot["intent_id"], shared["intent_id"]}
    assert ledger.get(shared["intent_id"])["target_umos"] == [OTHER]


def _legacy(path, version):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(SCHEMA_SQL + SCHEMA_V2_SQL + SCHEMA_V3_SQL + SCHEMA_V4_SQL)
        conn.execute("ALTER TABLE postcards ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'")
        conn.execute("CREATE TABLE _sdk_schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version', '5')")
        for iid, ref, target, status in (
            ("withdrawn", "n1", ROOM, "pending"), ("approved", "n2", ROOM, "pending"),
            ("manual", "", OTHER, "pending"), ("orphan", "n2", "", "pending"),
            ("history", "n1", ROOM, "sent"),
        ):
            conn.execute("INSERT INTO outreach_intents VALUES (?, ?, ?, '潮汐', '海边', ?, ?, ?, 0)",
                         (iid, PID, target, status, ref, time.time() - 60))
    if version == 10:
        # Simulate the default-only 5->6 conversion in a store which already reached v10.
        store = WorldSQLiteStore(path)
        try:
            store.execute("UPDATE outreach_intents SET source='manual',source_ref='',audience_scope='',"
                          "target_umos_json='[]',updated_at=0,status='pending' WHERE intent_id!='history'")
            store.execute("UPDATE outreach_intents SET status='claimed',claimed_by='old',claimed_at=?,updated_at=? "
                          "WHERE intent_id='withdrawn'", (time.time(), time.time()))
            IntentManager(store).create(PID, target_umo=OTHER, topic="正当手工记录", source_ref="manual-id",
                                        dedupe_key="keep-modern")
            store.execute("UPDATE _sdk_schema_meta SET value='10' WHERE key='schema_version'")
        finally:
            store.close()


@pytest.mark.parametrize("version", [5, 10])
def test_backfill_survives_reopen_and_subjects_old_notes_to_review(tmp_path, version):
    path = tmp_path / "world.db"
    _legacy(path, version)
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=path)
    try:
        ledger = rt.api.autonomy_api.intents
        rt.store.save_note(ReadingNote(note_id="n1", persona_id=PID, title="潮汐", review_state="revoked"))
        rt.store.save_note(ReadingNote(note_id="n2", persona_id=PID, title="海边"))
        assert rt.store.schema_version > 10
        row = ledger.get("withdrawn")
        assert row["source"] == "reading" and row["source_ref"] == "n1"
        assert row["target_umos"] == [ROOM] and row["audience_scope"] == f"umo:{ROOM}"
        assert not rt.api.autonomy_api._with_evidence(row, PID)
        assert "withdrawn" not in visible(rt) and "orphan" not in visible(rt)
        assert not mutate(rt, row, "claim")["ok"]
        if version == 10:
            assert not mutate(rt, row, "check", claimed_by="old")["ok"]
            modern = rt.store.fetchone("SELECT * FROM outreach_intents WHERE dedupe_key='keep-modern'")
            assert modern["source"] == "manual" and modern["source_ref"] == "manual-id"
        assert ledger.get("history")["status"] == "sent"
        assert ledger.get("manual")["source"] == "manual"
        assert json.loads(ledger.get("manual")["target_umos_json"]) == [OTHER]
        active = ledger.get("approved")
        assert "approved" in visible(rt)
        assert mutate(rt, active, "claim")["ok"] and mutate(rt, active, "check")["ok"]
        note = rt.store.get_note(PID, "n2")
        note.review_state = "revoked"
        rt.store.save_note(note)
        assert not mutate(rt, active, "check")["ok"]
        after = ledger.get("approved")
    finally:
        rt.dispose()
        reset_hub()
    store = WorldSQLiteStore(path)
    try:
        assert IntentManager(store).get("approved") == after
    finally:
        store.close()
