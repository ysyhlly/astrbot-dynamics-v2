"""Unit tests for SDK concurrent middleware, embed singleflight cache, locality, and budget preemption."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

from chat_dynamics.sdk.bus import EventBus
from chat_dynamics.sdk.embed_cache import EmbedCache
from chat_dynamics.sdk.gateway import LLMGateway
from chat_dynamics.sdk.types import ReplyContext
from chat_dynamics.services.budget import AgentBudgetScheduler
from chat_dynamics.services.host_providers import resolve_provider_locality


def test_event_bus_concurrent_middleware_deterministic_order_timings_and_timeouts() -> None:
    async def _run() -> None:
        bus = EventBus(default_timeout=1.0)
        finish_order: list[str] = []

        async def slow_first(ctx: ReplyContext) -> ReplyContext:
            await asyncio.sleep(0.08)
            ctx.add_block("first", "priority-10")
            ctx.extra["from_first"] = True
            finish_order.append("first")
            return ctx

        async def fast_second(ctx: ReplyContext) -> None:
            await asyncio.sleep(0.01)
            ctx.system_blocks.append("[second]\npriority-20-seq-1")
            ctx.extra["from_second"] = ctx.umo
            finish_order.append("second")

        async def mid_third(ctx: ReplyContext) -> ReplyContext:
            await asyncio.sleep(0.04)
            ctx.add_block("third", "priority-20-seq-2")
            finish_order.append("third")
            return ctx

        bus.use("before_reply_context", "p_first", slow_first, priority=10)
        bus.use("before_reply_context", "p_second", fast_second, priority=20)
        bus.use("before_reply_context", "p_third", mid_third, priority=20)

        ctx = ReplyContext(umo="qq:group:1", group_id="1", persona_id="mika", trigger_text="hi")
        ctx.add_block("initial", "base")
        timings: dict[str, float] = {}
        timed_out: list[str] = []

        t0 = time.perf_counter()
        out = await bus.run_middleware(
            "before_reply_context",
            ctx,
            timeout=0.5,
            concurrent=True,
            hook_timings=timings,
            timed_out_plugins=timed_out,
        )
        elapsed = time.perf_counter() - t0

        # Proxy must unwrap back to the exact ReplyContext instance.
        assert out is ctx
        # Fast hook finished before slow hook, yet merged blocks strictly obey (priority, seq).
        assert finish_order[0] == "second"
        assert finish_order[-1] == "first"
        assert elapsed < 0.16
        assert ctx.system_blocks == [
            "[initial]\nbase",
            "[first]\npriority-10",
            "[second]\npriority-20-seq-1",
            "[third]\npriority-20-seq-2",
        ]
        assert ctx.extra["from_first"] is True
        assert ctx.extra["from_second"] == "qq:group:1"
        assert set(timings) == {"p_first", "p_second", "p_third"}
        assert all(ms >= 0.0 for ms in timings.values())
        assert timed_out == []

        # Timeout isolation: slow plugin times out and is recorded while fast plugin still lands.
        bus2 = EventBus(default_timeout=1.0)

        async def hangs(c: ReplyContext) -> ReplyContext:
            await asyncio.sleep(0.5)
            c.add_block("never", "late")
            return c

        async def quick(c: ReplyContext) -> ReplyContext:
            await asyncio.sleep(0.01)
            c.add_block("quick", "ok")
            return c

        bus2.use("before_reply_context", "slow_ext", hangs, priority=10)
        bus2.use("before_reply_context", "fast_ext", quick, priority=20)
        ctx2 = ReplyContext(umo="qq:group:2", group_id="2", persona_id="mika", trigger_text="yo")
        timings2: dict[str, float] = {}
        timed_out2: list[str] = []
        out2 = await bus2.run_middleware(
            "before_reply_context",
            ctx2,
            timeout=0.05,
            concurrent=True,
            hook_timings=timings2,
            timed_out_plugins=timed_out2,
        )
        assert out2 is ctx2
        assert ctx2.system_blocks == ["[quick]\nok"]
        assert timed_out2 == ["slow_ext"]
        assert "slow_ext" in timings2 and "fast_ext" in timings2

        # Sequential mode also records timings and timeouts.
        timings3: dict[str, float] = {}
        timed_out3: list[str] = []
        ctx3 = ReplyContext(umo="qq:group:3", group_id="3", persona_id="mika", trigger_text="yo")
        await bus2.run_middleware(
            "before_reply_context",
            ctx3,
            timeout=0.04,
            concurrent=False,
            hook_timings=timings3,
            timed_out_plugins=timed_out3,
        )
        assert ctx3.system_blocks == ["[quick]\nok"]
        assert timed_out3 == ["slow_ext"]
        assert set(timings3) == {"slow_ext", "fast_ext"}

    asyncio.run(_run())


def test_embed_cache_singleflight_dedup_lru_ttl_and_leader_cancel() -> None:
    async def _run() -> None:
        gw = LLMGateway(concurrency_limit=2)
        backend_calls: list[tuple[str, list[str]]] = []
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def fake_embed(texts: list[str], *, provider_id: str = "") -> list[list[float]]:
            backend_calls.append((provider_id, list(texts)))
            entered.set()
            await gate.wait()
            return [[float(len(t)), 1.0] for t in texts]

        gw.bind_embed(fake_embed)

        # Two plugins concurrently requesting the same trigger text (with whitespace differences)
        # must share a single backend call.
        t1 = asyncio.create_task(gw.embed(["今天吃什么"], provider_id="qw", plugin_id="dynamics_memory"))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        t2 = asyncio.create_task(gw.embed(["  今天吃什么  "], provider_id="qw", plugin_id="visual_media"))
        await asyncio.sleep(0.01)
        gate.set()
        v1, v2 = await asyncio.gather(t1, t2)

        assert v1 == v2 == [[5.0, 1.0]]
        assert v1[0] is not v2[0]  # returned copies are isolated from cache mutation
        assert len(backend_calls) == 1
        st = gw.stats()
        assert st["embed_cache_misses"] == 1
        assert st["embed_cache_dedup"] == 1
        assert st["embed_cache_size"] == 1

        # Subsequent call hits LRU cache with zero backend calls.
        v3 = await gw.embed(["今天吃什么"], provider_id="qw")
        assert v3 == [[5.0, 1.0]]
        assert len(backend_calls) == 1
        assert gw.stats()["embed_cache_hits"] == 1

        # Mixed batch only fetches missing items from backend.
        v_batch = await gw.embed(["今天吃什么", "晚安"], provider_id="qw")
        assert v_batch == [[5.0, 1.0], [2.0, 1.0]]
        assert len(backend_calls) == 2
        assert backend_calls[1] == ("qw", ["晚安"])

        # Different provider_id is isolated.
        await gw.embed(["今天吃什么"], provider_id="other_emb")
        assert len(backend_calls) == 3

        # clear_embed_cache() forces a fresh backend call.
        gw.clear_embed_cache()
        assert gw.stats()["embed_cache_size"] == 0
        await gw.embed(["今天吃什么"], provider_id="qw")
        assert len(backend_calls) == 4

        # Direct EmbedCache test: TTL expiration, LRU maxsize=2, and leader cancellation failover.
        cache = EmbedCache(ttl_seconds=0.04, maxsize=2)
        direct_calls = 0

        async def _simple_fetch(ts: list[str]) -> list[list[float]]:
            nonlocal direct_calls
            direct_calls += 1
            return [[float(direct_calls)] for _ in ts]

        assert await cache.get_or_fetch(["a"], fetch=_simple_fetch) == [[1.0]]
        assert await cache.get_or_fetch(["b"], fetch=_simple_fetch) == [[2.0]]
        assert await cache.get_or_fetch(["c"], fetch=_simple_fetch) == [[3.0]]  # evicts "a"
        assert cache.stats()["embed_cache_size"] == 2
        assert await cache.get_or_fetch(["a"], fetch=_simple_fetch) == [[4.0]]
        await asyncio.sleep(0.05)  # TTL expires
        assert await cache.get_or_fetch(["c"], fetch=_simple_fetch) == [[5.0]]

        # Leader cancelled while follower awaits -> follower retries cleanly and succeeds.
        first_started = asyncio.Event()
        attempts = 0

        async def _cancellable_fetch(ts: list[str]) -> list[list[float]]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_started.set()
                await asyncio.sleep(5.0)
            return [[99.0] for _ in ts]

        leader = asyncio.create_task(cache.get_or_fetch(["flight-x"], fetch=_cancellable_fetch))
        await asyncio.wait_for(first_started.wait(), timeout=1.0)
        follower = asyncio.create_task(cache.get_or_fetch(["flight-x"], fetch=_cancellable_fetch))
        await asyncio.sleep(0.01)
        leader.cancel()
        try:
            await leader
        except asyncio.CancelledError:
            pass
        assert await asyncio.wait_for(follower, timeout=1.0) == [[99.0]]
        assert attempts == 2

    asyncio.run(_run())


def test_resolve_provider_locality_local_remote_fallback_and_cache() -> None:
    lookups: list[str] = []

    providers = {
        "local_qwen": SimpleNamespace(provider_config={"api_base": "http://127.0.0.1:8081/v1"}),
        "local_ollama": SimpleNamespace(base_url="http://localhost:11434/v1"),
        "local_ipv6": SimpleNamespace(api_base="http://[::1]:8080/v1"),
        "local_docker": SimpleNamespace(client=SimpleNamespace(base_url="http://host.docker.internal:8081/v1")),
        "local_default_port": SimpleNamespace(api_base="http://localhost/v1"),
        "remote_gemini": SimpleNamespace(provider_config={"api_base": "https://generativelanguage.googleapis.com/v1beta"}),
        "remote_client": SimpleNamespace(client=SimpleNamespace(_base_url="https://api.openai.com/v1")),
    }

    class _FakeContext:
        def get_provider_by_id(self, pid: str) -> Any:
            lookups.append(pid)
            return providers.get(pid)

    ctx = _FakeContext()

    assert resolve_provider_locality(ctx, "local_qwen") == (True, "local:127.0.0.1:8081")
    assert resolve_provider_locality(ctx, "local_ollama") == (True, "local:localhost:11434")
    assert resolve_provider_locality(ctx, "local_ipv6") == (True, "local:::1:8080")
    assert resolve_provider_locality(ctx, "local_docker") == (True, "local:host.docker.internal:8081")
    assert resolve_provider_locality(ctx, "local_default_port") == (True, "local:localhost:80")
    assert resolve_provider_locality(ctx, "remote_gemini") == (False, "remote:generativelanguage.googleapis.com")
    assert resolve_provider_locality(ctx, "remote_client") == (False, "remote:api.openai.com")
    assert resolve_provider_locality(ctx, "unknown_p") == (False, "remote:unknown_p")
    assert resolve_provider_locality(None, "any_p") == (False, "remote:any_p")

    # Second lookup within TTL must hit cache without calling get_provider_by_id again.
    before = len(lookups)
    assert resolve_provider_locality(ctx, "local_qwen") == (True, "local:127.0.0.1:8081")
    assert len(lookups) == before

    # Default aliases ("", "default", "host_default") fall back to provider_manager.curr_provider_inst.
    default_ctx = SimpleNamespace(
        get_provider_by_id=lambda _pid: None,
        provider_manager=SimpleNamespace(
            curr_provider_inst=SimpleNamespace(
                id="qwen_local_main",
                provider_config={"api_base": "http://127.0.0.1:8081/v1"},
            ),
        ),
    )
    assert resolve_provider_locality(default_ctx, "") == (True, "local:127.0.0.1:8081")
    assert resolve_provider_locality(default_ctx, "default") == (True, "local:127.0.0.1:8081")
    assert resolve_provider_locality(default_ctx, "host_default") == (True, "local:127.0.0.1:8081")
    assert resolve_provider_locality(default_ctx, "HOST_DEFAULT") == (True, "local:127.0.0.1:8081")
    # Non-default unknown ID must NOT fall back to curr_provider_inst.
    assert resolve_provider_locality(default_ctx, "missing_remote_id") == (False, "remote:missing_remote_id")
    # Exact match still wins over curr_provider_inst if a provider is literally named "default".
    explicit_default_ctx = SimpleNamespace(
        get_provider_by_id=lambda pid: SimpleNamespace(api_base="https://api.example.com/v1") if pid == "default" else None,
        provider_manager=SimpleNamespace(
            curr_provider_inst=SimpleNamespace(api_base="http://127.0.0.1:8081/v1"),
        ),
    )
    assert resolve_provider_locality(explicit_default_ctx, "default") == (False, "remote:api.example.com")


def test_budget_preempts_local_same_origin_under_capacity_2_and_preserves_remote_and_other_local() -> None:
    async def _run() -> None:
        locality_map = {
            "local_qwen": (True, "local:127.0.0.1:8081"),
            "local_qwen_bg": (True, "local:127.0.0.1:8081"),
            "local_embed": (True, "local:127.0.0.1:8082"),
            "remote_gemini": (False, "remote:generativelanguage.googleapis.com"),
        }

        def resolver(pid: str) -> tuple[bool, str]:
            return locality_map.get(pid, (False, f"remote:{pid}"))

        # 1. capacity=2, local same-origin bg job IS preempted & re-queued even when slot is free.
        budget = AgentBudgetScheduler(capacity=2, reply_reserve=1, bg_idle_grace_seconds=0.06, preempt_local_same_origin=True)
        budget.bind_locality_resolver(resolver)
        gw = LLMGateway(concurrency_limit=2)
        gw.bind_budget(budget)

        bg_started = asyncio.Event()
        bg_finished = asyncio.Event()
        bg_attempts = 0

        async def fake_chat(prompt: str, *, system: str = "", provider_id: str = "") -> str:
            nonlocal bg_attempts
            bg_attempts += 1
            bg_started.set()
            if bg_attempts == 1:
                await asyncio.sleep(5.0)
            return f"ok:{prompt}"

        gw.bind_chat(fake_chat)

        async def bg_local_job() -> None:
            await gw.chat("extract memories", provider_id="local_qwen_bg")
            bg_finished.set()

        assert gw.submit_background(bg_local_job, name="memory:extract", plugin_id="dynamics_memory")
        await asyncio.wait_for(bg_started.wait(), timeout=1.0)

        # Foreground reply hits same local origin (127.0.0.1:8081) while capacity=2 still has 1 free slot.
        async def fg_reply() -> str:
            await asyncio.sleep(0.01)
            return "fg-ok"

        res = await budget.run("reply", fg_reply, provider_id="local_qwen", acquire_timeout=1.0)
        assert res == "fg-ok"
        assert budget.snapshot()["preempted"] == 1
        assert gw.stats()["errors"] == 0
        # bg_idle_grace_seconds must remain active regardless of capacity=2.
        assert budget.foreground_idle_remaining() > 0.0

        await asyncio.wait_for(bg_finished.wait(), timeout=2.0)
        assert bg_attempts == 2

        # 2. Remote bg job is NEVER preempted when capacity is available.
        remote_started = asyncio.Event()
        remote_release = asyncio.Event()
        remote_done = asyncio.Event()
        remote_attempts = 0

        async def fake_chat_remote(prompt: str, *, system: str = "", provider_id: str = "") -> str:
            nonlocal remote_attempts
            remote_attempts += 1
            remote_started.set()
            await remote_release.wait()
            return "remote-ok"

        gw.bind_chat(fake_chat_remote)
        # Wait past grace window so remote job starts immediately.
        await asyncio.sleep(0.08)

        async def bg_remote_job() -> None:
            await gw.chat("cloud extract", provider_id="remote_gemini")
            remote_done.set()

        assert gw.submit_background(bg_remote_job, name="memory:cloud", plugin_id="dynamics_memory")
        await asyncio.wait_for(remote_started.wait(), timeout=1.0)

        res2 = await budget.run("reply", fg_reply, provider_id="local_qwen", acquire_timeout=1.0)
        assert res2 == "fg-ok"
        assert budget.snapshot()["preempted"] == 1  # unchanged!
        remote_release.set()
        await asyncio.wait_for(remote_done.wait(), timeout=1.0)
        assert remote_attempts == 1

        # 3. Different local origin (port 8082 vs 8081) is NOT preempted when capacity is available.
        other_started = asyncio.Event()
        other_release = asyncio.Event()
        other_done = asyncio.Event()

        async def fake_chat_other(prompt: str, *, system: str = "", provider_id: str = "") -> str:
            other_started.set()
            await other_release.wait()
            return "other-ok"

        gw.bind_chat(fake_chat_other)
        await asyncio.sleep(0.08)

        async def bg_other_local() -> None:
            await gw.chat("other port", provider_id="local_embed")
            other_done.set()

        assert gw.submit_background(bg_other_local, name="memory:other_local", plugin_id="dynamics_memory")
        await asyncio.wait_for(other_started.wait(), timeout=1.0)

        assert await budget.run("reply", fg_reply, provider_id="local_qwen", acquire_timeout=1.0) == "fg-ok"
        assert budget.snapshot()["preempted"] == 1  # unchanged!
        other_release.set()
        await asyncio.wait_for(other_done.wait(), timeout=1.0)

        # 4. purpose="decision" is priority 0 and preempts same-origin local bg job.
        dec_bg_started = asyncio.Event()
        dec_bg_done = asyncio.Event()
        dec_attempts = 0

        async def fake_chat_dec(prompt: str, *, system: str = "", provider_id: str = "") -> str:
            nonlocal dec_attempts
            dec_attempts += 1
            dec_bg_started.set()
            if dec_attempts == 1:
                await asyncio.sleep(5.0)
            return "ok"

        gw.bind_chat(fake_chat_dec)
        await asyncio.sleep(0.08)

        async def bg_for_dec() -> None:
            await gw.chat("bg", provider_id="local_qwen_bg")
            dec_bg_done.set()

        assert gw.submit_background(bg_for_dec, name="memory:dec_test", plugin_id="dynamics_memory")
        await asyncio.wait_for(dec_bg_started.wait(), timeout=1.0)

        assert await budget.run("decision", fg_reply, provider_id="local_qwen", acquire_timeout=1.0) == "fg-ok"
        assert budget.snapshot()["preempted"] == 2
        await asyncio.wait_for(dec_bg_done.wait(), timeout=2.0)
        assert dec_attempts == 2

        # 5. Disabling preempt_local_same_origin via configure() prevents preemption when capacity is available.
        budget.configure(preempt_local_same_origin=False)
        nop_started = asyncio.Event()
        nop_release = asyncio.Event()
        nop_done = asyncio.Event()

        async def fake_chat_nop(prompt: str, *, system: str = "", provider_id: str = "") -> str:
            nop_started.set()
            await nop_release.wait()
            return "ok"

        gw.bind_chat(fake_chat_nop)
        await asyncio.sleep(0.08)

        async def bg_nop() -> None:
            await gw.chat("bg", provider_id="local_qwen_bg")
            nop_done.set()

        assert gw.submit_background(bg_nop, name="memory:nop", plugin_id="dynamics_memory")
        await asyncio.wait_for(nop_started.wait(), timeout=1.0)

        assert await budget.run("reply", fg_reply, provider_id="local_qwen", acquire_timeout=1.0) == "fg-ok"
        assert budget.snapshot()["preempted"] == 2  # unchanged!
        nop_release.set()
        await asyncio.wait_for(nop_done.wait(), timeout=1.0)

        await gw.shutdown()

    asyncio.run(_run())
