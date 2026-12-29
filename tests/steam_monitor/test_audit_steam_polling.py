"""T02/T07/T08. Controlled await points and real transactions on disposable SQLite."""

import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import steam_monitor.main as steam_main
from steam_monitor.main import SteamMonitorPlugin
from steam_monitor.models import ActiveSession, PlayerStatus, SessionEvent
from steam_monitor.runtime import CORE_OUTREACH_DISPATCH_PATH, SteamMonitorRuntime
from steam_monitor.services.poll_health import PollHealth

from chat_dynamics.sdk import register_extension, reset_hub

A, B = "76561198020000001", "76561198020000002"
G = "bot1:42"
UMO = "bot1:GroupMessage:77_42"


@pytest.fixture
def rt(tmp_path):
    reset_hub()
    runtime = SteamMonitorRuntime(tmp_path, {"steam_api_key": "fixture", "notify_send_image": False})
    runtime.start()
    runtime.poller.set_send_callback(AsyncMock(return_value=True))
    runtime.client._get_json = AsyncMock(side_effect=AssertionError("unexpected network operation"))
    runtime.client.get_game_name = AsyncMock(return_value="CS2")
    runtime.client.get_cover_url = AsyncMock(return_value="")
    runtime.store.upsert_binding(A, qq_id="77", group_id=G, notify_session=UMO)
    try:
        yield runtime
    finally:
        runtime.stop()
        reset_hub()


def test_network_outage_backs_off_across_reload_and_resumes_without_exit(rt, caplog):
    rt.config.update(retry_times=1, enable_achievement_poll=False, exit_debounce_seconds=0)
    playing = 200, {"response": {"players": [{"steamid": A, "gameid": "730"}]}}
    rt.client._get_json.side_effect = [playing, ConnectionResetError("private-url"), asyncio.TimeoutError(),
                                       (504, None), playing, asyncio.TimeoutError()]

    async def run():
        poll = rt.poller.poll_once
        await poll(now=1000, notify=False)
        first = await poll(now=1060)
        assert first["retry_at"] == 0 and first["failed_count"] == 1 and not first["events"]
        second = await poll(now=1120)
        assert second["retry_at"] == 1240 and second["last_success_at"] == 1000
        assert "超时" in second["error"] and not second["events"]
        assert "private-url" not in str(first) + caplog.text + rt.store.get_kv("summaries_health_v1")
        rt.poller.health = PollHealth()
        rt.poller.health.restore(rt.store, rt.config)
        assert rt.poller.health.error == second["error"]
        assert (await poll(now=1239))["backoff"] and rt.client._get_json.await_count == 3
        assert not rt.poller.get_active_players_view(now=1239)
        assert rt.store.get_active_session(A).consecutive_failures == 2
        assert (await poll(now=1240))["retry_at"] == 1480
        recovered = await poll(now=1250, manual=True)
        assert recovered["retry_at"] == 0 and not recovered["error"] and not recovered["events"]
        assert rt.store.get_active_session(A).started_at == 1000
        assert rt.store.get_active_session(A).consecutive_failures == 0
        assert (await poll(now=1310))["retry_at"] == 0
        rt.poller._send_callback.assert_not_awaited()

    asyncio.run(run())


def test_retried_success_and_missing_players_do_not_count_as_network_outages(rt, monkeypatch):
    rt.config.update(retry_times=2, enable_achievement_poll=False)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    missing = 200, {"response": {"players": []}}
    rt.client._get_json.side_effect = [TimeoutError(), TimeoutError(), TimeoutError(), missing,
                                       TimeoutError(), TimeoutError(), missing]

    async def run():
        for now in (1000, 1060, 1120, 1180):
            result = await rt.poller.poll_once(now=now)
            assert result["failed_count"] == 1 and result["retry_at"] == 0
            assert rt.poller.health.network_failures == int(now in (1000, 1120))
        assert rt.client._get_json.await_count == 7

    asyncio.run(run())


