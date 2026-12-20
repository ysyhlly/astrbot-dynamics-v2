import asyncio
import datetime as dt
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import LLMGateway
from chat_dynamics.services.usage_policy import UsagePolicy
from chat_dynamics.store import TokenUsageStore

PRICE = {"provider_id": "cloud", "model": "model", "input": 2, "cached": 1, "output": 4}
UMO = "qq:group:123"


@pytest.fixture
def setup_policy():
    store = TokenUsageStore(":memory:")
    gw = LLMGateway()
    context = SimpleNamespace(get_provider_by_id=lambda pid: SimpleNamespace(
        model="model", base_url="http://localhost:8000" if pid == "cloud" else "https://example.org/v1"))
    policy = UsagePolicy(store, context)
    gw.set_usage_listener(store.record)
    policy.bind(gw)
    yield policy, gw, store
    policy.close()
    store.close()


def test_resolved_provider_cache_jev_and_failure(setup_policy):
    policy, gw, store = setup_policy
    policy.configure({"prices": [PRICE]})
    policy.note_message(UMO, "message")

    async def backend(prompt, **kwargs):
        gw.capture_provider_id("cloud")
        gw.capture_raw_response({"model": "model", "usage": {
            "prompt_tokens": 100, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 40}}})
        if prompt == "fail":
            raise RuntimeError("secret=should_not_survive")
        return "ok"

    gw.bind_chat(backend)
    asyncio.run(gw.chat("hi", provider_id="local", umo=UMO, model="other"))
    with pytest.raises(RuntimeError):
        asyncio.run(gw.chat("fail", provider_id="local", umo=UMO))
    data = policy.report(UMO)
    summary = data["summary"]
    assert summary["calls"] == 2 and summary["error_calls"] == 1
    assert summary["cache_hit_ratio"] == 0.4 and summary["cached_tokens"] == 80
    assert summary["tokens_per_1k_messages"] == 220000
    assert summary["cost_per_1k_messages"] == pytest.approx(0.4)
    assert data["by_model"][0]["locality"] == "local"
    assert data["by_model"][0]["provider_id"] == "cloud"
    assert "should_not_survive" not in str(store.query_stats()["recent"])
    store.record(dict(call_type="decision", provider_id="local", prompt_tokens=25, estimated=False, umo=UMO))
    row = store.query_stats()["recent"][0]
    assert row["background"] is False and row["locality"] == "remote"
    assert row["usage_source"] == "reported" and row["estimated_cost"] is None


def test_unknown_partial_and_reload(setup_policy):
    policy, gw, store = setup_policy
    gw.set_usage_listener(None)
    new = UsagePolicy(store, None)
    new.bind(gw)
    policy.close()
    new.configure({"prices": [PRICE]})
    gw.record_usage(provider_id="cloud", model="model", total_tokens=90)
    gw.record_usage(provider_id="cloud", model="model", prompt_tokens=20)
    gw.record_usage(ok=False, estimated=False, total_tokens=0)
    gw.record_usage(prompt_text="sample")
    data = new.report()["summary"]
    assert data["calls"] == 4 and data["estimated_calls"] == 1
    assert data["unknown_cost_calls"] == 4 and data["estimated_cost"] is None
    assert data["unknown_usage_calls"] == 1 and data["cache_hit_ratio"] is None
    assert data["reported_tokens"] == 110 and data["estimated_tokens"] > 0
    new.close()
    gw.record_usage(total_tokens=7)
    assert new.report()["summary"]["calls"] == 4


def test_queue_and_exemptions(setup_policy):
    policy, gw, _ = setup_policy
    policy.configure({"per_umo": {"tokens": 10, "cost": 0}})
    ran, dropped = [], []

    async def backend(prompt, **kwargs):
        gw.capture_raw_response({"usage": {"input_other": 8, "input_cached": 2, "output": 1}})
        ran.append(prompt)
        return "ok"

    async def exercise():
        gw.bind_chat(backend)
        for prompt, name in [("first", "feedback:" + UMO), ("skip", "impression:" + UMO + ":member"),
                             ("other", "memory-extract:other"), ("explicit", "custom:" + UMO)]:
            assert gw.submit_background(lambda p=prompt: gw.chat(p), name=name, plugin_id="dynamics_memory",
                                        on_drop=lambda p=prompt: dropped.append(p))
        await asyncio.wait_for(gw._bg_q.join(), timeout=2)
        await gw.chat("decision", call_type="decision", umo=UMO)
        await gw.chat("reply", umo=UMO)
        await gw.shutdown()

    asyncio.run(exercise())
    assert ran == ["first", "other", "explicit", "decision", "reply"]
    assert dropped == ["skip"] and gw.stats()["bg_deferred"] == 1 and gw.stats()["errors"] == 0
    data = policy.report(UMO)
    assert data["summary"]["background_tokens"] == 11
    assert data["summary"]["cached_tokens"] == 6
    assert data["summary"]["error_calls"] == 0 and data["budgets"]["umo"]["state"] == "paused"


