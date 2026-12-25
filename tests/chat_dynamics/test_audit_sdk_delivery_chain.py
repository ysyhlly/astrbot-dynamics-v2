"""SDK timeouts and closed-turn policies must hold at each external call site."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from test_audit_visual_delivery import ROOM, event_for, plugin_for

from chat_dynamics.sdk import DynamicsHub, reset_hub
from chat_dynamics.sdk.slots import SlotRegistry
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from dynamics_world.services.horizons_helpers import invoke_adapter
from visual_media.models import StickerEntry
from visual_media.services.commands import send_tool_images


@pytest.mark.parametrize("method", ["job", "sticker", "no_handle"])
@pytest.mark.parametrize("replacement", [True, False])
def test_s05_v14_stale_tool_output_never_falls_back_to_direct_send(tmp_path, method, replacement):
    async def run():
        hub = reset_hub()
        plugin = plugin_for(tmp_path)
        event = event_for()
        path = tmp_path / "late.png"
        path.write_bytes(b"placeholder")
        plugin.runtime.store.upsert_sticker(StickerEntry("cat", "cat", str(path)))
        release = asyncio.Event()

        async def send():
            await release.wait()
            if method == "job":
                result = await plugin._deliver_tool_job(event, {"ok": True, "job": {"output_paths": [str(path)]}})
            elif method == "sticker":
                result = await plugin.visual_send_sticker(event, "cat")
            else:
                statuses = []
                assert not await send_tool_images(event, [str(path)], outcomes=statuses)
                assert statuses == ["stage_rejected"]
                return
            assert not result["delivered"] and result["staged_count"] == 0
            assert result["delivery_results"] == [{"index": 0, "status": "stage_rejected"}]

        try:
            with hub.open_turn_staging(ROOM, {}) as original:
                task = asyncio.create_task(send())
            release.set()
            if replacement:
                with hub.open_turn_staging(ROOM, {}) as new:
                    await task
                    assert not new.attachments
            else:
                await task
            assert not original.attachments
            event.send.assert_not_called()
            plugin.context.send_message.assert_not_called()
        finally:
            plugin.runtime.stop()
            reset_hub()

    asyncio.run(run())


@pytest.mark.parametrize("slot", ["chat.decider", "chat.pacer"])
def test_s10_manual_scheduler_strategy_obeys_registry_timeout(slot):
    async def run():
        hub = DynamicsHub()
        slots = hub.slots = SlotRegistry(max_failures=1, default_timeout=0.05)
        go = threading.Event()
        started = threading.Event()
        closed = threading.Event()

        def busy():
            started.set()
            go.wait(0.4)
            closed.set()
            return "late"

        slots.register(slot, "test", "isolated-provider", busy)
        slots.set_active(slot, "test")
        try:
            value = await CoreDialogueScheduler._invoke_slot(
                SimpleNamespace(hub=hub), slot, lambda fn: fn(), str, lambda: "builtin",
            )
            assert value == "builtin" and slots.is_circuit_open(slot, "test")
            assert started.is_set() and not closed.is_set()
        finally:
            go.set()
            await asyncio.to_thread(closed.wait, 1)
            await hub.llm.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("style", ["function", "object"])
def test_s10_world_source_timeout_does_not_block_loop(style):
    async def run():
        go = threading.Event()
        returned = threading.Event()

        def slow(*args, **kwargs):
            go.wait(.35)
            returned.set()
            return {}

        handler = slow if style == "function" else SimpleNamespace(poll=slow)
        try:
            with pytest.raises(asyncio.TimeoutError):
                await invoke_adapter(handler, "poll", ("source",), {"action": "poll"}, .05)
            assert not returned.is_set()
        finally:
            go.set()
            await asyncio.to_thread(returned.wait, 1)

    asyncio.run(run())
