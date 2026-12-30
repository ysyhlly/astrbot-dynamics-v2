"""The panel must report the capacity enforced by both live admission gates."""

import asyncio

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub


async def check_capacity(host, limit, active, queued=0):
    for endpoint in ("overview", "health"):
        status, payload = await host.dispatch_http("GET", f"/api/dynamics/core/{endpoint}")
        assert status == 200
        budget = payload["budget"]
        assert budget["active"] == active
        assert budget["queued"] == queued
        assert budget["capacity"] == payload["gateway"]["concurrency_limit"] == limit
        assert budget["max_concurrency"] == limit


async def resize(host, limit):
    status, data = await host.dispatch_http(
        "POST", "/api/dynamics/core/config", body={"config": {"max_concurrent_agents": limit}},
    )
    assert status == 200 and data["config"]["max_concurrent_agents"] == limit


def test_overview_follows_real_gateway_admission_and_reload(tmp_path):
    async def run():
        reset_hub()
        plugin = ChatDynamicsPlugin(object(), config={}, data_dir=tmp_path)
        host = plugin.web_host
        started = [asyncio.Event() for _ in range(4)]
        release = [asyncio.Event() for _ in started]

        async def backend(prompt, **kwargs):
            index = int(prompt)
            started[index].set()
            await release[index].wait()
            return prompt

        gateway = plugin.handle.hub.llm
        gateway.bind_chat(backend)
        jobs = [asyncio.create_task(gateway.chat(str(i))) for i in range(4)]
        try:
            await asyncio.wait_for(started[1].wait(), 2)
            await check_capacity(host, 2, active=2, queued=2)
            await resize(host, 4)
            await asyncio.wait_for(started[3].wait(), 2)
            await check_capacity(host, 4, active=4)
            for event in release[:3]:
                event.set()
            await asyncio.gather(*jobs[:3])
            await check_capacity(host, 4, active=1)
            await resize(host, 3)
            await check_capacity(host, 3, active=1)
        finally:
            for event in release:
                event.set()
            await asyncio.gather(*jobs, return_exceptions=True)
            await plugin.terminate()

        reloaded = ChatDynamicsPlugin(object(), config={}, data_dir=tmp_path)
        try:
            await check_capacity(reloaded.web_host, 3, active=0)
        finally:
            await reloaded.terminate()

    asyncio.run(run())
