"""R04 and R06. Exercise usage emission, direct insert, migration, reporting and concurrent recall."""
import asyncio
import sqlite3
import time
from collections import Counter

import pytest

from chat_dynamics.sdk import DynamicsHub, LLMGateway
from chat_dynamics.services.usage_policy import UsagePolicy, _price
from chat_dynamics.store import TokenUsageStore
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import MemoryRecord
from dynamics_memory.services import index_text

RATES = [dict(provider_id="fixture", model="x", input=1, output=2)]


@pytest.mark.parametrize("kind", ["explicit", "raw", "store", "split"])
def test_cost_preserves_unmodified_totals_and_counts_contradictions(tmp_path, kind):
    path = tmp_path / "usage.db"
    store, gw = TokenUsageStore(path), LLMGateway()
    policy = UsagePolicy(store, None)
    policy.bind(gw)
    policy.configure({"prices": RATES})
    try:
        for total in (90, 120, 130, None, 0):
            kw = dict(provider_id="fixture", model="x", umo=str(total))
            parts = dict(prompt_tokens=100, completion_tokens=20)
            if kind == "store":
                store.record(dict(**kw, **parts, total_tokens=total, estimated=False))
                continue
            if kind == "explicit":
                rec = gw.record_usage(**kw, **parts, total_tokens=total)
            elif kind == "split":
                rec = gw.record_usage(**kw, raw_resp={"raw_completion": {"usage": {"total_tokens": total}},
                                                     "usage": parts})
            else:
                rec = gw.record_usage(**kw, raw_resp={"usage": dict(**parts, total_tokens=total)})
            assert rec.reported_total_tokens == total
            assert rec.total_tokens == max(120, total or 0)
            assert _price(rec, RATES) == (0.00014 if total in (None, 120) else None)
    finally:
        policy.close()
        store.close()

    stored = TokenUsageStore(path)
    try:
        stats = stored.query_stats()
        assert stats["summary"]["inconsistent_total_calls"] == 3
        rows = {r["umo"]: r for r in stats["recent"]}
        assert rows["None"]["total_source"] == "derived"
        assert rows["120"]["total_source"] == "reported"
        for total in (90, 120, 130, None, 0):
            row = rows[str(total)]
            assert row["reported_total_tokens"] == total
            assert row["estimated_cost"] == (0.00014 if total in (None, 120) else None)
            if total not in (None, 120):
                assert row["total_source"] == "inconsistent"
        report = UsagePolicy(stored, None).report()
        for summary in (report["summary"], report["by_model"][0]):
            assert summary["inconsistent_total_calls"] == summary["unknown_cost_calls"] == 3
            assert summary["estimated_cost"] == pytest.approx(0.00028)
    finally:
        stored.close()


def test_legacy_public_and_session_breakdown_is_exhaustive(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE token_usage_log(id INTEGER PRIMARY KEY, plugin_id,call_type,provider_id,model,
                 umo,prompt_tokens,completion_tokens,total_tokens,latency_ms,estimated,ok,error,created_at)""")
    con.execute("INSERT INTO token_usage_log VALUES(1,'p','chat','','','',3,2,5,0,0,1,'',?)", (time.time(),))
    con.commit()
    con.close()
    store, gw = TokenUsageStore(path), LLMGateway()
    policy = UsagePolicy(store, None)
    policy.bind(gw)

    async def run():
        async def job():
            gw.record_usage(total_tokens=9)

        for i in range(18):
            gw.record_usage(total_tokens=2, umo=f"qa:GroupMessage:{i}")
        assert gw.submit_background(job, plugin_id="dynamics_world", name="world_schedule:public")
        assert gw.submit_background(job, plugin_id="unrelated", name="custom")
        await asyncio.wait_for(gw._bg_q.join(), 2)
        await gw.shutdown()

    try:
        asyncio.run(run())
        for report in (policy.report(), store.query_stats()):
            grouped = Counter()
            for row in report["by_umo"]:
                grouped[row["scope"]] += row["total_tokens"]
            assert grouped == {"session": 36, "unknown": 14, "public": 9}
            assert sum(grouped.values()) == report["summary"]["total_tokens"]
            assert len(report["by_umo"]) == 20
        legacy = next(row for row in store.query_stats()["recent"] if row["id"] == 1)
        assert legacy["total_source"] == "legacy" and legacy["reported_total_tokens"] is None
        assert legacy["usage_scope"] == "unknown"
    finally:
        policy.close()
        store.close()


@pytest.mark.parametrize("custom_fails", [True, False])
def test_parallel_recall_charges_the_requesting_session_including_shared_sources(tmp_path, custom_fails):
    hub, store = DynamicsHub(), TokenUsageStore(":memory:")
    policy = UsagePolicy(store, None)
    policy.bind(hub.llm)
    rooms = ["qa:GroupMessage:7", "qa:GroupMessage:8", "qa:FriendMessage:5"]
    mem = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    mem.recall_service.config.update({
        "memory_rerank_fast_skip_enabled": False, "enable_vectors": True, "enable_rerank": True,
        "filtering_settings_enable_group_to_private_recall": True,
        "filtering_settings_private_shared_group_sources": rooms[:1],
        "filtering_settings_private_shared_group_instance_id": "",
    })
    for room in rooms[:2]:
        for topic in ("东方的绿茶", "西湖的绿茶", "北方的绿茶"):
            mem.store.add_memory(MemoryRecord(umo=room, content=topic), indexed_tokens=index_text(topic),
                                 embedding=[1.0, 0.0])
    invoked = []

    async def rank(query, documents, **kw):
        await asyncio.sleep(0)
        hub.llm.capture_raw_response({"usage": {"input_tokens": 11 + rooms.index(query.split(" ")[1])}})
        invoked.append(("rerank", query))
        return [{"index": 0, "score": 1}]

    async def embed(texts, **kw):
        await asyncio.sleep(0)
        hub.llm.capture_raw_response({"usage": {"input_tokens": 5 + rooms.index(texts[0].split(" ")[1])}})
        invoked.append(("embed", texts[0]))
        return [[1.0, 0.0] for _ in texts]

    async def fail(query, hits, *, top_k):
        raise RuntimeError("use builtin")

    if custom_fails:
        ext = hub.register_extension("fallback", "1")
        ext.register_slot("memory.reranker", "broken", fail, label="broken")
        hub.slots.set_active("memory.reranker", "broken")
    hub.llm.bind_rerank(rank)
    hub.llm.bind_embed(embed)

    async def run():
        return await asyncio.gather(*(mem.recall_service.recall(room, "绿茶 " + room, touch=False) for room in rooms))

    try:
        hits = asyncio.run(run())
        assert hits[2] and all(h.metadata["source_umo"] == rooms[0] for h in hits[2])
        assert len(invoked) == 6
        rows = store.query_stats()["recent"]
        assert all(r["plugin_id"] == "dynamics_memory" and not r["background"] and r["ok"] for r in rows)
        assert sorted((r["umo"], r["call_type"], r["total_tokens"]) for r in rows) == sorted(
            (room, kind, amount + index) for index, room in enumerate(rooms) for kind, amount in (("embed", 5), ("rerank", 11)))
        assert sum(policy.report(room)["summary"]["total_tokens"] for room in rooms) == policy.report()["summary"]["total_tokens"]
    finally:
        mem.dispose()
        policy.close()
        store.close()
