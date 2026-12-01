"""Tests for SteamApiClient (mocked HTTP) and pure state_machine transitions."""

from __future__ import annotations

import asyncio
from datetime import timezone
from pathlib import Path
from typing import Any

from steam_monitor.services.state_machine import (
    aggregate_playtime_window,
    apply_poll_observation,
    format_duration,
    should_skip_game,
)
from steam_monitor.services.steam_client import SteamApiClient
from steam_monitor.store import SteamStore


def test_state_machine_start_debounce_fluctuation_and_close() -> None:
    # 1. Start playing
    s1, ev1 = apply_poll_observation(None, "730", now=1000.0, steam_id="76561198000000001", game_name="CS2", debounce_seconds=180)
    assert s1 is not None and s1.state == "playing"
    assert [e.kind for e in ev1] == ["started"]

    # 2. API outage freezes session without closing
    s_frozen, ev_frozen = apply_poll_observation(s1, None, now=1060.0, steam_id="76561198000000001", api_ok=False, debounce_seconds=180)
    assert s_frozen is not None and s_frozen.state == "playing"
    assert s_frozen.consecutive_failures == 1
    assert ev_frozen == []

    # 3. Exit detected -> confirming_exit (no closed event yet)
    s2, ev2 = apply_poll_observation(s_frozen, None, now=1100.0, steam_id="76561198000000001", debounce_seconds=180)
    assert s2 is not None and s2.state == "confirming_exit"
    assert s2.exited_at == 1100.0 and s2.exit_deadline == 1280.0
    assert ev2 == []

    # 4. Returns to same game within debounce -> fluctuation resume, original started_at preserved
    s3, ev3 = apply_poll_observation(s2, "730", now=1200.0, steam_id="76561198000000001", game_name="CS2", debounce_seconds=180)
    assert s3 is not None and s3.state == "playing" and s3.started_at == 1000.0
    assert [e.kind for e in ev3] == ["fluctuation"]

    # 5. Exits again and stays gone past deadline -> closed with exited_at duration
    s4, _ = apply_poll_observation(s3, None, now=1500.0, steam_id="76561198000000001", debounce_seconds=120)
    assert s4 is not None and s4.state == "confirming_exit"
    s5, ev5 = apply_poll_observation(s4, None, now=1630.0, steam_id="76561198000000001", debounce_seconds=120)
    assert s5 is None
    assert len(ev5) == 1 and ev5[0].kind == "closed"
    assert ev5[0].duration_sec == 500.0  # 1500 - 1000


def test_game_filter_modes_and_playtime_aggregation() -> None:
    assert not should_skip_game("全部游戏", "730", "570")
    assert should_skip_game("白名单", "730, 570", "440")
    assert not should_skip_game("白名单", "730, 570", "730")
    assert should_skip_game("黑名单", "440，570", "440")
    assert not should_skip_game("黑名单", "440，570", "730")
    assert format_duration(3720) == "1小时2分钟"

    # Aggregate closed + legacy daily
    ranked = aggregate_playtime_window(
        closed_sessions=[{"steam_id": "u1", "game_id": "730", "game_name": "CS2", "started_at": 1700000000.0, "ended_at": 1700003600.0}],
        active_sessions=[],
        legacy_daily_rows=[{"day_key": "2023-11-14", "steam_id": "u2", "game_id": "570", "game_name": "Dota 2", "seconds": 1800.0}],
        start_day="2023-11-14",
        end_day="2023-11-15",
        now_ts=1700010000.0,
        tz=timezone.utc,
    )
    assert [r["steam_id"] for r in ranked] == ["u1", "u2"]
    assert ranked[0]["total_seconds"] == 3600.0
    assert ranked[1]["total_seconds"] == 1800.0


def test_steam_client_vanity_summaries_games_and_localization(tmp_path: Path) -> None:
    store = SteamStore(tmp_path / "client.db")
    store.init()
    cfg: dict[str, Any] = {"steam_api_key": "FAKE_KEY", "sgdb_api_key": "SGDB_KEY", "retry_times": 1}
    client = SteamApiClient(lambda: cfg, store=store)

    async def fake_get_json(url: str, *, params: dict[str, Any] | None = None, **kwargs: Any) -> tuple[int, Any]:
        _ = kwargs
        if "ResolveVanityURL" in url:
            if (params or {}).get("vanityurl") == "gaben":
                return 200, {"response": {"success": 1, "steamid": "76561197960287930"}}
            return 200, {"response": {"success": 42}}
        if "GetPlayerSummaries" in url:
            return 200, {
                "response": {
                    "players": [
                        {
                            "steamid": "76561197960287930",
                            "personaname": "GabeN",
                            "personastate": 1,
                            "gameid": "570",
                            "gameextrainfo": "Dota 2",
                            "avatarfull": "https://img/gabe.jpg",
                        }
                    ]
                }
            }
        if "GetRecentlyPlayedGames" in url:
            return 200, {"response": {"games": [{"appid": 570, "name": "Dota 2", "playtime_2weeks": 120}]}}
        if "GetOwnedGames" in url:
            return 200, {"response": {"game_count": 2, "games": [{"appid": 570, "name": "Dota 2", "playtime_forever": 600}]}}
        if "appdetails" in url:
            return 200, {"570": {"success": True, "data": {"name": "刀塔2", "header_image": "https://cdn/570.jpg"}}}
        if "grids/steam/570" in url:
            return 200, {"data": [{"url": "https://sgdb/570.png"}]}
        return 404, None

    client._get_json = fake_get_json  # type: ignore[method-assign]

    async def _run() -> None:
        assert await client.resolve_steam_input("76561197960287930") == "76561197960287930"
        assert await client.resolve_steam_input("https://steamcommunity.com/id/gaben/") == "76561197960287930"
        assert await client.resolve_steam_input("gaben") == "76561197960287930"
        assert await client.resolve_steam_input("22202") is None
        assert await client.resolve_steam_input("[U:1:22202]") == "76561197960287930"
        assert await client.resolve_steam_input("STEAM_0:0:11101") == "76561197960287930"

        statuses, failed = await client.get_player_summaries(["76561197960287930", "76561198000000099"])
        assert "76561197960287930" in statuses
        assert statuses["76561197960287930"].game_id == "570"
        assert "76561198000000099" in failed

        recent = await client.get_recently_played_games("76561197960287930")
        assert len(recent) == 1 and recent[0]["appid"] == 570
        cnt, owned = await client.get_owned_games("76561197960287930")
        assert cnt == 2 and len(owned) == 1

        zh = await client.get_game_name("570", fallback="Dota 2")
        assert zh == "刀塔2"
        assert store.get_game_cache("570")["name_zh"] == "刀塔2"  # type: ignore[index]

        cover = await client.get_cover_url("570")
        assert cover == "https://sgdb/570.png"

    try:
        asyncio.run(_run())
    finally:
        store.close()
