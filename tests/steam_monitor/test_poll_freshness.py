"""Every public view must share the same fail-closed observation boundary."""

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from steam_monitor.models import PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.state_machine import aggregate_playtime_window

from chat_dynamics.sdk import ReplyContext, reset_hub


def test_partial_and_denied_polls_freeze_not_exit_or_report_offline(tmp_path):
    reset_hub()
    cfg = {"steam_api_key": "fake-never-log", "enable_achievement_poll": False}
    rt = SteamMonitorRuntime(tmp_path, cfg)
    rt.start()
    ids = ["76561198000000001", "76561198000000002"]
    for i, sid in enumerate(ids):
        rt.store.upsert_binding(sid, qq_id=str(10 + i), nickname=f"P{i}", group_id="demo:101")
    calls = []
    mode = ["ok"]

    async def summaries(sids):
        calls.append(mode[0])
        rt.client.last_api_error = ""
        if mode[0] == "denied":
            rt.client.last_api_error = "HTTP 403 fake-never-log"
            return {}, set(sids)
        good = sids[:1] if mode[0] == "partial" else sids
        return {s: PlayerStatus(steam_id=s, persona_name="Player", personastate=1,
                                game_id="1", game_name="游戏") for s in good}, set()

    async def name(*a, **kw):
        return "游戏"

    rt.client.get_player_summaries = summaries
    rt.client.get_game_name = name

    async def run():
        ts = time.time() - 2
        poll = rt.poller.poll_once
        await poll(notify=False, now=ts - 360)
        await poll(notify=False, now=ts - 60)
        assert len(rt.poller.get_active_players_view()) == 2
        assert not rt.poller.get_active_players_view(now=ts + 1200)
        mode[0] = "partial"
        r = await poll(now=ts - 1)
        assert (r["online_count"], r["playing_count"], r["failed_count"]) == (1, 1, 1)
        assert rt.poller.status_for(ids[1]) is None
        mode[0] = "denied"
        bad = await poll(now=ts)
        assert bad["failed_count"] == 2 and bad["events"] == [] and bad["playing_count"] == 0
        assert bad["last_success_at"] == ts - 1 and bad["last_poll_at"] == ts
        assert bad["retry_at"] == ts + 300 and "fake-never-log" not in str(bad)
        assert "fake-never-log" not in rt.store.get_kv("summaries_health_v1")
        assert (await poll(now=ts + 120))["backoff"] and len(calls) == 4
        assert rt.poller.last_poll_at == ts
        assert not rt.poller.get_active_players_view()
        overview = await rt.handle.panel.dispatch("GET", "/api/dynamics/steam/overview")
        assert overview["unknown_count"] == 2 and overview["groups"][0]["playing_count"] == 0
        bindings = await rt.handle.panel.dispatch("GET", "/api/dynamics/steam/bindings")
        assert all(b["online_label"] == "未知" and not b["current_game_id"] for b in bindings["items"])
        dec = SimpleNamespace(umo="demo:GroupMessage:101", group_id="101", extra={}, context_blocks={})
        await rt.before_decision_context(dec)
        ctx = ReplyContext(dec.umo, "101", "p", "今天在玩什么游戏", sender_id="10")
        await rt.before_reply_context(ctx)
        assert not dec.context_blocks and not ctx.system_blocks
        tool = await rt.commands.tool_query_steam_playing(group_id="101", umo=dec.umo)
        assert tool["playing_count"] == 0 and tool["unknown_count"] == 2
        day = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")  # noqa: E731
        ranks = aggregate_playtime_window([], rt.store.list_active_sessions(), [], start_day=day(ts - 360),
                                          end_day=day(ts + 9000), now_ts=ts + 9000, tz=timezone.utc)
        assert [r["total_seconds"] for r in ranks] == [359, 300]
        assert (await poll(now=ts + 300))["retry_at"] == ts + 900
        rt.poller.health.restore(rt.store, rt.config)
        assert (await poll(now=ts + 800))["backoff"]
        rt.config["steam_api_key"] = "new-placeholder"
        mode[0] = "ok"
        recovered = await poll(now=ts + 801)
        assert recovered["retry_at"] == 0 and recovered["playing_count"] == 2
        assert sorted(e["duration_sec"] for e in recovered["events"] if e["kind"] == "closed") == [300, 359]
        assert all(p["duration_sec"] == 0 for p in rt.poller.get_active_players_view(now=ts + 801))

    try:
        asyncio.run(run())
    finally:
        rt.stop()
        reset_hub()
