"""Provider admission at both queues and in already-admitted SDK jobs."""

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, LLMGateway
from chat_dynamics.services import budget as budget_module
from chat_dynamics.services.budget import AgentBudgetScheduler, BudgetBusyError
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.services.runtime import DynamicsMemoryRuntime
from dynamics_memory.services.runtime_bg import schedule_extractions


@pytest.mark.parametrize("queued_purpose", ["reply", "background"])
def test_s01_scheduler_releases_denied_grant_to_the_next_waiter(queued_purpose):
    async def run():
        budget = AgentBudgetScheduler(capacity=1, circuit_threshold=1)
        entered, release = asyncio.Event(), asyncio.Event()
        ran = []

        async def initial():
            entered.set()
            await release.wait()
            raise RuntimeError("offline")

        async def record(label):
            ran.append(label)

        busy = asyncio.create_task(budget.run("reply", initial, provider_id="p"))
        await asyncio.wait_for(entered.wait(), 1)
        blocked = asyncio.create_task(budget.run(queued_purpose, lambda: record("wrong"), provider_id="p"))
        pending = asyncio.create_task(budget.run(queued_purpose, lambda: record("other"), provider_id="q"))
        await asyncio.sleep(0)
        assert budget.snapshot()["queued"] == 2
        release.set()
        with pytest.raises(RuntimeError, match="offline"):
            await busy
        with pytest.raises(BudgetBusyError, match="Circuit open"):
            await asyncio.wait_for(blocked, 1)
        await asyncio.wait_for(pending, 1)
        assert ran == ["other"]
        snapshot = budget.snapshot()
        assert snapshot["active"] == snapshot["active_background"] == snapshot["queued"] == 0
        assert snapshot["circuit_skips"] == snapshot["completed"] == snapshot["errors"] == 1
        assert budget.is_circuit_open("p") and not budget._probes

    asyncio.run(run())


@pytest.mark.parametrize("capacity", [1, 2])
def test_s01_recheck_after_budget_or_gateway_queue_then_exclusive_recovery(monkeypatch, capacity):
    async def run():
        now = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        budget = AgentBudgetScheduler(capacity=capacity, circuit_threshold=1, circuit_base_cooldown=3)
        gw = LLMGateway(concurrency_limit=1)
        gw.bind_budget(budget)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def chat(prompt, **kwargs):
            calls.append(prompt)
            started.set()
            await release.wait()
            if prompt == "initial":
                raise RuntimeError("offline")
            return prompt

        gw.bind_chat(chat)
        initial = asyncio.create_task(gw.chat("initial", provider_id="p"))
        await asyncio.wait_for(started.wait(), 1)
        queued = asyncio.create_task(gw.chat("queued", provider_id="p"))
        await asyncio.sleep(0)
        assert budget.snapshot()["queued"] == (1 if capacity == 1 else 0)
        release.set()
        with pytest.raises(RuntimeError, match="offline"):
            await initial
        with pytest.raises(BudgetBusyError, match="Circuit open"):
            await queued
        assert calls == ["initial"] and budget.is_circuit_open("p")
        assert budget.snapshot()["active"] == budget.snapshot()["queued"] == 0
        assert budget.snapshot()["circuit_skips"] == 1
        assert await gw.chat("unrelated", provider_id="other") == "unrelated"
        now[0] += 4
        started.clear()
        release.clear()
        probe = asyncio.create_task(gw.chat("probe", provider_id="p"))
        await asyncio.wait_for(started.wait(), 1)
        with pytest.raises(BudgetBusyError, match="probe"):
            await asyncio.wait_for(gw.chat("racing", provider_id="p"), 1)
        release.set()
        assert await probe == "probe"
        assert await gw.chat("healthy", provider_id="p") == "healthy"
        assert not budget.is_circuit_open("p") and not budget._probes
        assert calls == ["initial", "unrelated", "probe", "healthy"]

    asyncio.run(run())


