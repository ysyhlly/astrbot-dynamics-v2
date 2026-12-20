"""No network, no real messages. Exercise the poller and daily dispatch callbacks."""
import asyncio
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

from steam_monitor.models import SessionEvent
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.notification_preferences import allowed

from chat_dynamics.sdk import SQLiteStore, reset_hub
from chat_dynamics.sdk.member_preferences import MemberControls


def test_steam_session_and_daily_rank(tmp_path):
    reset_hub()
    send = AsyncMock(return_value=True)
    rt = SteamMonitorRuntime(tmp_path, {"notify_send_image": False}, send_callback=send)
    rt.start(start_poller=False)
    store = SQLiteStore(":memory:")
    store.init()
    try:
        prefs = MemberControls(rt.handle, store)
        prefs.update("bot1:GroupMessage:77_42", "77", {"steam": False})
        assert allowed("bot2:GroupMessage:42", "77")
        assert allowed("bot1:GroupMessage:43", "77")
        assert allowed("bot1:FriendMessage:77", "77")
        now = datetime(2026, 12, 18, 10).astimezone()
        end = (now - timedelta(days=1)).timestamp()
        dest = "bot1:GroupMessage:42"
        for uid, name in [("77", "Hidden"), ("88", "Visible")]:
            sid = "765611980000000" + uid
            rt.store.upsert_binding(sid, qq_id=uid, nickname=name, group_id="bot1:42", notify_session=dest)
            rt.store.record_play_session(steam_id=sid, game_id="570", game_name="Dota", started_at=end-1800, ended_at=end)
        rt.store.upsert_group_settings("bot1:42", monitor_enabled=True, rank_push_enabled=True, notify_session=dest)
        rt.client.get_game_name = AsyncMock(return_value="Dota")
        rt.client.get_cover_url = AsyncMock(return_value="")
        rt.poller.set_send_callback(send)
        ev = SessionEvent("started", "76561198000000077", "570", "Dota", end)
        cfg = {"notify_send_image": False}
        asyncio.run(rt.poller._dispatch_session_notification(ev, cfg))
        asyncio.run(rt.poller._dispatch_game_switch_notification(ev, ev, cfg))
        asyncio.run(rt.poller._dispatch_achievement_notification(ev, [{"display_name": "win"}], cfg))
        send.assert_not_awaited()
        assert asyncio.run(rt.poller.maybe_push_daily_rank(now_dt=now)) == 1
        text = send.await_args.args[1]
        assert "1. Visible" in text and "Hidden" not in text
        prefs.update("bot1:GroupMessage:77_42", "77", {"steam": True, "proactive": False})
        asyncio.run(rt.poller._dispatch_session_notification(ev, cfg))
        assert send.await_count == 2 and send.await_args.args[0] == dest
    finally:
        rt.stop()
        store.close()
        reset_hub()


def test_missing_preferences_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "chat_dynamics.sdk.member_preferences", None)
    assert allowed("bot1:GroupMessage:42", "77")

