"""Exercise the real poll/fetch paths when their selected registration is superseded."""
import asyncio
import sys
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import callbacks, reset_hub
from dynamics_world.defaults import HORIZON_SLOT_ID
from dynamics_world.models import HorizonCandidate
from dynamics_world.runtime import DynamicsWorldRuntime


@pytest.mark.parametrize("method", ["poll", "fetch_content"])
@pytest.mark.parametrize("async_handler", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
def test_recheck_provider_after_queueing(method, async_handler, legacy, monkeypatch):
    hub = reset_hub()
    world = DynamicsWorldRuntime(db_path=":memory:")
    called = []

    def sync_call(*args):
        called.append(args)
        return {"items": [], "full_text": "obsolete"}

    async def async_call(*args):
        return sync_call(*args)

    provider = SimpleNamespace(**{method: async_call if async_handler else sync_call})
    slots = hub.slots
    pid = "extension:feed"
    slots.register(HORIZON_SLOT_ID, pid, "feed", provider)
    slots.set_active(HORIZON_SLOT_ID, [pid])
    source = world.horizons.add_source("p", provider_id=pid, name="feed", source_kind="test")
    item = world.store.upsert_candidate(HorizonCandidate(persona_id="p", source_id=source["source_id"],
                                                       provider_id=pid, title="title", external_id="item"))

    def replace():
        slots.remove_plugin("feed")
        # Re-register the very same Python object. Only registration identity is safe.
        slots.register(HORIZON_SLOT_ID, pid, "feed", provider)

    async def run():
        if legacy:
            monkeypatch.setitem(sys.modules, "chat_dynamics.sdk.callbacks", None)
        if async_handler:
            # Python 3.12+ wait_for can await inline. Simulate a scheduling
            # boundary after selection, immediately before entering the coroutine.
            original_wait = asyncio.wait_for

            async def schedule(coro, timeout):
                replace()
                return await original_wait(coro, timeout)

            monkeypatch.setattr(asyncio, "wait_for", schedule)
        elif legacy:
            original_thread = asyncio.to_thread

            async def thread(fn):
                replace()
                return await original_thread(fn)

            monkeypatch.setattr(asyncio, "to_thread", thread)
        else:
            original_run = callbacks._EXTENSIONS.run

            async def worker(fn, deadline):
                replace()
                return await original_run(fn, deadline)

            monkeypatch.setattr(callbacks._EXTENSIONS, "run", worker)
        if method == "poll":
            response = await world.horizons.poll_persona_sources("p", force=True)
            assert response["sources"][0]["status"] == "superseded"
            assert not world.store.get_horizon_source(source["source_id"]).last_polled_at
        else:
            result = await world.horizons.run_idle_reading_cycle("p", candidate_id=item.candidate_id, force=True)
            assert result == {"status": "skipped", "reason": "provider_changed"}
            assert world.store.get_candidate(item.candidate_id).status == "new"
            assert not world.store.list_notes("p")
        assert called == []

    try:
        asyncio.run(run())
    finally:
        world.dispose()
        reset_hub()