def test_s01_success_from_an_older_inflight_call_cannot_close_new_circuit():
    async def run():
        budget = AgentBudgetScheduler(capacity=2, circuit_threshold=1)
        release = asyncio.Event()

        async def fail():
            raise RuntimeError("failed")

        slow = asyncio.create_task(budget.run("reply", release.wait, provider_id="p"))
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="failed"):
            await budget.run("reply", fail, provider_id="p")
        release.set()
        assert await slow is True
        assert budget.is_circuit_open("p")
        assert budget.snapshot()["active"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("first_background", [True, False])
def test_s02_sdk_memory_and_foreground_share_one_breaker_and_probe(monkeypatch, first_background):
    async def run():
        now = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        hub = DynamicsHub()
        budget = AgentBudgetScheduler(capacity=1, circuit_threshold=3, circuit_base_cooldown=2)
        hub.llm.bind_budget(budget)
        llm = hub.register_extension("dynamics_memory", "1").llm
        calls, results = [], []

        async def backend(prompt, **kwargs):
            assert budget.snapshot()["active"] == 1
            calls.append(prompt)
            if prompt == "bad":
                raise RuntimeError("offline")
            return prompt

        async def submit(prompt, background):
            async def job():
                try:
                    results.append(await llm.chat(prompt, provider_id="p"))
                except RuntimeError as exc:
                    # The memory extractor handles errors internally. Its outer
                    # job returning normally must not erase provider failures.
                    results.append(type(exc))

            if background:
                assert llm.submit_background(job, name="memory-extract:room")
                await asyncio.wait_for(hub.llm._bg_q.join(), 1)
            else:
                await job()

        hub.llm.bind_chat(backend)
        try:
            for _ in range(3):
                await submit("bad", first_background)
            assert results == [RuntimeError] * 3
            assert budget.snapshot()["open_circuits"]["p"]["failures"] == 3
            await submit("blocked", not first_background)
            assert results[-1] is BudgetBusyError
            assert calls == ["bad"] * 3 and budget.is_circuit_open("p")
            now[0] += 3
            await submit("probe", not first_background)
            await submit("healthy", first_background)
            assert results[-2:] == ["probe", "healthy"]
            assert calls == ["bad"] * 3 + ["probe", "healthy"]
            assert not budget._probes and not budget.snapshot()["open_circuits"]
            assert budget.snapshot()["active"] == budget.snapshot()["active_background"] == 0
        finally:
            await hub.llm.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["chat", "rerank", "embed"])
def test_s02_host_resolved_provider_is_guarded_without_an_explicit_id(kind):
    async def run():
        gw = LLMGateway()
        budget = AgentBudgetScheduler(capacity=1, circuit_threshold=1)
        gw.bind_budget(budget)
        calls, results = [], []

        async def fail(*args, **kwargs):
            calls.append(kind)
            raise RuntimeError("synthetic outage")

        provider = SimpleNamespace(id="actual", rerank=fail, get_embeddings=fail)
        context = SimpleNamespace(
            llm_generate=fail, get_current_chat_provider_id=lambda umo: "actual",
            get_provider_by_id=lambda pid: provider, get_all_embedding_providers=lambda: [provider],
        )
        cfg = SimpleNamespace(reply_provider="", rerank_provider="actual")
        bind_host_llm_gateway(context, gw, lambda: cfg, budget=budget)

        async def job():
            try:
                if kind == "chat":
                    await gw.chat("test")
                elif kind == "rerank":
                    await gw.rerank("test", ["a"])
                else:
                    await gw.embed(["a"])
            except RuntimeError as exc:
                results.append(type(exc))

        try:
            for _ in range(2):
                assert gw.submit_background(job, plugin_id="dynamics_memory", name="memory-extract:room")
                await asyncio.wait_for(gw._bg_q.join(), 1)
            assert results == [RuntimeError, BudgetBusyError]
            assert calls == [kind]
            assert budget.is_circuit_open("actual") and not budget.is_circuit_open("")
        finally:
            await gw.shutdown()

    asyncio.run(run())