@pytest.mark.parametrize("failure", [ConnectionResetError(), (403, None)])
def test_partial_batch_keeps_normal_polling(rt, failure):
    rt.config["retry_times"] = 1
    ids = [A, *[str(int(A) + i) for i in range(1, 101)]]
    first = 200, {"response": {"players": [{"steamid": A, "gameid": "730"}]}}
    rt.client._get_json.side_effect = [first, failure, first, failure]

    async def run():
        for now in (1000, 1060):
            statuses, failed = await rt.client.get_player_summaries(ids)
            assert set(statuses) == {A} and failed == set(ids[1:])
            rt.poller.health.record(rt.store, rt.config, now, set(statuses), failed, rt.client.last_api_error)
            assert rt.poller.health.retry_at == 0 and rt.poller.health.current(A, rt.config, now)
            assert not rt.poller.health.current(B, rt.config, now)

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["group_unbind", "global_delete", "pause", "resume", "rebind", "lookup", "failed"])
def test_paused_summary_cannot_recreate_profile_or_active_session(rt, stop):
    rt.store.upsert_binding(B, qq_id="88", group_id=G if stop == "rebind" else "bot1:99")
    if stop == "failed":
        rt.store.upsert_active_session(ActiveSession(A, "730", "CS2", 500, last_seen_at=900))

    async def run():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def pause():
            waiting.set()
            await release.wait()

        async def summaries(sids):
            if stop != "lookup":
                await pause()
            failed = {A} if stop == "failed" else set()
            return {sid: PlayerStatus(sid, "fresh", game_id="730") for sid in sids if sid not in failed}, failed

        async def game_name(*args, **kwargs):
            if stop == "lookup":
                await pause()
            return "CS2"

        rt.client.get_player_summaries = summaries
        rt.client.get_game_name = game_name
        task = asyncio.create_task(rt.poller.poll_once(now=1000))
        await asyncio.wait_for(waiting.wait(), 3)
        try:
            if stop in {"pause", "resume"}:
                rt.store.upsert_group_settings(G, monitor_enabled=False)
                if stop == "resume":
                    rt.store.upsert_group_settings(G, monitor_enabled=True)
            else:
                deleted = await rt.handle.panel.dispatch(
                    "POST", "/api/dynamics/steam/bindings",
                    body={"action": "delete", "steam_id": A, "group_id": "" if stop == "global_delete" else G},
                )
                assert deleted["deleted"] and rt.store.get_binding(A) is None
                if stop == "rebind":
                    rt.store.upsert_binding(A, group_id=G, qq_id="999", last_persona_name="new", notify_session=UMO)
        finally:
            release.set()
        result = await task
        assert result["playing_count"] == 1 and [e["steam_id"] for e in result["events"]] == [B]
        assert rt.store.get_active_session(A) is None and A not in rt.poller.last_statuses
        assert A not in rt.poller.health.confirmed
        if stop == "rebind":
            assert rt.store.get_binding(A).last_persona_name == "new"
        elif stop in {"pause", "resume"}:
            assert rt.store.get_binding(A).profile_synced_at == 0
        else:
            assert rt.store.get_binding(A) is None and A not in rt.store.list_monitored_steam_ids()
        assert rt.store.get_binding(B).last_persona_name == "fresh"
        assert rt.store.get_active_session(B).game_id == "730"
        rt.poller._send_callback.assert_awaited_once()
        assert rt.poller._send_callback.await_args.args[0] == (UMO if stop == "rebind" else "bot1:GroupMessage:99")

    asyncio.run(run())


def test_legacy_routes_and_intentional_global_still_poll_without_inserting_profiles(rt):
    rt.store.execute("INSERT INTO push_routes VALUES ('route_only', ?, 0)", (G,))
    rt.store.upsert_binding(B, nickname="global")

    async def summaries(sids):
        return {sid: PlayerStatus(sid, "live", game_id="730") for sid in sids}, set()

    rt.client.get_player_summaries = summaries
    result = asyncio.run(rt.poller.poll_once(now=1000, notify=False))
    assert result["playing_count"] == 3
    assert not rt.store.get_binding("route_only")
    assert rt.store.get_binding(B).nickname == "global"
    rt.store.upsert_group_settings(G, monitor_enabled=False)
    assert rt.store.list_monitored_steam_ids() == [B]
    assert [s.steam_id for s in rt.store.list_active_sessions()] == [B]


