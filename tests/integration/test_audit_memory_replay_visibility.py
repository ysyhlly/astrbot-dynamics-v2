"""End-to-end checks across per-member hides, evidence replay and user feedback."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from chat_dynamics.sdk import DynamicsHub, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.store.memory_store import UnifiedMemoryStore

ROOM = "test:GroupMessage:42"


def turn(mid, *, scope=ROOM, persona="demo", sender="a", **extra):
    return EvidenceTurn(scope, sender, "同一条消息", group_id="42", persona_id=persona, message_id=mid, **extra)


def test_same_message_has_one_id_and_fts_row_across_store_instances(tmp_path):
    stores = [UnifiedMemoryStore(tmp_path / "pair.db") for _ in range(2)]
    for store in stores:
        store.init()
    barrier = Barrier(2)
    try:
        def add(i):
            barrier.wait(timeout=10)
            return stores[i].add_evidence(turn("same")).id

        with ThreadPoolExecutor(2) as workers:
            ids = list(workers.map(add, (0, 1)))
        assert len(set(ids)) == 1
        s = stores[0]
        assert s.fetchone("SELECT count(*) AS n FROM evidence_fts")["n"] == 1
        for different in (dict(scope="another:GroupMessage:42"), dict(sender="b"), dict(persona="other")):
            assert s.add_evidence(turn("same", **different)).id != ids[0]
        assert s.add_evidence(turn("")).id != s.add_evidence(turn("")).id
        s.update_evidence(ids[0], hidden=True)
        duplicate = s.add_evidence(turn("same"))
        assert duplicate.id == ids[0] and duplicate.hidden
        assert not s.get_evidence_by_ids(ROOM, [ids[0]])
    finally:
        for store in stores:
            store.close()


def test_member_hide_applies_to_inflight_new_events_without_erasing_manual_hides(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    try:
        rt = plugin.runtime
        manual = rt.store.add_evidence(turn("original", hidden=True))
        rt.chronicle_store.hide_target(ROOM, "member", "a")
        incoming = TurnEvent(ROOM, "42", "a", "甲", "合成内容", message_id="new", persona_id="demo")
        asyncio.run(rt._on_turn_ingested(incoming))
        asyncio.run(rt._on_turn_ingested(incoming))
        rows = rt.store.fetchall("SELECT id,hidden FROM evidence WHERE message_id='new'")
        assert len(rows) == 1 and rows[0]["hidden"]
        rt.chronicle_store.unhide_target(ROOM, "member", "a")
        assert rt.store.get_evidence(manual.id).hidden
        assert not rt.store.get_evidence(rows[0]["id"]).hidden
        rt.store.update_evidence(rows[0]["id"], hidden=True)
        asyncio.run(rt._on_turn_ingested(incoming))
        assert rt.store.get_evidence(rows[0]["id"]).hidden
        assert not rt.store.get_evidence_by_ids(ROOM, [rows[0]["id"], manual.id])
    finally:
        plugin.dispose()