def test_s02_host_fallback_success_does_not_credit_the_failed_model():
    async def run():
        budget = AgentBudgetScheduler(capacity=1, circuit_threshold=1)
        gateway = LLMGateway()
        gateway.bind_budget(budget)
        calls = []

        async def generate(**kwargs):
            pid = kwargs["chat_provider_id"]
            calls.append(pid)
            if pid == "primary":
                raise RuntimeError("offline")
            return "ok"

        context = SimpleNamespace(
            llm_generate=generate, get_provider_by_id=lambda pid: SimpleNamespace(id=pid),
            get_config=lambda: {"provider_settings": {"fallback_chat_models": ["backup"]}},
        )
        bind_host_llm_gateway(context, gateway, lambda: SimpleNamespace(reply_provider="primary"), budget=budget)
        assert await gateway.chat("test", provider_id="primary") == "ok"
        assert budget.is_circuit_open("primary") and not budget.is_circuit_open("backup")
        with pytest.raises(BudgetBusyError):
            await gateway.chat("test", provider_id="primary")
        assert calls == ["primary", "backup"]

    asyncio.run(run())


def test_s02_real_extractor_handles_blocked_provider_without_acknowledging_evidence(monkeypatch):
    async def run():
        now = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        hub = DynamicsHub()
        budget = AgentBudgetScheduler(capacity=1, circuit_threshold=1)
        hub.llm.bind_budget(budget)
        memory = DynamicsMemoryRuntime(Path(":memory:"), hub=hub, config={"enable_vectors": False})
        memory.config.update(provider_settings_background_llm_provider_id="test", extraction_min_turns=1)
        scope = SimpleNamespace(umo="test:GroupMessage:one", persona_id="p")
        turn = memory.store.add_evidence(EvidenceTurn(
            scope.umo, "member", "我决定周末去图书馆借一本关于地理的书。", group_id="one", persona_id="p",
        ))
        calls = []

        async def backend(prompt, **kwargs):
            calls.append(kwargs["provider_id"])
            if len(calls) == 1:
                raise RuntimeError("offline")
            return '{"memories":[],"traits":[],"events":[],"culture":[]}'

        hub.llm.bind_chat(backend)
        try:
            with pytest.raises(RuntimeError, match="offline"):
                await hub.llm.chat("foreground", provider_id="test")
            assert await schedule_extractions(memory, scope, time.time()) == 0
            assert hub.llm.stats()["bg_queued"] == 0 and hub.llm.chat_retry_after("test") > 0
            assert calls == ["test"] and budget.snapshot()["circuit_skips"] == 0
            assert memory.store.list_unextracted_evidence(scope.umo) == [turn]
            assert not memory._inflight_extractions and not memory.extraction_service._poison_counts
            now[0] += budget.circuit_max_cooldown + 1
            assert await schedule_extractions(memory, scope, time.time() + 600) == 1
            await asyncio.wait_for(hub.llm._bg_q.join(), 2)
            assert calls == ["test", "test"]
            assert not memory.store.list_unextracted_evidence(scope.umo)
            assert not budget.is_circuit_open("test") and not budget._probes
        finally:
            await hub.llm.shutdown()
            memory.dispose()

    asyncio.run(run())


def test_s01_cancelled_probe_releases_ownership_and_local_errors_do_not_reopen(monkeypatch):
    async def run():
        now = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        budget = AgentBudgetScheduler(capacity=2, circuit_threshold=1, circuit_base_cooldown=1)
        gateway = LLMGateway()
        gateway.bind_budget(budget)
        started = asyncio.Event()

        async def backend(prompt, **kwargs):
            if prompt == "trip":
                raise RuntimeError("offline")
            if prompt == "probe":
                started.set()
                await asyncio.Event().wait()
            if prompt == "bad input":
                raise ValueError("invalid")
            return "ok"

        gateway.bind_chat(backend)
        with pytest.raises(RuntimeError, match="offline"):
            await gateway.chat("trip", provider_id="p")
        now[0] += 2
        task = asyncio.create_task(gateway.chat("probe", provider_id="p"))
        await asyncio.wait_for(started.wait(), 1)
        with pytest.raises(BudgetBusyError, match="probe"):
            await gateway.chat("blocked", provider_id="p")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not budget._probes and not budget.snapshot()["active"]
        with pytest.raises(ValueError, match="invalid"):
            await gateway.chat("bad input", provider_id="p")
        assert not budget._probes and not budget.is_circuit_open("p")
        assert await gateway.chat("recover", provider_id="p") == "ok"
        assert not budget._circuits and not budget._probes

    asyncio.run(run())


