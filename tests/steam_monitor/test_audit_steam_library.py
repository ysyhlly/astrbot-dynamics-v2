"""T04/T12/T13/T15. Test the public tools and client via deterministic JSON substitutes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from steam_monitor.main import SteamMonitorPlugin
from steam_monitor.runtime import SteamMonitorRuntime

A, B = "76561198040000001", "76561198040000002"
G = "bot1:42"


def event(umo="bot1:GroupMessage:77_42"):
    return SimpleNamespace(unified_msg_origin=umo, get_group_id=lambda: "42", get_sender_id=lambda: "77")


@pytest.fixture
def plugin(tmp_path):
    rt = SteamMonitorRuntime(tmp_path, {"steam_api_key": "fixture", "retry_times": 1})
    rt.client._get_json = AsyncMock(side_effect=AssertionError("unexpected request"))
    rt.client.get_game_name = AsyncMock(return_value="Game")
    p = SteamMonitorPlugin.__new__(SteamMonitorPlugin)
    p.runtime = rt
    try:
        yield p
    finally:
        rt.stop()


def test_empty_group_dm_and_explicit_ids_do_not_enumerate_other_groups(plugin):
    rt = plugin.runtime
    rt.store.upsert_binding(A, qq_id="88", nickname="HiddenName", group_id="bot2:42")
    rt.store.upsert_binding(B, qq_id="89", nickname="Bob", group_id="bot2:42")
    rt.client.get_player_summaries = AsyncMock(return_value=({}, set()))
    rt.client.get_owned_games = AsyncMock(return_value=(0, []))
    rt.client.get_recently_played_games = AsyncMock(return_value=[])
    dm = event("bot1:FriendMessage:77")

    async def run():
        for ev in (event(), dm):
            result = await plugin.steam_find_common_games(ev, "本群")
            assert not result["ok"] and "2" in result["error"] and "HiddenName" not in str(result)
            assert not (await plugin.steam_get_player_library(ev, "我"))["ok"]
            assert not (await plugin.steam_get_player_library(ev, "@88"))["ok"]
        rt.client.get_owned_games.assert_not_awaited()
        for target in (A, f"https://steamcommunity.com/profiles/{A}/"):
            result = await plugin.steam_get_player_library(dm, target)
            assert result["ok"] and result["steam_id"] == result["player"] == A
            assert not result["library_private"] and result["total_games"] == 0
        assert (await plugin.steam_find_common_games(dm, f"{A}, {B}"))["common_count"] == 0
        rt.store.upsert_binding(A, group_id=G)
        rt.store.upsert_binding(B, group_id=G)
        group = await plugin.steam_find_common_games(event(), "本群")
        assert group["ok"] and set(group["players"]) == {"HiddenName", "Bob"}
        assert not (await plugin.steam_find_common_games(dm, "本群"))["ok"]

    asyncio.run(run())


@pytest.mark.parametrize("explicit", [True, False])
def test_intersection_includes_every_player_with_bounded_concurrency(plugin, explicit):
    rt = plugin.runtime
    sids = [str(int(A) + i) for i in range(11)]
    for i, sid in enumerate(sids):
        rt.store.upsert_binding(sid, nickname=f"player-{i}", group_id=G)
    active = peak = 0
    seen = []

    async def owned(sid):
        nonlocal active, peak
        seen.append(sid)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return 1, [{"appid": 570 if sid == sids[-1] else 730, "playtime_forever": 60}]

    rt.client.get_owned_games = owned
    targets = ",".join([*sids, sids[0]]) if explicit else "本群"
    result = asyncio.run(plugin.steam_find_common_games(event(), targets))
    assert sorted(seen) == sids and 1 < peak <= 10
    assert result["ok"] and result["complete"] and len(result["players"]) == 11
    assert result["common_count"] == 0 and result["common_games"] == []


@pytest.mark.parametrize("bad", [(503, None), (200, {}), (200, {"response": {"game_count": 1}}),
                                (200, {"response": {"game_count": 2, "games": [{"appid": 730}]}}),
                                (200, {"response": {"games": ["corrupt"]}}), TimeoutError("sensitive")])
def test_inventory_failure_not_private_or_reported_as_all_players(plugin, bad):
    rt = plugin.runtime
    third = str(int(B) + 1)
    for sid, label in ((A, "Joe"), (B, "Bob"), (third, "Ada")):
        rt.store.upsert_binding(sid, nickname=label, group_id=G)

    async def get(url, *, params, **kwargs):
        if "GetOwnedGames" in url:
            if params["steamid"] == third:
                if isinstance(bad, Exception):
                    raise bad
                return bad
            return 200, {"response": {"game_count": 1, "games": [{"appid": 730, "name": "CS2"}]}}
        if "GetRecentlyPlayedGames" in url:
            return 200, {"response": {"games": []}}
        return 200, {"response": {"players": []}}

    rt.client._get_json = get
    person = asyncio.run(plugin.steam_get_player_library(event(), "Ada"))
    assert not person["ok"] and "失败" in person["error"] and person.get("library_private") is not True
    result = asyncio.run(plugin.steam_find_common_games(event(), "本群"))
    assert not result["ok"] and "失败" in result["error"] and not result["complete"]
    assert result["failed_players"] == ["Ada"] and result["private_players"] == []
    assert "sensitive" not in str(person) + str(result)
    assert not result.get("common_games")


def test_private_skip_is_explicit_and_same_names_never_collapse(plugin):
    rt = plugin.runtime
    labels = ["Joe", "Joe", "Joe（1）", "Private"]
    for i, label in enumerate(labels):
        rt.store.upsert_binding(str(int(A) + i), nickname=label, group_id=G)
    rt.client.get_player_summaries = AsyncMock(return_value=({}, set()))
    rt.client.get_recently_played_games = AsyncMock(return_value=[])

    async def get(url, *, params, **kwargs):
        assert "GetOwnedGames" in url
        if params["steamid"] == str(int(A) + 3):
            return 200, {"response": {}}
        return 200, {"response": {"game_count": 1, "games": [{"appid": 730, "name": "CS2", "playtime_forever": 60}]}}

    rt.client._get_json = get
    both = asyncio.run(plugin.steam_find_common_games(event(), f"{A},{B}"))
    assert both["complete"] and both["common_games"][0]["combined_hours"] == 2
    assert list(both["common_games"][0]["player_hours"].values()) == [1, 1]
    result = asyncio.run(plugin.steam_find_common_games(event(), "本群"))
    assert result["ok"] and not result["complete"] and result["scope"] == "public_players"
    assert result["private_players_skipped"] == ["Private"] and "未参与" in result["note"]
    assert len(set(result["players"])) == 3
    row = result["common_games"][0]
    assert set(result["players"]) == row["player_hours"].keys()
    assert all(value == 1 for value in row["player_hours"].values()) and row["combined_hours"] == 3
    assert A not in str(result) and B not in str(result)
    assert asyncio.run(plugin.steam_get_player_library(event(), "Private"))["library_private"] is True
    ambiguous = asyncio.run(plugin.steam_get_player_library(event(), "Joe"))
    assert not ambiguous["ok"] and "多位" in ambiguous["error"]


@pytest.mark.parametrize("failure", [(503, None), (200, {}), (200, {"appnews": {"newsitems": "bad"}}),
                                    TimeoutError("sensitive")])
def test_news_recovers_without_caching_failure_and_clears_whole_service(plugin, failure):
    rt = plugin.runtime
    payload = (200, {"appnews": {"newsitems": [{"title": "Update", "date": 1000}]}})
    rt.client._get_json = AsyncMock(side_effect=[failure, failure, payload, payload, payload])

    async def run():
        bad = await plugin.steam_get_game_news(event(), "730")
        assert not bad["ok"] and "失败" in bad["error"] and "sensitive" not in str(bad)
        assert rt.client._get_json.await_count == 2
        recovered = await plugin.steam_get_game_news(event(), "730")
        assert recovered["ok"] and not recovered["cached"] and recovered["items"][0]["title"] == "Update"
        assert (await plugin.steam_get_game_news(event(), "730"))["cached"]
        rt.update_config({"clear_cache": True})
        assert not (await plugin.steam_get_game_news(event(), "730"))["cached"]
        rt.update_config({"steam_store_base": "https://fixture.invalid"})
        assert not (await plugin.steam_get_game_news(event(), "730"))["cached"]
        assert rt.client._get_json.await_count == 5

    asyncio.run(run())


def test_verified_empty_news_is_cacheable_and_pending_request_cannot_refill_after_clear(plugin):
    rt = plugin.runtime

    async def run():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def empty(*args, **kwargs):
            waiting.set()
            await release.wait()
            return 200, {"appnews": {"newsitems": []}}

        rt.client._get_json = AsyncMock(side_effect=empty)
        task = asyncio.create_task(rt.library.get_game_news("730"))
        await asyncio.wait_for(waiting.wait(), 3)
        rt.update_config({"clear_cache": True})
        release.set()
        assert (await task)["count"] == 0
        result = await rt.library.get_game_news("730")
        assert result["ok"] and result["count"] == 0 and not result["cached"]
        assert (await rt.library.get_game_news("730"))["cached"]
        assert rt.client._get_json.await_count == 4

    asyncio.run(run())
