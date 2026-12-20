"""Member controls on real Memory hooks, persisted state and delivery routes."""
import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, SQLiteStore, TurnEvent
from chat_dynamics.sdk.member_preferences import MemberControls
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services import followup_queue

U = "bot1:GroupMessage:77_42"
DM = "bot1:FriendMessage:77"
run = asyncio.run


@pytest.fixture
def plugin(monkeypatch):
    monkeypatch.setattr("dynamics_memory.main._resolve_db_path", lambda *a, **kw: ":memory:")
    p = DynamicsMemoryPlugin(hub=DynamicsHub())
    p.controls = MemberControls(p.handle, p.store)
    p.config.update(agent_tools_enable_memorize_tool=True, enable_vectors=False)
    try:
        yield p
    finally:
        p.dispose()


def test_learning_paths(plugin):
    p = plugin
    p.controls.update(U, "77", {"remember": False})
    event = SimpleNamespace(unified_msg_origin=U, sender_id="77", persona_id="p", group_id="42")
    assert not run(p.memory_store(event, "private"))["ok"]
    event.sender_id = "88"
    for meta in ({"reply_to_sender_id": "88", "reply_sender_id": "77"},
                 {"quoted_author_id": 77}, {"speaker_ids": ["88", "77"]}, {"no_learning": True}):
        run(p.runtime._on_turn_ingested(TurnEvent(U, "42", "88", "B", "private", metadata=meta)))
        event.metadata = meta
        assert not run(p.memory_store(event, "private"))["ok"]
    event.metadata = {}
    run(p.runtime._on_turn_ingested(TurnEvent(U, "42", "77", "A", "private")))
    ctx = ReplyContext(umo=U, group_id="42", persona_id="p", sender_id="88", trigger_text="hi",
                       history=[{"user_id": "77", "text": "private"}])
    run(p.runtime._before_reply_context(ctx))
    assert ctx.extra["no_learning"]
    with p.handle.hub.open_turn_staging(U, ctx.extra):
        assert not run(p.memory_store(event, "private"))["ok"]
    for meta in ({"trigger_sender_id": "77"}, {"no_learning": True},
                 {"trigger_sender_id": "88", "rl_rollout": {"history": ctx.history}}):
        run(p.runtime._on_reply_sent(ReplySentEvent(U, "42", "private", metadata=meta)))
    assert not p.store.fetchall("SELECT * FROM evidence")
    assert not p.store.fetchall("SELECT * FROM memories")
    assert run(p.memory_store(event, "allowed"))["ok"]
    run(p.runtime._on_turn_ingested(TurnEvent(U, "42", "88", "B", "allowed")))
    assert [r["text"] for r in p.store.fetchall("SELECT text FROM evidence")] == ["allowed"]


