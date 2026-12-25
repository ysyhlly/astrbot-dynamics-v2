"""R01 and R03. Real model center, simulated host calls and deterministic async barriers."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest
from test_model_center import LOCAL, WORLD, choose
from test_model_center import stack as stack

from chat_dynamics.sdk import LLMGateway, ReplyContext, ToolCapability, get_hub
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from chat_dynamics.services.reply_route import StaleRoute
from dynamics_world.models import HorizonCandidate
from dynamics_world.services.horizons_helpers import run_independent_review


def prepare_switch(s):
    s.w.config_service.update({"allow_same_provider_for_review": True})
    req = choose(s, "local")
    req["form"]["links"][WORLD] = "follow"
    req.pop("template")
    report = s.center.preview(req)
    assert not report["blocked"]
    return dict(req, ticket=report["ticket"], confirm=True)


def turn(private, text="查一下包裹到哪了"):
    origin = "qa:FriendMessage:1" if private else "qa:GroupMessage:7"
    return ReplyContext(origin, "" if private else "7", "p", text, sender_id="s", extra={
        "event": NS(unified_msg_origin=origin, get_sender_id=lambda: "s"),
        "_cached_persona_prompt": "假宿主", "_tiered_tools": True, "is_private": private,
        "tool_profile": "full" if "包裹" in text else "lean",
    })


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("action", ["switch", "replace", "already_called"])
def test_agent_dispatch_revalidation(stack, private, action):
    s = stack
    request = prepare_switch(s)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def permission(*a, **kw):
        if action != "already_called":
            entered.set()
            await release.wait()

    async def tool(*a, **kw):
        calls.append("tool")
        return "ok"

    async def agent(*, tools, chat_provider_id, **kw):
        calls.append(chat_provider_id)
        await tools.tools[0].call(None)
        entered.set()
        await release.wait()
        raise RuntimeError("simulated agent failure")

    async def plain(**kw):
        calls.append("plain:" + kw["chat_provider_id"])
        return "unexpected"

    item = NS(name="mcp_delivery", active=True, call=tool, check_permission=permission)
    registry = NS(tools=[item], get_tool=lambda name: item if name == item.name else None)
    s.ctx.provider_manager = NS(llm_tools=NS(get_full_tool_set=lambda: registry))
    s.ctx.tool_loop_agent, s.ctx.llm_generate = agent, plain
    owner = get_hub().register_extension("demo", "1")
    owner.register_tool(ToolCapability(item.name, "物流查询", ("快递",)))

    async def run():
        task = asyncio.create_task(s.core._generate_host_reply(turn(private), None))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if action == "replace":
                s.ctx.models["a"].client.base_url = "https://swapped.invalid"
            else:
                s.center.commit(request)
                assert s.core.scheduler.resolve_reply_provider_id(is_private=private) == LOCAL
        finally:
            release.set()
        assert await asyncio.wait_for(task, 2) == ""
        assert calls == (["a", "tool"] if action == "already_called" else [])

    asyncio.run(run())


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("stage", ["queued", "fallback"])
def test_plain_reply_rechecks_after_queue_and_before_every_fallback(stack, private, stage):
    s = stack
    entered, release, calls = asyncio.Event(), asyncio.Event(), []
    s.ctx.get_config = lambda **kw: {"provider_settings": {"fallback_chat_models": ["b"]}}
    request = prepare_switch(s)

    async def gen(**kw):
        calls.append(kw["chat_provider_id"])
        entered.set()
        await release.wait()
        raise RuntimeError("unavailable")

    s.ctx.llm_generate = gen

    async def run():
        gw = s.core.handle.hub.llm
        if stage == "queued":
            class Gate(asyncio.Semaphore):
                async def acquire(self):
                    entered.set()
                    await release.wait()
                    return await super().acquire()

            gw._sem, gw._sem_loop = Gate(1), asyncio.get_running_loop()
        task = asyncio.create_task(s.core._generate_host_reply(turn(private, "今天过得如何"), None))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            s.center.commit(request)
        finally:
            release.set()
        assert await task == ""
        assert calls == ([] if stage == "queued" else ["a"])

    asyncio.run(run())


def test_center_rechecks_sdk_during_resolution(stack):
    s = stack
    request = prepare_switch(s)
    entered, release = asyncio.Event(), asyncio.Event()

    async def active(umo):
        entered.set()
        await release.wait()
        return "a"

    s.ctx.get_current_chat_provider_id = active
    gw = LLMGateway()
    bind_host_llm_gateway(s.ctx, gw, lambda: NS(reply_provider=""), get_tuning=lambda: s.core.scheduler.runtime_tuning)

    async def run():
        task = asyncio.create_task(gw.chat("hi"))
        await asyncio.wait_for(entered.wait(), 2)
        s.center.commit(request)
        release.set()
        with pytest.raises(StaleRoute):
            await task

    asyncio.run(run())


def test_preview_checks_inherited_and_aliased_services_and_fallbacks(stack):
    s = stack
    s.w.config_service.update({"review_provider": ""})
    assert any("独立审查" in err for err in s.center.preview(choose(s, main="b"))["blocked"])
    s.w.config_service.update({"review_provider": "a"})
    assert any("同一服务" in err for err in s.center.preview(choose(s, main="b"))["blocked"])
    s.w.config_service.update({"review_provider": "c"})
    s.ctx.get_config = lambda **kw: {"provider_settings": {"fallback_chat_models": ["a"]}}
    req = choose(s, main="b")
    report = s.center.preview(req)
    assert not report["blocked"] and any("后备" in note for note in report["notes"])
    s.ctx.models["b"].provider_config["provider_source_id"] = "same"
    s.ctx.models["c"].provider_config["provider_source_id"] = "same"
    with pytest.raises(ValueError, match="重新预览"):
        s.center.commit(dict(req, ticket=report["ticket"], confirm=True))
    assert s.center.preview(choose(s, main="b"))["blocked"]
    s.w.config_service.update({"allow_same_provider_for_review": True})
    report = s.center.preview(choose(s, main="b"))
    assert not report["blocked"] and any("已允许" in note for note in report["notes"])


@pytest.mark.parametrize(("review", "allow", "expected", "calls"), [
    ("a", False, "pending_review", []), ("", False, "pending_review", []),
    ("b", False, "pending_review", []), ("c", False, "approved", ["c"]),
    ("offline", False, "pending_review", []), ("", True, "approved", ["a"]),
])
def test_actual_review_gate(stack, review, allow, expected, calls):
    sent = []

    async def gen(**kw):
        sent.append(kw["chat_provider_id"])
        return NS(completion_text='{"verdict":"approve"}')

    stack.ctx.llm_generate = gen
    state, reason = asyncio.run(run_independent_review(
        stack.w.handle, title="庭院", proposal={"digest": "一朵花"}, used_llm=True, review_mode="llm",
        analysis_provider="a", review_provider=review, allow_same_provider_for_review=allow,
    ))
    assert state == expected and sent == calls
    if allow:
        assert "允许同源" in reason


@pytest.mark.parametrize("failed", ["a", "c"])
def test_reading_cycle_binds_actual_analysis_and_forbids_shared_fallback(stack, failed):
    s = stack
    sent = []
    s.ctx.get_config = lambda **kw: {"provider_settings": {"fallback_chat_models": ["c" if failed == "a" else "b"]}}
    s.w.horizons.review_mode = "llm"
    s.w.store.upsert_candidate(HorizonCandidate(
        persona_id="p", candidate_id="book", title="庭院", source_kind="bilibili",
        full_text="一朵花", content_ready=True, meta={"watch_mode": "metadata_only"},
    ))

    async def gen(**kw):
        pid = kw["chat_provider_id"]
        sent.append(pid)
        if pid == failed:
            raise RuntimeError("fake outage")
        return NS(completion_text=json.dumps({"digest": "a flower", "verdict": "approve"}))

    s.ctx.llm_generate = gen
    result = asyncio.run(s.w.horizons.run_idle_reading_cycle("p", force=True, candidate_id="book"))
    assert result["note"]["review_state"] == "pending_review"
    assert sent == ["a", "c"]


def test_review_without_verified_host_metadata_remains_pending():
    gw = LLMGateway()
    sent = []

    async def gen(**kw):
        sent.append(kw["chat_provider_id"])
        return '{"verdict":"approve"}'

    bind_host_llm_gateway(NS(llm_generate=gen), gw, lambda: NS(reply_provider="a"))
    for review in ("", "a", "other"):
        state, _ = asyncio.run(run_independent_review(
            NS(llm=gw), title="小院", proposal={"digest": "花"}, used_llm=True, review_mode="llm",
            analysis_provider="a", review_provider=review,
        ))
        assert state == "pending_review"
    assert sent == []


def test_independent_fallback_is_allowed_and_checked_at_dispatch(stack):
    sent = []
    stack.ctx.get_config = lambda **kw: {"provider_settings": {"fallback_chat_models": ["loop"]}}

    async def gen(**kw):
        sent.append(kw["chat_provider_id"])
        if sent[-1] == "c":
            raise RuntimeError("offline")
        return '{"verdict":"approve"}'

    stack.ctx.llm_generate = gen
    state, _ = asyncio.run(run_independent_review(
        stack.w.handle, title="小院", proposal={"digest": "花"}, used_llm=True, review_mode="llm",
        analysis_provider="a", review_provider="c",
    ))
    assert state == "approved" and sent == ["c", "loop"]
