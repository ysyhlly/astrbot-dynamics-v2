"""Exercise the foreground scheduler, scoped gateway, and host's ordered fallback list together."""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest
from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

from chat_dynamics.sdk import LLMGateway, ReplyContext
from chat_dynamics.services import budget as budget_module
from chat_dynamics.services import host_adapter, host_providers, reply_route
from chat_dynamics.services.budget import AgentBudgetScheduler, BudgetBusyError
from chat_dynamics.services.provider_failure import ProviderAuthError

ROOM = "qq:GroupMessage:42"


class Host:
    def __init__(self, fallbacks):
        self.calls = []
        self.failures = {}
        self.fallbacks = fallbacks
        self.providers = {pid: NS(id=pid, provider_config={"enable": pid != "disabled"})
                          for pid in ("primary", "next", "backup", "disabled")}

    def get_provider_by_id(self, pid):
        return self.providers.get(pid)

    def get_config(self, umo):
        return {"provider_settings": {"fallback_chat_models": self.fallbacks if umo == ROOM else []}}

    async def llm_generate(self, chat_provider_id, **kwargs):
        self.calls.append(chat_provider_id)
        if chat_provider_id in self.failures:
            raise self.failures[chat_provider_id]
        return "早啊，今天还挺暖和的。"


def _trip(budget, pid, error=None):
    with pytest.raises(RuntimeError), budget.provider_circuit(pid):
        raise error or RuntimeError("503 offline")


@pytest.mark.parametrize("fallbacks", [[], ["primary", "missing", "disabled", "next", "backup"]])
def test_scheduler_uses_only_configured_healthy_fallback_or_reports_circuit(tmp_path, fallbacks):
    async def run():
        sent, usage = [], []
        host = Host(fallbacks)

        async def generate(ctx, _decision):
            return await reply_route.dispatch(plugin, ctx, host_adapter.generate_host_reply)

        async def approve(*_):
            return _jev_answers(join=.95, action="reply", confidence=.94)

        hub, scheduler, store = _make_scheduler(tmp_path, reply_generator=generate, sent_records=sent)
        plugin = NS(scheduler=scheduler, context=host, raw_config={}, handle=scheduler.handle)
        scheduler.config.reply_provider = "primary"
        scheduler.decider.bind_jev_evaluator(approve)
        hub.llm.set_usage_listener(usage.append)
        budget = scheduler.budget
        budget.circuit_threshold = 1
        host_adapter.bind_host_llm_gateway(host, scheduler.handle.llm, lambda: scheduler.config, budget=budget)
        _trip(budget, "primary")
        _trip(budget, "next")
        try:
            await scheduler.ingest_message(umo=ROOM, group_id="42", user_id="u", sender_name="小禾",
                                           text="早啊", msg_id="hello", mentioned_users=["bot"], bot_id="bot", immediate=True)
            assert scheduler.config.reply_provider == "primary"
            assert budget.is_circuit_open("primary") and budget.is_circuit_open("next")
            assert not budget._probes and not budget.snapshot()["active"]
            if fallbacks:
                assert host.calls == ["backup"]
                assert any(r.provider_id == "backup" and r.ok for r in usage)
                assert sent and all(not row[3].get("fallback_notice") for row in sent)
            else:
                assert not host.calls
                row = store.fetchone("SELECT decision_json FROM decision_snapshots WHERE msg_id='hello'")
                outcome = json.loads(row["decision_json"])
                assert outcome["reason"] == "reply_error:circuit_open"
                assert outcome["failure_stage"] == "admission" and outcome["retry_after_seconds"] > 0
                assert not outcome["generated"]
        finally:
            await scheduler.close()
            store.close()

    asyncio.run(run())


def test_middle_circuit_is_skipped_and_auth_never_falls_through():
    async def run():
        budget = AgentBudgetScheduler(circuit_threshold=1)
        host = Host(["next", "backup"])
        llm = LLMGateway()
        host_adapter.bind_host_llm_gateway(host, llm, lambda: NS(reply_provider="primary"), budget=budget)
        _trip(budget, "next")
        host.failures["primary"] = RuntimeError("503 offline")
        assert await llm.chat("test", provider_id="primary", umo=ROOM)
        assert host.calls == ["primary", "backup"]
        assert budget.snapshot()["open_circuits"]["primary"]["failures"] == 1
        assert budget.snapshot()["open_circuits"]["next"]["failures"] == 1
        assert not budget._probes
        host.failures["backup"] = RuntimeError("HTTP 401 token_revoked")
        with pytest.raises(ProviderAuthError):
            await llm.chat("test", provider_id="backup", umo=ROOM)
        assert not budget.may_skip_circuit("backup")
        assert host.calls == ["primary", "backup", "backup"]

    asyncio.run(run())