def test_concurrent_cooldown_dedupe_and_cost(tmp_path):
    path = tmp_path / "test.db"
    a, b = TokenUsageStore(path), TokenUsageStore(path)
    try:
        policies = [UsagePolicy(x, None) for x in (a, b)]
        gw = LLMGateway()
        policy = policies[0]
        policy.bind(gw)
        policy.configure({"prices": [PRICE], "global": {"tokens": 0, "cost": 0.00025}})
        gw.record_usage(provider_id="cloud", model="model", background=True, prompt_tokens=100, cached_tokens=0)
        assert policies[1].report()["budgets"]["global"]["state"] == "near"

        def race(i):
            p = policies[i % 2]
            p.note_message(UMO, "sensitive")
            return p.admit(UMO)

        with ThreadPoolExecutor(4) as pool:
            assert sum(pool.map(race, range(20))) == 1
        policy.note_message("other", "sensitive")
        assert policy.report()["summary"]["messages"] == 2
        with a.usage_transaction() as conn:
            assert len(conn.execute("SELECT digest FROM usage_messages").fetchone()[0]) == 32
        gw.record_usage(provider_id="cloud", model="model", background=True, completion_tokens=15)
        assert policy.report()["budgets"]["global"]["state"] == "paused"
        assert not policies[1].admit("other")
    finally:
        a.close()
        b.close()


def test_old_schema_midnight_and_future(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    now = dt.datetime(2026, 6, 1, 23, 59, 59).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE token_usage_log(id INTEGER PRIMARY KEY, plugin_id,call_type,provider_id,model,
                 umo,prompt_tokens,completion_tokens,total_tokens,latency_ms,estimated,ok,error,created_at)""")
    con.execute("INSERT INTO token_usage_log VALUES(1,'p','chat','','','x',3,2,5,0,0,1,'',?)", (now,))
    con.commit()
    con.close()
    store = TokenUsageStore(path)
    try:
        policy = UsagePolicy(store, None)
        policy.note_message("x", "1")
        store.record(dict(created_at=now + 200, total_tokens=500))
        report = policy.report("x")
        assert report["summary"]["legacy_calls"] == 1
        assert report["summary"]["tokens_per_1k_messages"] is None
        assert report["by_model"][0]["background"] is None
        assert store.today_summary()["today_tokens"] == 5
        now += 1
        policy.note_message("x", "1")
        assert policy.report()["summary"]["messages"] == 1
        assert policy.report()["summary"]["calls"] == 0
    finally:
        store.close()


@pytest.mark.parametrize("bad", [{"prices": [PRICE, PRICE]}, {"near_ratio": float("nan")},
                                 {"global": {"tokens": True, "cost": 1}}, {"unknown": 0}, {"cooldown_seconds": -1}])
def test_invalid_settings_atomic(setup_policy, bad):
    policy, _, _ = setup_policy
    original = policy.settings()
    with pytest.raises(ValueError):
        policy.configure(bad)
    assert policy.settings() == original


def test_custom_deferral_and_non_llm(setup_policy):
    policy, gw, _ = setup_policy
    policy.configure({"overrides": {UMO: {"tokens": 1, "cost": 0}}})
    gw.record_usage(background=True, umo=UMO, total_tokens=1)
    ran = []

    async def job():
        ran.append("ran")

    async def exercise():
        assert gw.submit_background(job, name="feedback:" + UMO, plugin_id="unrelated")
        assert gw.submit_background(job, name="world_highlight:p", plugin_id="dynamics_world")
        assert gw.submit_background(job, name="custom", deferrable_umo=UMO, on_drop=lambda: ran.append("deferred"))
        await asyncio.wait_for(gw._bg_q.join(), timeout=2)
        await gw.shutdown()

    asyncio.run(exercise())
    assert ran == ["ran", "ran", "deferred"]
    assert policy.report()["summary"]["calls"] == 1


def test_embedding_cache_and_provider_usage(setup_policy):
    policy, gw, _ = setup_policy

    async def embed(texts, **kwargs):
        gw.capture_raw_response({"usage": {"prompt_tokens": 9, "total_tokens": 9}})
        return [[0.2] for _ in texts]

    async def exercise():
        gw.bind_embed(embed)
        for _ in range(2):
            await gw.embed(["x"], provider_id="cloud", umo=UMO)

    asyncio.run(exercise())
    row = policy.report(UMO)["by_model"][0]
    assert row["calls"] == 1 and row["reported_tokens"] == 9 and row["locality"] == "local"
