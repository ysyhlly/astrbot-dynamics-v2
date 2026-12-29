"""T09/T10. Actual client parsing, durable close diffs, time attribution and replay."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.store import SteamStore

from chat_dynamics.sdk import reset_hub

SID = "76561198030000001"
GROUP = "bot1:42"


@pytest.fixture
def rt(tmp_path):
    reset_hub()
    runtime = SteamMonitorRuntime(tmp_path, {
        "steam_api_key": "fixture", "enable_achievement_poll": True, "achievement_poll_interval_seconds": 180,
        "exit_debounce_seconds": 180, "notify_send_image": False, "enable_game_start_notify": False,
        "enable_game_end_notify": False,
    })
    runtime.start()
    runtime.poller.set_send_callback(AsyncMock(return_value=True))
    runtime.store.upsert_binding(SID, qq_id="77", nickname="Joe", group_id=GROUP)
    try:
        yield runtime
    finally:
        runtime.stop()
        reset_hub()


class Responses:
    def __init__(self, rt):
        self.gid = "730"
        self.achievements = {"730": {"initial": 900}, "570": {"Dota": 950}}
        self.failed = False
        self.calls = []
        self.install(rt)

    def install(self, rt):
        rt.client._get_json = self.get
        rt.client.get_game_name = AsyncMock(return_value="Game")
        rt.client.get_achievement_schema = AsyncMock(return_value={})

    async def get(self, url, *, params, **kwargs):
        if "GetPlayerSummaries" in url:
            return 200, {"response": {"players": [{"steamid": SID, "personaname": "Joe", "personastate": 1, "gameid": self.gid}]}}
        assert "GetPlayerAchievements" in url
        gid = params["appid"]
        self.calls.append(gid)
        if self.failed and gid == "730":
            return 503, None
        return 200, {"playerstats": {"success": True, "achievements": [
            {"apiname": name, "achieved": 1, "unlocktime": stamp} for name, stamp in self.achievements[gid].items()
        ] + [{"apiname": "locked", "achieved": 0}]}}


@pytest.mark.parametrize("mode", ["exit", "switch", "immediate", "same_after_deadline"])
@pytest.mark.parametrize("fail_final", [True, False])
def test_force_last_diff_before_switch_or_close_and_recover_after_restart(rt, mode, fail_final):
    server = Responses(rt)

    async def run():
        poll = rt.poller.poll_once
        await poll(now=1000)
        await poll(now=1180)
        assert server.calls == ["730", "730"]
        server.achievements["730"].update(C=1220)
        server.failed = fail_final
        server.gid = "570" if mode == "switch" else None
        if mode == "immediate":
            rt.config["exit_debounce_seconds"] = 0
        result = await poll(now=1240)
        # This unlock is only visible on reads after the exit observation.
        server.achievements["730"]["after_exit"] = 1241
        if mode in {"exit", "same_after_deadline"}:
            assert result["achievements_unlocked"] == 0
            assert server.calls == ["730", "730"]
            if mode == "same_after_deadline":
                server.gid = "730"
            result = await poll(now=1421)
        assert server.calls[2] == "730"
        if mode == "switch":
            assert server.calls[3] == "570"
        assert rt.store.list_play_sessions()[0][0].ended_at == 1240
        assert result["achievements_unlocked"] == int(not fail_final)
        assert rt.poller._send_callback.await_count == int(not fail_final)
        pending = rt.store.fetchall("SELECT * FROM achievement_tracking WHERE ended_at IS NOT NULL")
        assert len(pending) == int(fail_final)
        server.failed = False
        server.gid = "730"
        rt.stop()
        reopened = SteamMonitorRuntime(rt.data_dir, rt.config)
        reopened.start()
        sender = AsyncMock(return_value=True)
        reopened.poller.set_send_callback(sender)
        server.install(reopened)
        try:
            after = await reopened.poller.poll_once(now=1660)
            assert after["achievements_unlocked"] == int(fail_final)
            assert not reopened.store.fetchall("SELECT * FROM achievement_tracking WHERE ended_at IS NOT NULL")
            assert (await reopened.poller.poll_once(now=1900))["achievements_unlocked"] == 0
            events = reopened.store.list_achievement_events(steam_id=SID)
            assert [(e.apiname, e.unlocked_at, e.time_source) for e in events] == [("C", 1220, "steam")]
            sender.assert_not_awaited()
        finally:
            reopened.stop()

    asyncio.run(run())


def test_cross_midnight_client_per_item_order_and_observed_fallback(rt):
    tz = timezone(timedelta(hours=8))
    midnight = datetime(2026, 12, 19, tzinfo=tz).timestamp()
    server = Responses(rt)

    async def run():
        poll = rt.poller.poll_once
        assert (await poll(now=midnight-120))["achievements_unlocked"] == 0
        server.achievements["730"].update(A=midnight+55, B=midnight-110)
        result = await poll(now=midnight+60)
        assert result["achievements_unlocked"] == 2
        events = (await rt.handle.panel.dispatch("GET", "/api/dynamics/steam/achievements"))["items"]
        assert [(e["apiname"], e["unlocked_at"]) for e in events] == [("A", midnight+55), ("B", midnight-110)]
        assert [datetime.fromtimestamp(e["unlocked_at"], tz).day for e in events] == [19, 18]
        assert {e["time_source"] for e in events} == {"steam"}
        for i, invalid in enumerate([0, None, "?", True, -1, "nan", "inf", 1e30]):
            server.achievements["730"][f"fallback{i}"] = invalid
        assert (await poll(now=midnight+240))["achievements_unlocked"] == 8
        fallback = rt.store.list_achievement_events(limit=8)
        assert all(e.unlocked_at == midnight + 240 and e.time_source == "observed" for e in fallback)
        assert (await poll(now=midnight+420))["achievements_unlocked"] == 0

    asyncio.run(run())


def test_no_successful_baseline_no_historical_unlocks(rt):
    server = Responses(rt)
    server.failed = True

    async def run():
        await rt.poller.poll_once(now=1000)
        server.failed = False
        server.gid = "570"
        await rt.poller.poll_once(now=1060)
        assert server.calls == ["730", "570"]
        assert not rt.store.list_achievement_events()
        assert not rt.store.fetchall("SELECT * FROM achievement_tracking WHERE ended_at IS NOT NULL")

    asyncio.run(run())


def test_reenter_before_retry_deadline_completes_old_session_first(rt):
    server = Responses(rt)
    rt.config["exit_debounce_seconds"] = 0

    async def run():
        poll = rt.poller.poll_once
        await poll(now=1000)
        server.achievements["730"]["late"] = 1020
        server.failed = True
        server.gid = None
        assert (await poll(now=1050))["achievements_unlocked"] == 0
        await poll(now=1060)
        assert server.calls == ["730", "730"]
        server.failed = False
        server.gid = "730"
        assert (await poll(now=1080))["achievements_unlocked"] == 1
        assert server.calls == ["730", "730", "730"]  # Re-entry baseline shares the recovered snapshot.
        assert (await poll(now=1290))["achievements_unlocked"] == 0
        assert [e.apiname for e in rt.store.list_achievement_events()] == ["late"]
        rt.poller._send_callback.assert_not_awaited()

    asyncio.run(run())


def test_blank_final_response_does_not_erase_nonempty_baseline(rt):
    server = Responses(rt)
    rt.config["exit_debounce_seconds"] = 0

    async def run():
        poll = rt.poller.poll_once
        await poll(now=1000)
        server.achievements["730"] = {}
        server.gid = None
        await poll(now=1060)
        assert rt.store.fetchone("SELECT ended_at FROM achievement_tracking")["ended_at"] == 1060
        server.achievements["730"] = {"initial": 900, "late": 1020}
        assert (await poll(now=1260))["achievements_unlocked"] == 1
        assert not rt.store.fetchall("SELECT * FROM achievement_tracking")

    asyncio.run(run())


def test_failed_insert_keeps_final_checkpoint_but_does_not_duplicate_playtime(rt):
    server = Responses(rt)

    async def run():
        await rt.poller.poll_once(now=1000)
        server.achievements["730"]["C"] = 1020
        server.gid = "570"
        rt.store.execute(
            "CREATE TRIGGER fail_achievement BEFORE INSERT ON achievement_events BEGIN SELECT RAISE(ABORT, 'fixture'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="fixture"):
            await rt.poller.poll_once(now=1100)
        assert not rt.store.list_achievement_events()
        assert rt.store.fetchone("SELECT ended_at FROM achievement_tracking WHERE game_id = '730'")["ended_at"] == 1100
        rt.store.execute("DROP TRIGGER fail_achievement")
        assert (await rt.poller.poll_once(now=1160))["achievements_unlocked"] == 1
        assert (await rt.poller.poll_once(now=1420))["achievements_unlocked"] == 0
        assert rt.store.list_play_sessions()[1] == 1
        assert len(rt.store.list_achievement_events()) == 1
        rt.poller._send_callback.assert_not_awaited()

    asyncio.run(run())


def test_achievement_request_after_unbind_cannot_save_or_deliver(rt):
    server = Responses(rt)

    async def run():
        await rt.poller.poll_once(now=1000)
        server.achievements["730"]["C"] = 1150

        async def remove(*args, **kwargs):
            rt.store.delete_binding(SID, group_id=GROUP)
            return {}

        rt.client.get_achievement_schema = remove
        assert (await rt.poller.poll_once(now=1180))["achievements_unlocked"] == 0
        assert not rt.store.get_binding(SID)
        assert SID not in rt.poller.last_statuses and SID not in rt.poller.health.confirmed
        assert not rt.store.list_achievement_events()
        assert not rt.store.fetchall("SELECT * FROM achievement_tracking")
        rt.poller._send_callback.assert_not_awaited()

    asyncio.run(run())


def test_upgrades_previous_sdk_schema_without_relabelling_old_timestamps(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE _sdk_schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO _sdk_schema_meta VALUES ('schema_version', '1');
            CREATE TABLE player_bindings(steam_id TEXT PRIMARY KEY, qq_id TEXT, nickname TEXT,
                last_persona_name TEXT, last_avatar_url TEXT, updated_at REAL);
            INSERT INTO player_bindings VALUES ('player','77','Alpha','P','',500);
            CREATE TABLE achievement_events(id INTEGER PRIMARY KEY AUTOINCREMENT, steam_id TEXT, player_name TEXT,
                game_id TEXT, game_name TEXT, apiname TEXT, display_name TEXT, description TEXT,
                icon_url TEXT, global_percent REAL, unlocked_at REAL, UNIQUE(steam_id, game_id, apiname));
            INSERT INTO achievement_events VALUES (1,'player','Alpha','730','Game','old','Legacy','','',NULL,100);
        """)
    finally:
        conn.close()
    for _ in range(2):
        store = SteamStore(path)
        try:
            assert store.get_binding("player").updated_at == 500
            assert store.get_binding("player").profile_synced_at == 0
            store.record_achievement_events(
                steam_id="player", player_name="Alpha", game_id="730", game_name="Game", unlocked_at=1180,
                achievements=[{"apiname": "A", "unlocktime": 1175}, {"apiname": "B", "unlocktime": 1010}],
            )
            assert [(e.apiname, e.unlocked_at, e.time_source) for e in store.list_achievement_events()] == [
                ("A", 1175, "steam"), ("B", 1010, "steam"), ("old", 100, "legacy"),
            ]
        finally:
            store.close()