@pytest.mark.parametrize("transport", ["direct", "core"])
def test_group_pause_during_attachment_resolution_prevents_actual_handoff(rt, tmp_path, monkeypatch, transport):
    rt.config["notify_send_image"] = True
    path = tmp_path / "card.png"
    path.write_bytes(b"fixture")
    monkeypatch.setattr("steam_monitor.services.poller.render_session_card", AsyncMock(return_value=path))
    core = register_extension("chat_dynamics", "2.0.0", official=True, api_prefix="/api/dynamics/core")
    host = AsyncMock(return_value=True)
    route = AsyncMock(return_value={"sent": True})
    plugin = SteamMonitorPlugin.__new__(SteamMonitorPlugin)
    plugin.context = SimpleNamespace(send_message=host)
    rt._fallback_send_callback = plugin._send_direct_notification
    rt.poller.set_send_callback(rt._dispatch_notification)
    calls = []

    def interrupt(ref):
        calls.append(ref)
        rt.store.upsert_group_settings(G, monitor_enabled=False)
        return str(ref)

    if transport == "core":
        core.register_api("POST", CORE_OUTREACH_DISPATCH_PATH, route)
        monkeypatch.setattr("steam_monitor.runtime._resolve_local_image_path", interrupt)
    else:
        monkeypatch.setattr(steam_main, "MessageChain", list)
        monkeypatch.setattr(steam_main, "Plain", str)
        monkeypatch.setattr(steam_main, "_build_image_component", AsyncMock(side_effect=interrupt))
    try:
        ev = SessionEvent("started", A, "730", "CS2", 1000)
        asyncio.run(rt.poller._dispatch_session_notification(ev, rt.config))
        assert len(calls) == 1
        route.assert_not_awaited()
        host.assert_not_awaited()
    finally:
        core.dispose()


@pytest.mark.parametrize("dest", ["bot1:FriendMessage:77", "bot2:GroupMessage:42", "bot1:GroupMessage:77_99"])
def test_mismatched_group_destination_is_not_a_valid_subscription(rt, dest):
    rt.store.upsert_group_settings(G, notify_session=dest)
    ev = SessionEvent("started", A, "730", "CS2", 1000)
    asyncio.run(rt.poller._dispatch_session_notification(ev, rt.config))
    rt.poller._send_callback.assert_not_awaited()


@pytest.mark.parametrize("change", ["monitor", "route", "unbind", "rebind", "global", "type", "both_off", "unchanged"])
@pytest.mark.parametrize("kind", ["started", "closed", "switch", "fluctuation", "achievement"])
def test_event_rechecks_target_and_flags_after_render(rt, monkeypatch, change, kind):
    rt.config.update(notify_send_image=True, enable_network_fluctuation_notify=True, enable_achievement_poll=True)
    sender = rt.poller._send_callback
    initial = dict(rt.config)

    async def render(*args, **kwargs):
        if change == "monitor":
            rt.store.upsert_group_settings(G, monitor_enabled=False)
        elif change == "route":
            rt.store.upsert_group_settings(G, notify_session="bot1:GroupMessage:88_42")
        elif change in {"unbind", "rebind"}:
            rt.store.delete_binding(A, group_id=G)
            if change == "rebind":
                rt.store.upsert_binding(A, group_id=G, qq_id="77", notify_session=UMO)
        elif change == "global":
            rt.config = {**rt.config, "enabled": False}
        elif change == "both_off":
            rt.config.update(notify_send_text=False, notify_send_image=False)
        elif change == "type":
            if kind == "achievement":
                rt.store.upsert_group_settings(G, achievement_enabled=False)
            else:
                flag = {"started": "enable_game_start_notify", "closed": "enable_game_end_notify",
                        "switch": "enable_game_end_notify", "fluctuation": "enable_network_fluctuation_notify"}[kind]
                rt.config[flag] = False
        return "fixture-card"

    render_mock = AsyncMock(side_effect=render)
    renderer = kind if kind in ("switch", "achievement") else "session"
    monkeypatch.setattr(f"steam_monitor.services.poller.render_{renderer}_card", render_mock)

    async def run():
        if kind == "achievement":
            await rt.poller._dispatch_achievement_notification(
                ActiveSession(A, "730", "Game", 100), [{"display_name": "win"}], initial,
            )
        elif kind == "switch":
            await rt.poller._dispatch_game_switch_notification(
                SessionEvent("closed", A, "570", "Earlier", 100, 200, 100),
                SessionEvent("started", A, "730", "Game", 200), initial,
            )
        else:
            await rt.poller._dispatch_session_notification(SessionEvent(kind, A, "730", "Game", 100), initial)

    asyncio.run(run())
    render_mock.assert_awaited_once()
    if change == "unchanged":
        sender.assert_awaited_once()
        assert sender.await_args.args[0] == UMO
    else:
        sender.assert_not_awaited()


