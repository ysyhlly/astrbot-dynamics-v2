"""Foreground priority, one aged job per grace period and bounded recovery."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.models import RoutingResult
from chat_dynamics.sdk import gateway
from chat_dynamics.sdk.gateway import LLMGateway
from chat_dynamics.services import budget as budget_module
from chat_dynamics.services.budget import AgentBudgetScheduler, BackgroundPreemptedError
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.graph_support import compress_topic_documents, distinct_topic_match
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway


async def settle() -> None:
    for _ in range(12):
        await asyncio.sleep(0)


def test_aged_jobs_yield_to_foreground_then_share_one_grace_turn(monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setattr(gateway, "_BG_MAX_DEFER_SECONDS", 0.0)
        budget = AgentBudgetScheduler(capacity=3, reply_reserve=1, bg_idle_grace_seconds=15)
        gw = LLMGateway(bg_workers=2)
        gw.bind_budget(budget)
        starts = []
        first = asyncio.Event()

        async def job() -> None:
            starts.append(budget.foreground_busy())
            first.set()

        async def reply() -> None:
            assert gw.submit_background(job)
            assert gw.submit_background(job)
            await settle()
            assert not starts
            assert budget.snapshot()["waiting_background"] == 2
            assert budget.snapshot()["active_background"] == budget.snapshot()["queued"] == 0

        try:
            await budget.run("reply", reply)
            await asyncio.wait_for(first.wait(), 1)
            await settle()
            assert starts == [False] and budget.snapshot()["bg_grace_turns"] == 1
            budget.configure(bg_idle_grace_seconds=0)
            await asyncio.wait_for(gw._bg_q.join(), 1)
            assert starts == [False, False] and not gw._bg_owner_counts
        finally:
            await gw.shutdown()

    asyncio.run(run())


def test_queued_foreground_keeps_priority_when_capacity_increases() -> None:
    async def run() -> None:
        budget = AgentBudgetScheduler(capacity=1)
        release = asyncio.Event()
        order = []

        async def background() -> None:
            order.append("background")

        async def decision() -> None:
            order.append("decision")
            await release.wait()

        reply = asyncio.create_task(budget.run("reply", release.wait))
        bg = asyncio.create_task(budget.run("background", background))
        fg = asyncio.create_task(budget.run("decision", decision))
        await settle()
        assert budget.snapshot()["queued"] == 2
        budget.configure(capacity=3)
        await settle()
        assert order == ["decision"] and budget.snapshot()["queued"] == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(reply, bg, fg), 1)
        assert order == ["decision", "background"] and not budget.foreground_busy()

    asyncio.run(run())


def test_late_local_provider_yields_without_entering_error_or_fallback_paths(monkeypatch) -> None:
    async def run() -> None:
        # The job is still preparing its input when the reply requests the local model.
        gw = LLMGateway()
        budget = AgentBudgetScheduler(capacity=2, bg_idle_grace_seconds=15)
        budget.bind_locality_resolver(lambda pid: (True, "local:host:1"))
        gw.bind_budget(budget)
        preparing = asyncio.Event()
        execute = asyncio.Event()
        attempts, requests, failures = [], [], []

        async def chat(prompt, **kwargs):
            requests.append(budget.foreground_busy())
            return "ok"

        async def job() -> None:
            attempts.append(True)
            preparing.set()
            await execute.wait()
            try:
                await gw.chat("synthetic", provider_id="local-bg")
            except Exception as exc:
                failures.append(type(exc).__name__)

        async def reply() -> None:
            execute.set()
            await settle()
            assert not requests and not failures

        gw.bind_chat(chat)
        try:
            assert gw.submit_background(job, timeout=110, on_drop=lambda: failures.append("drop"))
            await asyncio.wait_for(preparing.wait(), 1)
            # Advance only the scheduler clocks. The retry keeps the original enqueue time.
            clock = SimpleNamespace(monotonic=lambda: time.monotonic() + 46, perf_counter=time.perf_counter)
            monkeypatch.setattr(gateway, "time", clock)
            monkeypatch.setattr(budget_module, "time", clock)
            await budget.run("reply", reply, provider_id="local-fg")
            await asyncio.wait_for(gw._bg_q.join(), 1)
            assert len(attempts) == 2 and requests == [False] and not failures
            assert gw.stats()["bg_max_wait_ms"] >= 46000
            assert gw.stats()["bg_requeued"] == budget.snapshot()["bg_grace_turns"] == 1
            assert gw.stats()["errors"] == budget.snapshot()["errors"] == 0
            assert not budget.snapshot()["open_circuits"] and not budget._active_fg_groups
        finally:
            await gw.shutdown()

    asyncio.run(run())


def test_cancel_while_waiting_retains_other_owners_and_balances_join() -> None:
    async def run() -> None:
        gw = LLMGateway()
        budget = AgentBudgetScheduler(capacity=2)
        gw.bind_budget(budget)
        ran, dropped = [], []

        async def job(value: str) -> None:
            ran.append(value)

        async def reply() -> None:
            for value in ("waiting", "queued", "retained"):
                owner = "keep" if value == "retained" else "dispose"
                assert gw.submit_background(lambda v=value: job(v), plugin_id=owner, on_drop=lambda v=value: dropped.append(v))
            await settle()
            assert gw.cancel_plugin("dispose") == 2
            assert gw.cancel_plugin("dispose") == 0
            await settle()
            assert not ran

        try:
            await budget.run("reply", reply)
            await asyncio.wait_for(gw._bg_q.join(), 1)
            assert sorted(dropped) == ["queued", "waiting"] and ran == ["retained"]
            assert not gw._bg_owner_counts and not gw._bg_inflight
            assert not budget.snapshot()["active"] and not budget.snapshot()["queued"]
        finally:
            await gw.shutdown()

    asyncio.run(run())


def test_shutdown_during_preemption_never_resurrects_cancelled_job() -> None:
    async def run() -> None:
        gw = LLMGateway()
        budget = AgentBudgetScheduler(capacity=2)
        budget.bind_locality_resolver(lambda pid: (True, "local:host:1"))
        gw.bind_budget(budget)
        started = asyncio.Event()
        dropped, calls = [], []

        async def chat(prompt, **kwargs):
            calls.append(prompt)
            started.set()
            await asyncio.Event().wait()

        async def reply() -> None:
            await asyncio.wait_for(gw.shutdown(), 1)

        gw.bind_chat(chat)
        assert gw.submit_background(lambda: gw.chat("once", provider_id="local"), on_drop=lambda: dropped.append(True))
        await asyncio.wait_for(started.wait(), 1)
        queue = gw._bg_q
        await budget.run("reply", reply, provider_id="local")
        await asyncio.wait_for(queue.join(), 1)
        assert calls == ["once"] and dropped == [True]
        assert not gw._bg_owner_counts and not gw._bg_inflight
        assert not budget.snapshot()["active"] and not budget.snapshot()["waiting_background"]

    asyncio.run(run())


def test_direct_background_waiter_yields_last_queue_position_to_reply() -> None:
    async def run() -> None:
        budget = AgentBudgetScheduler(capacity=1, max_queue=1, circuit_threshold=1)
        release = asyncio.Event()
        first = asyncio.create_task(budget.run("decision", release.wait))
        pending = asyncio.create_task(budget.run("background", release.wait, provider_id="local"))
        await settle()
        assert budget.snapshot()["queued"] == 1
        reply = asyncio.create_task(budget.run("reply", release.wait))
        await settle()
        assert pending.done() and isinstance(pending.exception(), BackgroundPreemptedError)
        assert budget.snapshot()["active"] == 1 and budget.snapshot()["queued"] == 1
        assert budget.snapshot()["preempted"] == 1 and budget.snapshot()["errors"] == 0
        assert not budget.is_circuit_open("local")
        release.set()
        assert await asyncio.wait_for(asyncio.gather(first, reply), 1) == [True, True]
        assert not budget.snapshot()["active"] and not budget.snapshot()["queued"]

    asyncio.run(run())


def test_two_workers_competing_for_last_grace_turn_keep_registration_order(monkeypatch):
    async def check():
        monkeypatch.setattr(gateway, "_BG_MAX_DEFER_SECONDS", 0.0)
        for _ in range(20):
            order = []
            budget = AgentBudgetScheduler(capacity=2, reply_reserve=1, bg_idle_grace_seconds=15)
            llm = LLMGateway(bg_workers=2)
            llm.bind_budget(budget)
            ready = asyncio.Event()

            async def one(n, budget=budget, order=order, ready=ready):
                assert not budget.foreground_busy()
                order.append(n)
                ready.set()

            async def fg(llm=llm, order=order, budget=budget, one=one):
                for v in range(2):
                    assert llm.submit_background(lambda v=v: one(v))
                await settle()
                assert not order and budget.snapshot()["waiting_background"] == 2

            try:
                await budget.run("reply", fg)
                await asyncio.wait_for(ready.wait(), 1)
                await settle()
                assert order == [0]
                budget.configure(bg_idle_grace_seconds=0)
                await asyncio.wait_for(llm._bg_q.join(), 1)
                assert order == [0, 1] and not llm._bg_owner_counts
            finally:
                await llm.shutdown()

    asyncio.run(check())


_RANK_PID = "local_rerank"
_SCOPE = "synthetic:GroupMessage:room"


def _rank_fixture():
    budget = AgentBudgetScheduler(capacity=2, reply_reserve=1, bg_idle_grace_seconds=15)
    gw = LLMGateway()
    gw.bind_budget(budget)

    async def backend(**kwargs):
        return [SimpleNamespace(index=1, relevance_score=0.94), SimpleNamespace(index=0, relevance_score=0.01)]

    provider = SimpleNamespace(base_url="http://astrbot-rerank-sidecar:8090", api_suffix="/v1/rerank",
                               provider_config={"type": "vllm_rerank"}, model="BAAI/bge-reranker-v2-m3", rerank=backend)
    ctx = SimpleNamespace(get_provider_by_id=lambda pid: provider)
    bind_host_llm_gateway(ctx, gw, lambda: SimpleNamespace(rerank_provider=_RANK_PID), budget=budget)
    return budget, gw, provider


async def _rank(gw, pid=_RANK_PID, plugin="", umo=_SCOPE):
    if plugin in ("", "chat_dynamics"):
        docs = ['{"discussion":"other","recent":[]}', '{"discussion":"sample","recent":["sample"]}']
        return await gw.rerank_topic("instruct: sample", docs, topic_text="sample", top_n=2,
                                     provider_id=pid, timeout=3.0, umo=umo)
    return await gw.rerank("sample", ["a", "b"], provider_id=pid, plugin_id=plugin, umo=umo)


def test_only_proven_topic_ranking_has_short_grace_and_keeps_the_same_scores(monkeypatch):
    async def run():
        now = [120.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        budget, gw, _ = _rank_fixture()
        usage = []
        gw.set_usage_listener(usage.append)
        assert await _rank(gw) == [{"index": 1, "relevance_score": 0.94}, {"index": 0, "relevance_score": 0.01}]
        assert budget.foreground_idle_remaining() == 3 and budget.snapshot()["topic_rank_short_grace"] == 1
        assert len(usage) == 1 and usage[0].call_type == "rerank" and usage[0].ok
        now[0] += 3
        assert budget.foreground_idle_remaining() == 0
        budget.configure(bg_idle_grace_seconds=0.5)
        await _rank(gw, plugin="chat_dynamics")
        assert budget.foreground_idle_remaining() == 0.5
        budget.configure(bg_idle_grace_seconds=0)
        assert budget.foreground_idle_remaining() == 0.0

    asyncio.run(run())


@pytest.mark.parametrize(("key", "value"), [
    ("base_url", "http://host.docker.internal:8085"), ("base_url", "http://astrbot-rerank-sidecar:8090.example"),
    ("base_url", "https://example.invalid"), ("base_url", None), ("model", "different"),
    ("api_suffix", "/v1/chat/completions"), ("provider_config", {"type": "unknown"}), ("provider_config", None),
])
def test_changed_provider_keeps_regular_grace_after_reload(key, value):
    async def run():
        budget, gw, provider = _rank_fixture()
        await _rank(gw)
        assert budget.snapshot()["topic_rank_short_grace"] == 1
        setattr(provider, key, value)
        assert await _rank(gw) == [{"index": 1, "relevance_score": 0.94}, {"index": 0, "relevance_score": 0.01}]
        assert budget.foreground_idle_remaining() > 14 and budget.snapshot()["topic_rank_short_grace"] == 1

    asyncio.run(run())


@pytest.mark.parametrize(("pid", "owner", "umo"), [
    ("", "", _SCOPE), ("unknown", "chat_dynamics", _SCOPE), (_RANK_PID, "dynamics_memory", _SCOPE),
    (_RANK_PID, "visual_media", _SCOPE), (_RANK_PID, "", ""),
])
def test_ranking_outside_core_topic_path_keeps_regular_grace(pid, owner, umo):
    async def run():
        budget, gw, _ = _rank_fixture()
        await _rank(gw, pid, owner, umo)
        assert budget.foreground_idle_remaining() > 14 and not budget.snapshot()["topic_rank_short_grace"]

    asyncio.run(run())


@pytest.mark.parametrize("response", [[], [SimpleNamespace(index=0, relevance_score=float("nan"))],
                                     [SimpleNamespace(index=3, relevance_score=0.45)], None])
def test_unusable_rank_results_and_provider_failures_never_reduce_grace(response):
    async def run():
        budget, gw, prov = _rank_fixture()

        async def backend(**kwargs):
            if response is None:
                raise RuntimeError("synthetic")
            return response

        prov.rerank = backend
        if response is None:
            with pytest.raises(RuntimeError, match="synthetic"):
                await _rank(gw)
        else:
            await _rank(gw)
        assert budget.foreground_idle_remaining() > 14 and not budget.snapshot()["topic_rank_short_grace"]

    asyncio.run(run())


def test_rank_does_not_trim_user_grace_or_rearm_its_single_waiver(monkeypatch):
    async def run():
        now = [120.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        budget, gw, _ = _rank_fixture()
        budget.mark_foreground_activity()
        assert await budget.wait_for_background_turn(aged_at=110, deadline=160)
        now[0] += 5
        await _rank(gw)
        assert budget.foreground_idle_remaining() == 10 and budget._grace_turn_used
        now[0] += 9
        await _rank(gw)
        assert budget.foreground_idle_remaining() == 3 and budget._grace_turn_used
        assert budget.snapshot()["bg_grace_turns"] == 1
        await budget.run("reply", lambda: _rank(gw), provider_id="model")
        assert budget.foreground_idle_remaining() == 15 and not budget._grace_turn_used
        assert budget.snapshot()["topic_rank_short_grace"] == 2

    asyncio.run(run())


def test_active_and_cancelled_ranking_yield_no_background_slot():
    async def run():
        budget, gw, provider = _rank_fixture()
        started = asyncio.Event()
        entered = []

        async def backend(**kwargs):
            assert budget.foreground_busy() and budget.is_in_foreground()
            started.set()
            await asyncio.Event().wait()

        async def job():
            entered.append(budget.foreground_busy())

        provider.rerank = backend
        task = asyncio.create_task(_rank(gw))
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert gw.submit_background(job)
            await settle()
            assert not entered and budget.snapshot()["waiting_background"] == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await settle()
            assert budget.foreground_idle_remaining() > 14 and not entered
            budget.configure(bg_idle_grace_seconds=0)
            await asyncio.wait_for(gw._bg_q.join(), 1)
            assert entered == [False] and not budget.snapshot()["topic_rank_short_grace"]
        finally:
            await gw.shutdown()

    asyncio.run(run())


def test_interleaved_chat_or_memory_call_keeps_full_grace(monkeypatch):
    async def run():
        now = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        budget, gw, provider = _rank_fixture()
        started, finish = asyncio.Event(), asyncio.Event()
        default = provider.rerank

        async def first(**kwargs):
            started.set()
            await finish.wait()
            return await default(**kwargs)

        provider.rerank = first
        task = asyncio.create_task(_rank(gw))
        await asyncio.wait_for(started.wait(), 1)
        provider.rerank = default
        now[0] += 0.5
        await _rank(gw, plugin="dynamics_memory")
        now[0] += 1
        finish.set()
        await task
        assert budget.foreground_idle_remaining() == 14
        assert budget.snapshot()["topic_rank_short_grace"] == 1
        assert not budget.foreground_busy() and not budget.snapshot()["active"]

    asyncio.run(run())


def test_legacy_budget_and_unverified_backend_retain_original_routing_path():
    async def run():
        budget, gw, _ = _rank_fixture()
        recorded = []

        async def legacy(purpose, fn, *, provider_id, acquire_timeout):
            recorded.append((purpose, provider_id))
            return await fn()

        gw.bind_budget(SimpleNamespace(run=legacy))
        assert await _rank(gw)
        assert recorded == [("routing", _RANK_PID)]
        gw.bind_budget(budget)

        async def fake(*args, **kwargs):
            return [{"index": 1, "relevance_score": 0.94}]

        gw.bind_rerank(fake)
        await _rank(gw)
        assert budget.foreground_idle_remaining() > 14 and not budget.snapshot()["topic_rank_short_grace"]

    asyncio.run(run())


@pytest.mark.parametrize(("text", "best", "runner_up", "expected"), [
    ("红豆年糕要蒸多久", "红豆年糕蒸好了", .03, True),
    ("年糕蒸多久，加红豆吗", "红豆和糯米做年糕", .03, True),
    ("红豆年糕要蒸多久", "红豆年糕蒸好了", .42, False),
    ("谁捡到个小熊镜头盖", "包上有个小熊挂件", .01, False),
    ("小熊和个小玩具", "找到个小熊挂件", .01, False),
    ("个小熊", "个小玩具加小熊布偶", .01, False),
    ("小熊小熊小熊", "小熊和小熊", .01, False),
    ("她后来怎样了", "说的是哪个人", .01, False),
    ("AB cd", "CD..AB", .01, True),
])
def test_verified_topic_needs_distinct_independent_anchors(text, best, runner_up, expected):
    scores = [{"index": 1, "relevance_score": runner_up}, {"index": 0, "relevance_score": 0.91}]
    assert distinct_topic_match(text, [best, "另一件事"], scores) is expected


def test_compact_history_preserves_candidate_order_and_deduplicates_only_within_a_topic():
    docs = [json.dumps({"discussion": "第一件事", "recent": ["第一件事", "后续", "后续"]}),
            json.dumps({"discussion": "第一件事", "recent": ["另一段话"]})]
    assert compress_topic_documents(docs) == ["第一件事\n后续", "第一件事\n另一段话"]
    with pytest.raises(ValueError):
        compress_topic_documents(['{"discussion":"None", "recent":"bad"}'])


@pytest.mark.parametrize(("text", "raw"), [("红豆和年糕呢", True), ("我刚发的红豆年糕图片呢", False),
                                           ("红豆年糕[图片]", False), ("把前两张照片对比一下", False)])
def test_actual_router_uses_current_text_only_for_verified_sidecar_and_keeps_recipients(text, raw):
    async def run():
        budget, gw, provider = _rank_fixture()
        seen = []
        saved = provider.rerank

        async def backend(**kw):
            seen.append((kw["query"], kw["documents"]))
            return await saved(**kw)

        provider.rerank = backend
        router = ConversationRouter()
        items = [{"id": "a", "summary": "去海边", "recent_messages": ["去海边"]},
                 {"id": "b", "summary": "红豆年糕", "recent_messages": ["红豆年糕", "小火蒸"]}]
        base = RoutingResult(topic_id="initial", topic_confidence=.5, addressee_ids=("other",),
                             addressee_confidence=1.0, reason="rule_explicit_mention")
        r = await router.attribute_out_of_lock(base=base, text=text, author_id="member", bot_id="bot",
                                               candidates=items, history=[], backend="rerank", llm=gw,
                                               rerank_provider=_RANK_PID, umo=_SCOPE)
        assert r.addressee_ids == ("other",) and not r.bot_is_addressee and len(seen) == 1
        query, docs = seen[0]
        if raw:
            assert query == text and docs == ["去海边", "红豆年糕\n小火蒸"]
            assert r.topic_id == "b" and r.topic_confidence == 0.94
        else:
            assert query.endswith(text) and query != text and json.loads(docs[1])["discussion"] == "红豆年糕"
        assert budget.snapshot()["topic_rank_short_grace"] == int(raw)
        assert await gw.rerank("unscoped", ["a", "b"], provider_id=_RANK_PID, umo=_SCOPE, top_n=2)
        assert seen[-1] == ("unscoped", ["a", "b"]) and budget.foreground_idle_remaining() > 14
        assert not gw.topic_query()

    asyncio.run(run())


def test_weak_lexical_evidence_cannot_join_across_messages_or_change_quoted_topic():
    dag = ConversationDAG(_SCOPE)
    router = ConversationRouter()
    for i, msg in enumerate(["周末去爬山了", "小猫趴着睡着了", "跑团领号码布", "我下班代领"]):
        old = dag.add_message(msg_id=str(i), user_id="alice", sender_name="a", text=msg, timestamp=i + 1)
        dag.assign_topic(old, "t")
    for i, text in enumerate(("又来了", "周末估计够呛了", "跑团的群谁拉我下")):
        node = dag.add_message(msg_id=f"m{i}", user_id="b", sender_name="b", text=text, timestamp=i + 5)
        base, _, _ = router.route_deterministic(dag, node, bot_id="bot")
        assert base.topic_id == node.msg_id
    node = dag.add_message(msg_id="quoted", user_id="b", sender_name="b", text="嗯", reply_to_id="0", timestamp=10)
    base, _, _ = router.route_deterministic(dag, node, bot_id="bot")
    assert base.topic_id == "t" and base.topic_confidence == .95 and base.addressee_ids == ("alice",)


def test_validated_sidecar_missing_or_duplicate_scores_cannot_change_topic_or_shorten_grace():
    async def run():
        budget, gw, provider = _rank_fixture()

        async def missing(**kw):
            return [SimpleNamespace(index=1, relevance_score=.99)]

        async def duplicate(**kw):
            return [SimpleNamespace(index=1, relevance_score=.99), SimpleNamespace(index=1, relevance_score=.01)]

        for provider.rerank in (missing, duplicate):
            assert await _rank(gw) == []
            assert budget.foreground_idle_remaining() > 14 and not budget.snapshot()["topic_rank_short_grace"]

    asyncio.run(run())
