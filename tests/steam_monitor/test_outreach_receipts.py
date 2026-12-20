"""Daily Steam ranks require a receipt, even when outreach handled the request."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from steam_monitor.main import SteamMonitorPlugin
from steam_monitor.runtime import CORE_OUTREACH_DISPATCH_PATH, SteamMonitorRuntime

from chat_dynamics.sdk import register_extension, reset_hub

NOW = datetime(2026, 12, 18, 10).astimezone()
KEY = "rank_push_last_day:qq:600"


@pytest.fixture
def steam(tmp_path: Path):
    reset_hub()
    core = register_extension("chat_dynamics", "2.0.0", official=True, api_prefix="/api/dynamics/core")
    route = AsyncMock()
    core.register_api("POST", CORE_OUTREACH_DISPATCH_PATH, route)
    direct = AsyncMock(return_value=None)
    rt = SteamMonitorRuntime(tmp_path, {"notify_send_image": False}, send_callback=direct)
    rt.start(start_poller=False)
    try:
        sid = "76561198000000555"
        rt.store.upsert_binding(sid, nickname="Gamer", group_id="qq:600", notify_session="qq:GroupMessage:600")
        rt.store.upsert_group_settings("qq:600", monitor_enabled=True, rank_push_enabled=True, notify_session="qq:GroupMessage:600")
        end = (NOW - timedelta(days=1)).timestamp()
        rt.store.record_play_session(steam_id=sid, game_id="570", game_name="Dota 2", started_at=end - 1800, ended_at=end)
        rt.client.get_game_name = AsyncMock(return_value="Dota 2")
        yield rt, route, direct, core
    finally:
        rt.stop()
        core.dispose()
        reset_hub()


def test_rank_cooldown_then_confirm_once(steam):
    rt, route, direct, _ = steam
    route.side_effect = [{"sent": False, "reason": "cooldown_active"}, {"sent": True}]

    async def run():
        push = rt.poller.maybe_push_daily_rank
        assert await push(now_dt=NOW) == 0
        assert rt.store.get_kv(KEY) is None
        assert sum(await asyncio.gather(*(push(now_dt=NOW) for _ in range(6)))) == 1
        assert rt.store.get_kv(KEY) == NOW.date().isoformat()
        assert await push(now_dt=NOW) == 0

    asyncio.run(run())
    assert route.await_count == 2
    direct.assert_not_awaited()


@pytest.mark.parametrize(("response", "attempts"), [
    ({"sent": False, "reason": "shadow_mode"}, 1),
    ({"sent": False, "reason": "scope_disabled"}, 1),
    ({"sent": False, "reason": "delivery_uncertain"}, 1),
    ({"sent": False, "reason": "no_delivery"}, 1),
    ({"sent": False, "reason": "cooldown_active"}, 3),
    ({"sent": False, "reason": "hourly_quota_exceeded"}, 3),
    ({"sent": "false"}, 1),
    (None, 1),
    (RuntimeError("receipt lost"), 1),
])
def test_rank_retry_policy_survives_reopen(steam, response, attempts):
    rt, route, direct, _ = steam
    if isinstance(response, Exception):
        route.side_effect = response
    else:
        route.return_value = response

    async def run():
        for _ in range(6):
            assert await rt.poller.maybe_push_daily_rank(now_dt=NOW) == 0
            assert rt.store.get_kv(KEY) is None
            rt.store.close()
            rt.store.init()

    asyncio.run(run())
    assert route.await_count == attempts
    direct.assert_not_awaited()


def test_registered_exception_never_direct_and_missing_route_fallback(steam):
    rt, route, direct, core = steam
    route.side_effect = RuntimeError("lost receipt")
    plugin = SteamMonitorPlugin.__new__(SteamMonitorPlugin)
    plugin.runtime = rt
    plugin._send_direct_notification = direct

    async def run():
        await rt._dispatch_notification("qq:GroupMessage:600", "测试", None)
        await plugin._send_notification("qq:GroupMessage:600", "测试", None)
        direct.assert_not_awaited()
        assert route.await_count == 2
        core.dispose()
        direct.return_value = False
        assert await rt.poller.maybe_push_daily_rank(now_dt=NOW) == 0
        assert rt.store.get_kv(KEY) is None
        direct.assert_awaited_once()

    asyncio.run(run())


def test_cancel_during_dispatch_does_not_replay(steam):
    rt, route, direct, _ = steam

    async def run():
        entered = asyncio.Event()

        async def lost(**kwargs):
            entered.set()
            await asyncio.Event().wait()

        route.side_effect = lost
        task = asyncio.create_task(rt.poller.maybe_push_daily_rank(now_dt=NOW))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        route.side_effect = None
        route.return_value = {"sent": True}
        assert await rt.poller.maybe_push_daily_rank(now_dt=NOW) == 0
        assert rt.store.get_kv(KEY) is None
        route.assert_awaited_once()
        direct.assert_not_awaited()

    asyncio.run(run())