@pytest.mark.parametrize("change", ["rank", "monitor", "unbind", "rebind", "destination", "global", "scope", "unchanged"])
def test_rank_rechecks_after_cover_before_claim(rt, change):
    now = datetime(2026, 12, 18, 10).astimezone()
    end = (now - timedelta(days=1)).timestamp()
    rt.store.upsert_group_settings(G, rank_push_enabled=True)
    rt.store.record_play_session(steam_id=A, game_id="730", game_name="CS2", started_at=end-600, ended_at=end)

    async def cover(*args, **kwargs):
        if change == "rank":
            rt.store.upsert_group_settings(G, rank_push_enabled=False)
        elif change == "monitor":
            rt.store.upsert_group_settings(G, monitor_enabled=False)
        elif change == "destination":
            rt.store.upsert_group_settings(G, notify_session="bot1:GroupMessage:42")
        elif change == "scope":
            rt.store.upsert_group_settings(G, rank_push_global=True)
        elif change == "global":
            rt.config = {**rt.config, "enabled": False}
        elif change in {"unbind", "rebind"}:
            rt.store.delete_binding(A, group_id=G)
            if change == "rebind":
                rt.store.upsert_binding(A, group_id=G, qq_id="77", notify_session=UMO)
        return ""

    rt.client.get_cover_url = AsyncMock(side_effect=cover)
    assert asyncio.run(rt.poller.maybe_push_daily_rank(now_dt=now)) == int(change == "unchanged")
    rt.client.get_cover_url.assert_awaited_once()
    assert rt.poller._send_callback.await_count == int(change == "unchanged")
    if change != "unchanged":
        assert not rt.store.get_kv(f"rank_push_last_day:{G}")
        assert not rt.store.get_kv(f"rank_push_attempt:{G}")


@pytest.mark.parametrize("confirming", [True, False])
def test_last_subscription_pause_archives_only_confirmed_time_and_resumes_fresh(rt, confirming):
    rt.store.upsert_binding(A, group_id="bot1:99")

    async def poll():
        rt.client.get_player_summaries = AsyncMock(return_value=({A: PlayerStatus(A, "P", game_id="730")}, set()))
        for ts in (1000, 1300, 1600):
            await rt.poller.poll_once(now=ts, notify=False)
        rt.store.upsert_group_settings(G, monitor_enabled=False)
        assert rt.store.get_active_session(A)
        assert not rt.store.list_play_sessions()[0]
        if confirming:
            rt.client.get_player_summaries.return_value = ({A: PlayerStatus(A, "P")}, set())
            await rt.poller.poll_once(now=1630, notify=False)
            await rt.poller.poll_once(now=1690, notify=False)
        rt.store.upsert_group_settings("bot1:99", monitor_enabled=False)
        assert not rt.store.get_active_session(A)
        rt.store.upsert_group_settings(G, monitor_enabled=True)
        sessions, count = rt.store.list_play_sessions(group_id=G)
        assert count == 1 and sessions[0].duration_sec == (630 if confirming else 600)
        rt.client.get_player_summaries.return_value = ({A: PlayerStatus(A, "P", game_id="730")}, set())
        await rt.poller.poll_once(now=3000, notify=False)
        assert rt.store.get_active_session(A).started_at == 3000
        report = await rt.handle.panel.dispatch("GET", "/api/dynamics/steam/sessions", query={"period": "all", "group_id": G})
        assert report["leaderboard"][0]["total_seconds"] == (630 if confirming else 600)
        rt.poller._send_callback.assert_not_awaited()

    asyncio.run(poll())


@pytest.mark.parametrize("action", ["pause", "close", "switch", "unbind", "delete"])
@pytest.mark.parametrize("failure", ["ABORT, 'fixture'", "IGNORE"])
def test_archival_failure_rolls_back_session_and_binding_changes(rt, action, failure):
    original = ActiveSession(A, "730", "CS2", 1000, last_seen_at=1600)
    rt.store.upsert_active_session(original)
    rt.store.execute(
        f"CREATE TRIGGER reject_history BEFORE INSERT ON play_sessions BEGIN SELECT RAISE({failure}); END"
    )
    rt.config["exit_debounce_seconds"] = 0
    profile = PlayerStatus(A, "synced", game_id="570" if action == "switch" else None)
    rt.client.get_player_summaries = AsyncMock(return_value=({A: profile}, set()))
    with pytest.raises(sqlite3.IntegrityError, match="fixture|not persisted"):
        if action == "pause":
            rt.store.upsert_group_settings(G, monitor_enabled=False)
        elif action in {"unbind", "delete"}:
            rt.store.delete_binding(A, group_id=G if action == "unbind" else "")
        else:
            asyncio.run(rt.poller.poll_once(now=1660))
    assert rt.store.get_group_settings(G).monitor_enabled and rt.store.list_group_players(G) == [A]
    assert rt.store.get_active_session(A) == original
    assert rt.store.get_binding(A).profile_synced_at == 0
    assert not rt.store.list_play_sessions()[0]
    rt.poller._send_callback.assert_not_awaited()
