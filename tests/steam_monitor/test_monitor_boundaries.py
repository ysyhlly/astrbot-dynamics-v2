"""Public polling, context, reporting, and deferred achievement regressions."""

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from steam_monitor.models import ActiveSession
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.achievement_tracker import MAX_RECOVERY_TARGETS
from steam_monitor.services.poll_health import NETWORK_ERROR
from steam_monitor.store import SteamStore, achievement_tracking

from chat_dynamics.sdk import ReplyContext, reset_hub

SID = "76561198000000001"
GROUP = "bot:111"


@pytest.fixture
def rt(tmp_path):
    reset_hub()
    app = SteamMonitorRuntime(tmp_path, {"steam_api_key": "demo", "notify_send_image": False})
    app.start()
    app.store.upsert_binding(SID, qq_id="10", nickname="A", group_id=GROUP)
    app.client._get_json = AsyncMock(side_effect=AssertionError("No external calls"))
    app.client.get_game_name = AsyncMock(return_value="Demo")
    app.client.get_cover_url = AsyncMock(return_value="")
    app.poller.set_send_callback(AsyncMock(return_value=True))
    try:
        yield app
    finally:
        app.stop()
        reset_hub()


def summaries(app, **fields):
    app.client._get_json.side_effect = None
    app.client._get_json.return_value = (200, {"response": {"players": [{"steamid": SID, **fields}]}})


def test_manual_preview_does_not_consume_start_or_achievement_baseline(rt):
    summaries(rt, gameid="730")
    rt.config["enable_achievement_poll"] = True
    rt.client.get_player_achievements = AsyncMock(return_value=set())

    async def run():
        res = await rt.handle.panel.dispatch("POST", "/api/dynamics/steam/poll", body={"notify": False, "preview": True})
        assert res["preview"] and res["playing_count"] == res["online_count"] == 1
        assert rt.store.get_active_session(SID) is None
        assert rt.poller.last_poll_at == 0
        rt.client.get_player_achievements.assert_not_awaited()
        rt.poller._send_callback.assert_not_awaited()
        assert (await rt.poller.poll_once())["events"][0]["kind"] == "started"
        assert (await rt.poller.poll_once())["events"] == []
        rt.poller._send_callback.assert_awaited_once()
    asyncio.run(run())


def test_same_player_context_respects_each_groups_monitor(rt):
    rt.store.upsert_binding(SID, qq_id="10", nickname="A", group_id="bot:222")
    rt.store.upsert_group_settings(GROUP, monitor_enabled=False)
    summaries(rt, gameid="730")

    async def run():
        await rt.poller.poll_once(notify=False)
        for gid in ("111", "222"):
            umo = "bot:GroupMessage:" + gid
            decision = SimpleNamespace(umo=umo, group_id=gid, extra={}, context_blocks={})
            reply = ReplyContext(umo, gid, "p", "steam")
            await rt.before_decision_context(decision)
            await rt.before_reply_context(reply)
            assert bool(decision.context_blocks) == bool(reply.system_blocks) == (gid == "222")
    asyncio.run(run())


def test_missing_state_freezes_activity_and_debounce(rt):
    async def run():
        poll = rt.poller.poll_once
        summaries(rt, gameid="730")
        await poll(now=1000, notify=False)
        summaries(rt)
        for ts in (1060, 1120, 1180, 1240):
            result = await poll(now=ts)
            assert result["failed_count"] == 1 and not result["events"]
        assert rt.store.get_active_session(SID).state == "playing"
        summaries(rt, personastate=0)
        await poll(now=1300)
        summaries(rt, personastate="bad")
        await poll(now=1360)
        summaries(rt, personastate=0)
        assert not (await poll(now=1540))["events"]
        rt.poller._send_callback.assert_not_awaited()
        assert (await poll(now=1720))["events"][0]["kind"] == "closed"
        rt.poller._send_callback.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("daily", [False, True])