def test_chronicle_visibility_and_mixed_batch(plugin):
    p = plugin
    c, s = p.chronicle_service, p.chronicle_store
    turns = [p.store.add_evidence(EvidenceTurn(umo=U, sender_id=uid, text="一起打球", sender_name=uid,
                                              metadata=meta, group_id="42", persona_id="p"))
             for uid, meta in [("77", {}), ("88", {}), ("99", {}), ("88", {"reply_sender_id": "77"})]]

    def submit(*idx):
        return c.submit_event(U, dict(title="运动", detail="一起打球", corroborated=True,
                                      evidence_ids=[turns[i].id for i in idx]), turns)

    assert submit(0, 1)["status"] == "admitted"
    assert not run(c.compile_biography(U, "77")).hidden
    vol = run(c.compile_volume(U))
    p.controls.update(U, "77", {"chronicle": False})
    assert not s.get_volume(vol.id) and not s.list_volumes() and not s.list_volumes(U)
    assert not s.list_biographies() and not s.list_biographies(U)
    assert not s.list_events(U) and run(c.compile_biography(U, "77")).hidden
    for table in ("chronicle_events", "chronicle_volumes", "chronicle_biographies"):
        assert p.store.fetchone(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 1
    assert submit(0, 1)["status"] == submit(1, 3)["status"] == "excluded"
    assert submit(1, 2)["status"] == "admitted"
    assert len(s.list_events(U)) == 1
    for i, expected in [(0, "excluded"), (1, "approved")]:
        raw = dict(name="球局", meaning="一起打球", evidence_ids=[turns[i].id, turns[2].id])
        assert c.submit_culture(U, raw, turns)["status"] == expected
    run(p.runtime._on_turn_ingested(TurnEvent(U, "42", "77", "A", "still remembered")))
    assert p.store.fetchone("SELECT 1 FROM evidence WHERE text='still remembered'")
    s.hide_target(U, "member", "77")
    p.controls.update(U, "77", {"chronicle": True})
    assert s.is_hidden(U, "member", "77") and run(c.compile_biography(U, "77")).hidden


def test_reload_and_scope(plugin, tmp_path):
    path = tmp_path / "core.db"
    for cycle in range(2):
        store = SQLiteStore(path)
        store.init()
        try:
            prefs = MemberControls(plugin.handle, store)
            if not cycle:
                prefs.update(U, "77", {"proactive": False, "remember": False})
                plugin.store.execute("DELETE FROM chronicle_exclusions")
            else:
                assert not prefs.read(U, "77")["proactive"]
                assert plugin.chronicle_store.excluded(U) == {"77"}
                assert prefs.read("bot2:GroupMessage:77_42", "77")["remember"]
                assert prefs.read(DM, "77")["remember"]
        finally:
            store.close()


def test_proactive_dispatch_and_group_feed(plugin, monkeypatch):
    p = plugin
    monkeypatch.setattr(followup_queue, "compute_speaker_familiarity", lambda *a, **kw: {"level": "high"})
    route = AsyncMock(return_value={"sent": True})
    core = p.handle.hub.register_extension("chat_dynamics", "2.0.0", official=True)
    core.register_api("POST", followup_queue.CORE_OUTREACH_DISPATCH_PATH, route)
    noon = datetime.now().replace(hour=13).timestamp()
    q = p.runtime.followup_queue
    for umo, now in [(U, time.time()), (DM, noon)]:
        assert q.enqueue_cue(umo=umo, member_id="77", persona_id="p", summary="明天考试", now=now-15*3600)
        p.controls.update(umo, "77", {"proactive": False})

    def feed():
        return run(p.handle.panel.dispatch("GET", "/api/dynamics/memory/autonomy/candidates",
                                           params={"persona_id": "p"}))["items"]

    def dispatch():
        return run(q.maybe_dispatch_private_proactive(p.handle, umo=DM, persona_id="p", now=noon))

    assert not feed() and not dispatch()["dispatched"]
    route.assert_not_awaited()
    p.controls.update(U, "77", {"proactive": True})
    assert feed()[0]["umo"] == U
    p.controls.update(DM, "77", {"proactive": True})
    assert dispatch()["dispatched"]
    route.assert_awaited_once()



def test_summary_prefixed_whitelist_and_private_sources(plugin):
    p = plugin
    summary = p.handle.hub._member_summary[1]

    def remember(umo, content, meta):
        turn = p.store.add_evidence(EvidenceTurn(umo=umo, sender_id="77", text=content, persona_id="p", metadata=meta))
        return p.store.add_memory(MemoryRecord(umo=umo, content=content, persona_id="p", evidence_ids=[turn.id])).id

    good = remember(U, "group source", {})
    mixed = remember(U, "quote", {"reply_sender_id": "88"})
    p.config.update(access_control_whitelist_enabled=True, access_control_allowed_ids=["42"])
    text = summary(U, "77", "p")
    assert f"#{good}" in text and f"#{mixed}" not in text and "group source" not in text
    p.config["access_control_whitelist_enabled"] = False
    remember(DM, "my source", {})
    remember(DM, "other source", {"speaker_ids": ["77", "88"]})
    text = summary(DM, "77", "p")
    assert "my source" in text and "other source" not in text


def test_old_sdk_without_preference_module(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "chat_dynamics.sdk.member_preferences", None)
    monkeypatch.setattr("dynamics_memory.main._resolve_db_path", lambda *a, **kw: ":memory:")
    p = DynamicsMemoryPlugin(hub=DynamicsHub())
    try:
        run(p.runtime._on_turn_ingested(TurnEvent(U, "42", "77", "A", "allowed")))
        assert p.store.fetchone("SELECT text FROM evidence")["text"] == "allowed"
    finally:
        p.dispose()
