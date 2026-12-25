"""Invalidation and independent waiter deadlines for concurrent embedding requests."""

import asyncio

import pytest

from chat_dynamics.sdk import LLMGateway


@pytest.mark.parametrize("switch", ["clear", "rebind", "unbind"])
@pytest.mark.parametrize("old_first", [True, False])
def test_s03_old_flight_cannot_pop_or_overwrite_replacement(switch, old_first):
    async def run():
        gateway = LLMGateway(concurrency_limit=2)
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]
        calls = []

        async def backend(texts, **kwargs):
            index = len(calls)
            calls.append(texts)
            assert index < 2
            entered[index].set()
            await release[index].wait()
            return [[1.0] * (index + 2) for _ in texts]

        async def replacement(texts, **kwargs):
            return await backend(texts, **kwargs)

        async def request():
            return await gateway.embed(["a"], provider_id="shared", timeout=2)

        gateway.bind_embed(backend)
        old = asyncio.create_task(request())
        await asyncio.wait_for(entered[0].wait(), 1)
        if switch == "clear":
            gateway.clear_embed_cache()
        else:
            if switch == "unbind":
                gateway.unbind_all()
            gateway.bind_embed(replacement)
        new = asyncio.create_task(request())
        await asyncio.wait_for(entered[1].wait(), 1)
        if old_first:
            release[0].set()
            assert await old == [[1.0, 1.0]]
            assert gateway.stats()["embed_cache_size"] == 0
            follower = asyncio.create_task(request())
            await asyncio.sleep(0)
            assert not follower.done()
        release[1].set()
        assert await new == [[1.0, 1.0, 1.0]]
        if old_first:
            assert await follower == await new
        else:
            release[0].set()
            assert await old == [[1.0, 1.0]]
        assert await request() == [[1.0, 1.0, 1.0]]
        assert calls == [["a"], ["a"]]

    asyncio.run(run())


def test_s04_waiters_have_independent_timeouts_and_cancellation():
    async def run():
        gateway = LLMGateway(default_timeout=0.025)
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def backend(texts, **kwargs):
            calls.append(texts)
            entered.set()
            await release.wait()
            return [[1.0] for _ in texts]

        gateway.bind_embed(backend)
        leader = asyncio.create_task(gateway.embed(["a"], timeout=2))
        await asyncio.wait_for(entered.wait(), 1)
        short = asyncio.create_task(gateway.embed([" a "], timeout=0.01))
        default = asyncio.create_task(gateway.embed(["a"]))
        cancelled = asyncio.create_task(gateway.embed(["a"], timeout=1))
        survivor = asyncio.create_task(gateway.embed(["a"], timeout=2))
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        done, _ = await asyncio.wait({short, default}, timeout=0.5)
        assert done == {short, default}
        for waiter in done:
            with pytest.raises(asyncio.TimeoutError):
                await waiter
        assert not leader.done() and not survivor.done()
        release.set()
        assert await leader == await survivor == await gateway.embed(["a"]) == [[1.0]]
        assert calls == [["a"]]

    asyncio.run(run())


def test_s04_mixed_batch_waiter_times_out_behind_semaphore_without_cancelling_leader():
    async def run():
        gateway = LLMGateway(concurrency_limit=1)
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def backend(texts, **kwargs):
            calls.append(texts)
            entered.set()
            await release.wait()
            return [[1.0] for _ in texts]

        gateway.bind_embed(backend)
        leader = asyncio.create_task(gateway.embed(["shared"], timeout=2))
        await asyncio.wait_for(entered.wait(), 1)
        short = asyncio.create_task(gateway.embed(["shared", "extra"], timeout=0.02))
        done, _ = await asyncio.wait({short}, timeout=0.5)
        assert short in done and isinstance(short.exception(), asyncio.TimeoutError)
        assert not leader.done() and calls == [["shared"]]
        release.set()
        assert await leader == [[1.0]]
        assert await gateway.embed(["shared", "extra"]) == [[1.0], [1.0]]
        assert calls == [["shared"], ["extra"]]

    asyncio.run(run())


def test_s04_long_waiter_can_take_over_after_short_leader_times_out():
    async def run():
        gw = LLMGateway()
        started = asyncio.Event()
        calls = []

        async def backend(texts, **kwargs):
            calls.append(texts)
            if len(calls) == 1:
                started.set()
                await asyncio.Event().wait()
            return [[1.0, 2.0]]

        gw.bind_embed(backend)
        short = asyncio.create_task(gw.embed(["shared"], timeout=0.04))
        await asyncio.wait_for(started.wait(), 1)
        long = asyncio.create_task(gw.embed(["shared"], timeout=1))
        with pytest.raises(asyncio.TimeoutError):
            await short
        assert await asyncio.wait_for(long, 1) == [[1.0, 2.0]]
        assert await gw.embed(["shared"]) == [[1.0, 2.0]]
        assert calls == [["shared"], ["shared"]]

    asyncio.run(run())
