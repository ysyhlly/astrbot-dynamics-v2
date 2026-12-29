"""Jev transport failures degrade decisions without spending extra model calls."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from chat_dynamics.sdk import LLMGateway
from chat_dynamics.services import budget
from chat_dynamics.services.decider import BuiltinParticipationDecider
from chat_dynamics.services.jev_adapter import CURRENT_DECISION_UMO, bind_host_jev_evaluator


def turn():
    return DecisionInput(
        umo="qq:GroupMessage:42", group_id="42", user_id="u", sender_name="visitor",
        text="周末有什么推荐的活动吗？", msg_id="m1", persona_id="alice",
        vibe_mode=GroupChatMode.FAST_BANTER, telemetrics=RoomTelemetrics(), routing=RoutingResult(),
    )


def answers(questions):
    choices = dict(completion="complete", action="reply", state="casual", length="normal", reason="open_group_topic")
    return {
        key: {"type": "noul", "noul": 0.95} if key == "join" else {
            "type": "choice", "choice": choices[key], "confidence": 1.0,
            "probabilities": {option: float(option == choices[key]) for option in spec["criteria"]},
        }
        for key, spec in questions.items()
    }


def host(provider):
    usage = []
    decider = BuiltinParticipationDecider(LLMGateway(), decision_provider=provider.id)
    context = SimpleNamespace(provider_manager=SimpleNamespace(curr_decision_provider_inst=provider))
    bind_host_jev_evaluator(context, decider, lambda: None, usage_recorder=usage.append)
    return decider, usage, context.provider_manager


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.RemoteProtocolError])
def test_completion_and_ambient_share_live_backoff_but_replay_and_other_providers_do_not(error):
    calls = []

    async def evaluate(*, state, questions):
        calls.append(CURRENT_DECISION_UMO.get())
        if len(calls) <= 2:
            raise error("offline")
        return answers(questions)

    async def run():
        provider = SimpleNamespace(id="A", systemone_evaluate=evaluate)
        decider, usage, manager = host(provider)
        original = turn()
        direct = replace(original, explicit_mention=True, text="我跟你说个事")
        assert (await decider(original)).reason == "jev_failed_fallback"
        assert (await decider(direct)).backend == "builtin:direct"
        skipped = await decider(replace(original, umo="qq:GroupMessage:43", group_id="43"))
        assert not skipped.should_reply and skipped.reason == "jev_backoff"
        assert (await decider(direct)).should_reply
        assert (await decider(replace(original, explicit_reply_to_bot=True))).should_reply
        assert (await decider(replace(direct, text="别回了"))).reason == "boundary_or_sensitive"
        other = RoutingResult(addressee_ids=("third",), addressee_confidence=0.95)
        assert (await decider(replace(original, routing=other))).reason == "other_recipient"
        assert calls == [original.umo] * 2
        assert [row["ok"] for row in usage] == [False, False]
        replay = decider.for_replay({"decision_provider": "A"})
        assert (await replay(original)).backend == "builtin:jev"
        assert (await decider(original)).reason == "jev_backoff"
        decider.configure(decision_provider="missing")
        assert (await decider(original)).reason == "jev_backoff"
        manager.curr_decision_provider_inst = SimpleNamespace(id="B", systemone_evaluate=evaluate)
        assert (await decider(original)).backend == "builtin:jev"
        assert [row["provider_id"] for row in usage] == ["A", "A", "A", "B"]
        assert not CURRENT_DECISION_UMO.get()

    asyncio.run(run())


def test_outer_deadline_counts_once_after_dispatch_and_cancelled_probe_is_released(monkeypatch):
    now = 100.0
    monkeypatch.setattr(budget, "time", SimpleNamespace(monotonic=lambda: now))

    async def run():
        nonlocal now
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def post(url, *, json):
            calls.append(url)
            started.set()
            await release.wait()
            return httpx.Response(200, json={"answers": answers(json["questions"])})

        provider = SimpleNamespace(
            id="A", is_systemone_provider=True, model="decision-model", base_url="https://example.invalid/jev",
            client=SimpleNamespace(post=post), request_semaphore=asyncio.Semaphore(1),
        )
        decider, usage, _ = host(provider)
        decider.timeout = 0.02
        original = turn()
        for _ in range(2):
            assert (await decider(original)).reason == "jev_failed_fallback"
        assert len(usage) == len(calls) == 2
        assert all(not row["ok"] and "TimeoutError" in row["error"] for row in usage)
        assert (await decider(original)).reason == "jev_backoff"
        now += 30
        decider.timeout = 2
        started.clear()
        probe = asyncio.create_task(decider(original))
        await asyncio.wait_for(started.wait(), timeout=1)
        assert (await decider(original)).reason == "jev_backoff"
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        release.set()
        assert (await decider(original)).backend == "builtin:jev"
        assert (await decider(original)).backend == "builtin:jev"
        assert len(calls) == 5 and [row["ok"] for row in usage] == [False, False, True, True]
        assert not provider.request_semaphore.locked()

    asyncio.run(run())


def test_only_consecutive_transport_errors_extend_backoff(monkeypatch):
    now = 100.0
    monkeypatch.setattr(budget, "time", SimpleNamespace(monotonic=lambda: now))
    errors = [ConnectionError, RuntimeError, ConnectionError, TimeoutError, TimeoutError, TimeoutError, TimeoutError]

    async def evaluate(state, questions):
        if errors:
            raise errors.pop(0)("upstream failure")
        return answers(questions)

    async def run():
        nonlocal now
        decider = BuiltinParticipationDecider(LLMGateway(), jev_evaluator=evaluate)
        for _ in range(4):
            assert (await decider(turn())).reason == "jev_failed_fallback"
        for delay in (30, 60, 120, 120):
            now += delay - 1
            assert (await decider(turn())).reason == "jev_backoff"
            now += 1
            expected = "builtin:fallback" if errors else "builtin:jev"
            assert (await decider(turn())).backend == expected

    asyncio.run(run())


def test_waiting_for_http_slot_never_records_usage_or_opens_circuit():
    async def run():
        calls = []

        async def post(url, *, json):
            calls.append(url)
            await asyncio.sleep(0)
            raise httpx.ConnectError("offline")

        sem = asyncio.Semaphore(1)
        provider = SimpleNamespace(
            id="A", is_systemone_provider=True, model="decision-model", base_url="https://example.invalid/jev",
            client=SimpleNamespace(post=post), request_semaphore=sem,
        )
        decider, usage, _ = host(provider)
        decider.timeout = 0.02
        async with sem:
            for _ in range(2):
                assert (await decider(turn())).reason == "jev_busy"
        assert not calls and not usage
        decider.timeout = 1
        results = await asyncio.gather(*(decider(turn()) for _ in range(5)))
        assert [item.reason for item in results] == ["jev_failed_fallback"] * 2 + ["jev_backoff"] * 3
        assert len(usage) == len(calls) == 2

    asyncio.run(run())