def test_probe_lifetime_and_read_only_cooldown(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(budget_module, "time", NS(monotonic=lambda: clock[0]))
    budget = AgentBudgetScheduler(circuit_threshold=1, circuit_base_cooldown=5)
    _trip(budget, "primary")
    assert budget.circuit_retry_after("primary") == 5
    assert not budget.circuit_retry_after("other") and not budget.snapshot()["circuit_skips"]
    clock[0] += 5
    assert budget.circuit_retry_after("primary") == 0
    with budget.provider_circuit("primary"):
        assert budget.circuit_retry_after("primary") > 0
        assert not budget.may_skip_circuit("primary")
        with pytest.raises(BudgetBusyError) as caught, budget.provider_circuit("primary"):
            pytest.fail("only one probe permitted")
        assert caught.value.reason == "probe_busy" and caught.value.retry_after > 0
    assert budget.circuit_retry_after("primary") == 0 and not budget._probes


def test_half_open_backup_keeps_its_own_probe_and_primary_recovers(monkeypatch):
    async def run():
        clock = [10.0]
        monkeypatch.setattr(budget_module, "time", NS(monotonic=lambda: clock[0]))
        budget = AgentBudgetScheduler(circuit_threshold=1, circuit_base_cooldown=5)
        host = Host(["next", "backup"])
        llm = LLMGateway()
        host_adapter.bind_host_llm_gateway(host, llm, lambda: NS(reply_provider="primary"), budget=budget)
        _trip(budget, "next")
        clock[0] += 5
        _trip(budget, "primary")

        async def turn():
            ctx = ReplyContext(ROOM, "42", "p", "早啊", "u", "小禾", extra={"tool_profile": "lean"})
            return await host_adapter.generate_host_reply(host, llm, ctx, configured_provider_id="primary")

        assert await budget.run("reply", turn, provider_id="next")
        assert host.calls == ["next"] and not budget._probes
        clock[0] += 5
        assert await budget.run("reply", turn, provider_id="primary")
        assert host.calls == ["next", "primary"] and not budget._probes and not budget._circuits

    asyncio.run(run())


def test_removing_session_fallback_during_semaphore_wait_prevents_dispatch():
    async def run():
        budget = AgentBudgetScheduler(capacity=2, circuit_threshold=1)
        host = Host(["backup"])
        host.config = {"provider_settings": {"fallback_chat_models": ["backup"]}}
        llm = LLMGateway(concurrency_limit=1)
        host_adapter.bind_host_llm_gateway(host, llm, lambda: NS(reply_provider="primary"), budget=budget)
        _trip(budget, "primary")
        ctx = ReplyContext(ROOM, "42", "p", "早啊", "u", "小禾", extra={"tool_profile": "lean"})
        llm._sem_loop = asyncio.get_running_loop()
        llm._sem = asyncio.Semaphore(0)
        task = asyncio.create_task(host_adapter.generate_host_reply(host, llm, ctx, configured_provider_id="primary"))
        for _ in range(25):
            if budget.snapshot()["active"]:
                break
            await asyncio.sleep(0)
        assert budget.snapshot()["active"] == 1
        host.fallbacks.clear()
        llm._sem.release()
        with pytest.raises(reply_route.StaleRoute):
            await asyncio.wait_for(task, 1)
        assert not host.calls and not budget.is_circuit_open("backup")

    asyncio.run(run())


@pytest.mark.parametrize("flag", ["_core_local_text", "_models_local_text", "image_attachments", "_untrusted_media",
                                  "_group_video", "_vision_bound", "_outfit_request"])
def test_restricted_turns_retain_their_route(flag):
    ctx = ReplyContext(ROOM, "42", "p", "早啊", "u", "小禾", extra={"tool_profile": "lean", flag: True})
    budget = NS(reply_fallback=lambda *_: pytest.fail("restricted route must not resolve backups"))
    assert not host_providers.text_reply_fallback(budget, ctx, "primary")


def test_queue_full_and_timeout_are_distinct():
    async def run():
        budget = AgentBudgetScheduler(capacity=1, max_queue=1)
        release = asyncio.Event()
        busy = asyncio.create_task(budget.run("reply", release.wait))
        await asyncio.sleep(0)
        waiting = asyncio.create_task(budget.run("reply", release.wait, acquire_timeout=0.1))
        await asyncio.sleep(0)
        with pytest.raises(BudgetBusyError) as full:
            await budget.run("reply", release.wait)
        with pytest.raises(BudgetBusyError) as timeout:
            await waiting
        release.set()
        await busy
        assert full.value.reason == "queue_full" and timeout.value.reason == "queue_timeout"
        assert not budget.snapshot()["queued"] and not budget.snapshot()["active"]

    asyncio.run(run())