def test_rank_reads_one_snapshot_during_archive(rt, daily, monkeypatch):
    now = datetime.now().astimezone().replace(hour=12)
    end = (now - timedelta(days=1)).timestamp()
    rt.store.upsert_group_settings(GROUP, rank_push_enabled=True)
    rt.store.upsert_active_session(ActiveSession(SID, "730", "Demo", end - 540, last_seen_at=end))
    writer = SteamStore(rt.store.db_path)
    writer.init()
    original = rt.store.list_play_sessions_in_window

    def archive(*args, **kwargs):
        rows = original(*args, **kwargs)
        with writer.transaction():
            writer.record_play_session(steam_id=SID, game_id="730", game_name="Demo", started_at=end - 540, ended_at=end)
            writer.delete_active_session(SID)
        return rows

    monkeypatch.setattr(rt.store, "list_play_sessions_in_window", archive)
    try:
        if daily:
            assert asyncio.run(rt.poller.maybe_push_daily_rank(now_dt=now)) == 1
            text = rt.poller._send_callback.await_args.args[1]
        else:
            event = SimpleNamespace(unified_msg_origin="bot:GroupMessage:111", get_group_id=lambda: "111")
            text = asyncio.run(rt.commands.cmd_stats(event, "yesterday"))["text"]
        assert "9分钟" in text
    finally:
        writer.close()


def test_overview_exposes_only_active_backoff(rt):
    async def overview():
        return await rt.handle.panel.dispatch("GET", "/api/dynamics/steam/overview")

    health = rt.poller.health
    now = time.time()
    for stamp in (now - 300, now - 240):
        health.record(rt.store, rt.config, stamp, set(), {SID}, NETWORK_ERROR)
    assert asyncio.run(overview())["retry_at"] == 0
    health.record(rt.store, rt.config, now, set(), {SID}, NETWORK_ERROR)
    assert asyncio.run(overview())["retry_at"] > now
    rt.store.upsert_group_settings(GROUP, monitor_enabled=False)
    assert asyncio.run(overview())["retry_at"] == 0


def pending(rt, game, start):
    rt.store.execute(
        "INSERT INTO achievement_tracking(steam_id, game_id, started_at, game_name, player_name, baseline, checked_at, ended_at) "
        "VALUES (?, ?, ?, 'Demo', 'A', '[]', ?, ?)", (SID, game, start, start, start + 50),
    )


def test_recovery_groups_reads_and_backs_off_per_session(rt):
    for start in range(100, 600, 100):
        pending(rt, "730", start)
    fetch = rt.client.get_player_achievements = AsyncMock(return_value=None)
    rt.client.get_achievement_schema = AsyncMock(return_value={})
    recover = rt.poller._achievements.recover
    for stamp in (1000, 1180, 1360):
        assert asyncio.run(recover(stamp, rt.config, {SID}, set())) == 0
    assert fetch.await_count == 2
    assert len(achievement_tracking.pending(rt.store)) == 5
    fetch.return_value = {"first": 120, "last": 525, "gap": 380}
    assert asyncio.run(recover(1540, rt.config, {SID}, set())) == 2
    assert fetch.await_count == 3
    assert not achievement_tracking.pending(rt.store)
    assert {e.apiname for e in rt.store.list_achievement_events()} == {"first", "last"}
    rt.poller._send_callback.assert_not_awaited()


def test_recovery_limits_targets_and_lets_untried_games_progress(rt):
    for game in range(MAX_RECOVERY_TARGETS + 2):
        pending(rt, str(game + 1), game)
    fetch = rt.client.get_player_achievements = AsyncMock(return_value=None)
    recover = rt.poller._achievements.recover
    asyncio.run(recover(1000, rt.config, {SID}, set()))
    assert fetch.await_count == MAX_RECOVERY_TARGETS
    asyncio.run(recover(1010, rt.config, {SID}, set()))
    assert fetch.await_count == MAX_RECOVERY_TARGETS + 2


def test_upgrade_v2_keeps_pending_achievements_and_adds_retry_count(tmp_path):
    path = tmp_path / "steam_monitor.db"
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE _sdk_schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO _sdk_schema_meta VALUES('schema_version', '2');
            CREATE TABLE achievement_tracking(
                steam_id TEXT, game_id TEXT, started_at REAL, game_name TEXT, player_name TEXT,
                baseline TEXT, checked_at REAL, ended_at REAL, retry_at REAL,
                PRIMARY KEY(steam_id, game_id, started_at));
            INSERT INTO achievement_tracking VALUES('a', '730', 100, 'Game', 'Player', '[]', 125, 150, 170);
        """)
    finally:
        db.close()
    for _ in range(2):
        store = SteamStore(path)
        try:
            store.init()
            row, = achievement_tracking.pending(store)
            assert (row["retry_at"], row["retry_count"], row["baseline"]) == (170, 0, "[]")
        finally:
            store.close()