@pytest.mark.parametrize("outer_id", ["resolved", "host_default"])
def test_s02_nested_host_resolution_does_not_charge_twice_or_block_own_probe(monkeypatch, outer_id):
    async def run():
        clock = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        budget = AgentBudgetScheduler(capacity=1, circuit_threshold=2, circuit_base_cooldown=1)
        gateway = LLMGateway()
        gateway.bind_budget(budget)
        calls = []

        async def generate(chat_provider_id, **kwargs):
            calls.append(chat_provider_id)
            if len(calls) < 3:
                raise RuntimeError("offline")
            return "ok"

        host = SimpleNamespace(llm_generate=generate, get_current_chat_provider_id=lambda umo: "resolved")
        bind_host_llm_gateway(host, gateway, lambda: SimpleNamespace(reply_provider=""), budget=budget)

        async def reply():
            return await gateway.chat("routed", umo="room")

        for index in range(2):
            with pytest.raises(RuntimeError, match="offline"):
                await budget.run("reply", reply, provider_id=outer_id)
            assert budget.is_circuit_open("resolved") == (index == 1)
        assert not budget.is_circuit_open("host_default")
        clock[0] += 2
        assert await budget.run("reply", reply, provider_id=outer_id) == "ok"
        assert calls == ["resolved"] * 3 and not budget._probes and not budget._circuits

    asyncio.run(run())


def test_s01_prior_probe_success_cannot_erase_a_newer_opening(monkeypatch):
    async def run():
        clock = [100.0]
        monkeypatch.setattr(budget_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        budget = AgentBudgetScheduler(capacity=2, circuit_threshold=1, circuit_base_cooldown=1)
        slow, probing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def fail(wait=False):
            if wait:
                await slow.wait()
            raise RuntimeError("offline")

        async def probe():
            probing.set()
            await finish.wait()
            return "ok"

        old = asyncio.create_task(budget.run("reply", lambda: fail(True), provider_id="p"))
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="offline"):
            await budget.run("reply", fail, provider_id="p")
        clock[0] += 2
        checking = asyncio.create_task(budget.run("reply", probe, provider_id="p"))
        await asyncio.wait_for(probing.wait(), 1)
        slow.set()
        with pytest.raises(RuntimeError, match="offline"):
            await old
        assert budget.is_circuit_open("p")
        finish.set()
        assert await checking == "ok"
        assert budget.is_circuit_open("p") and not budget._probes
        clock[0] += 3
        assert await budget.run("reply", probe, provider_id="p") == "ok"
        assert not budget._circuits and not budget._probes

    asyncio.run(run())


@pytest.mark.parametrize("background", [True, False])
def test_s02_detached_model_call_never_borrows_a_released_admission(background):
    async def run():
        gateway = LLMGateway()
        budget = AgentBudgetScheduler(capacity=1)
        gateway.bind_budget(budget)
        start, occupied, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        tasks, seen = [], []

        async def backend(prompt, **kwargs):
            seen.append((prompt, budget.foreground_busy(), budget.snapshot()["active_background"]))
            return "ok"

        async def detached():
            await start.wait()
            return await gateway.chat("child", provider_id="p")

        async def parent():
            tasks.append(asyncio.create_task(detached()))

        async def hold():
            occupied.set()
            await release.wait()

        gateway.bind_chat(backend)
        try:
            if background:
                assert gateway.submit_background(parent, name="memory-extract:room")
                await asyncio.wait_for(gateway._bg_q.join(), 1)
            else:
                await budget.run("reply", parent, provider_id="p")
            assert not budget.snapshot()["active"]
            blocker = asyncio.create_task(budget.run("reply", hold, provider_id="other"))
            await asyncio.wait_for(occupied.wait(), 1)
            start.set()
            for _ in range(5):
                await asyncio.sleep(0)
            assert not seen and budget.snapshot()["queued"] == 1
            release.set()
            await blocker
            assert await asyncio.wait_for(tasks[0], 1) == "ok"
            assert seen == [("child", not background, int(background))]
        finally:
            release.set()
            await gateway.shutdown()

    asyncio.run(run())
