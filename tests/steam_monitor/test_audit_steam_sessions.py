"""T11/T14. Check the actual panel response, including active and migrated playtime."""

import asyncio
from datetime import datetime, timedelta

import pytest
from steam_monitor.models import ActiveSession
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.store import SteamStore

from chat_dynamics.sdk import reset_hub


@pytest.fixture
def rt(tmp_path):
    reset_hub()
    runtime = SteamMonitorRuntime(tmp_path)
    runtime.start()
    try:
        yield runtime
    finally:
        runtime.stop()
        reset_hub()


def query(rt, **params):
    return asyncio.run(rt.handle.panel.dispatch("GET", "/api/dynamics/steam/sessions", query=params))


def test_hot_games_use_all_players_not_top_twenty_or_current_page(rt):
    for i in range(22):
        game = str(i + 1) if i < 20 else "730"
        sid = str(76561198050000001 + i)
        rt.store.upsert_binding(sid, group_id="bot1:42")
        rt.store.record_play_session(steam_id=sid, game_id=game, game_name=game,
                                     started_at=1000, ended_at=1600 if i < 20 else 1500)
    report = query(rt, group_id="bot1:42", period="all", offset=1, limit=1)
    assert report["total"] == 22 and len(report["items"]) == 1
    assert len(report["leaderboard"]) == 20 and len(report["top_games"]) == 12
    hot = report["top_games"][0]
    assert (hot["game_id"], hot["total_seconds"], hot["player_count"]) == ("730", 1000, 2)


@pytest.mark.parametrize("period", ["all", "30d", None])
def test_sid_and_group_intersection_applies_to_all_sources_and_rankings(rt, period):
    yesterday = (datetime.now().astimezone() - timedelta(days=1)).replace(hour=12)
    end = yesterday.timestamp()
    params = {"period": period} if period else {}
    for group, sid in [("bot1:42", "A"), ("bot1:99", "B")]:
        rt.store.upsert_binding(sid, group_id=group)
        rt.store.record_play_session(steam_id=sid, game_id="730", game_name="CS2",
                                     started_at=end-600, ended_at=end)
        rt.store.execute("INSERT INTO legacy_daily_playtime VALUES (?, ?, '570', 'Dota', 120)",
                         (yesterday.date().isoformat(), sid))
        rt.store.upsert_active_session(ActiveSession(sid, "10", "Live", end+120, last_seen_at=end+240))
    mismatch = query(rt, group_id="bot1:99", steam_id="A", **params)
    assert mismatch["total"] == 0 and mismatch["items"] == mismatch["leaderboard"] == mismatch["top_games"] == []
    for query_args in [{"steam_id": "A"}, {"group_id": "bot1:42", "steam_id": "A"}, {"group_id": "bot1:42"}]:
        report = query(rt, **query_args, **params)
        assert report["total"] == 1 and report["items"][0]["steam_id"] == "A"
        assert len(report["leaderboard"]) == 1 and report["leaderboard"][0]["total_seconds"] == 840
        assert sum(row["total_seconds"] for row in report["top_games"]) == 840


def test_concurrent_unbind_cannot_split_detail_and_ranking_snapshots(rt, monkeypatch):
    group = "bot1:42"
    rt.store.upsert_binding("A", group_id=group)
    rt.store.record_play_session(steam_id="A", game_id="730", game_name="CS2", started_at=1000, ended_at=1600)
    writer = SteamStore(rt.store.db_path)
    writer.init()
    read_ids = rt.store.list_group_players

    def unbind_after_read(group_id):
        members = read_ids(group_id)
        if members:
            assert writer.delete_binding("A", group_id=group_id)
        return members

    monkeypatch.setattr(rt.store, "list_group_players", unbind_after_read)
    try:
        first = query(rt, group_id=group, steam_id="A", period="all")
        assert first["total"] == len(first["leaderboard"]) == len(first["top_games"]) == 1
        after = query(rt, group_id=group, steam_id="A", period="all")
        assert after["total"] == len(after["leaderboard"]) == len(after["top_games"]) == 0
        assert query(rt, steam_id="A", period="all")["total"] == 1
    finally:
        writer.close()
