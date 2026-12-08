"""Unit tests for SteamLibraryService (Store search, details, news, player library, common games)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from steam_monitor.models import PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime


class _FakeSteamClient:
    def __init__(self, *, api_key: str = "test-key") -> None:
        self.api_key = api_key
        self.steam_api_base = "https://api.steampowered.com"
        self.steam_store_base = "https://store.steampowered.com"
        self.owned_map: dict[str, tuple[int | None, list[dict[str, Any]]]] = {}
        self.recent_map: dict[str, list[dict[str, Any]]] = {}
        self.summaries: dict[str, PlayerStatus] = {}
        self.json_routes: dict[str, tuple[int, Any]] = {}

    async def _get_json(self, url: str, **_kwargs: Any) -> tuple[int, Any]:
        for key, val in self.json_routes.items():
            if key in url:
                return val
        return 404, None

    async def resolve_steam_input(self, raw: str) -> str | None:
        return raw if raw.isdigit() and len(raw) == 17 else None

    async def get_player_summaries(self, steam_ids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        found = {sid: self.summaries[sid] for sid in steam_ids if sid in self.summaries}
        missing = {sid for sid in steam_ids if sid not in found}
        return found, missing

    async def get_owned_games(self, steam_id: str) -> tuple[int | None, list[dict[str, Any]]]:
        return self.owned_map.get(steam_id, (None, []))

    async def get_recently_played_games(self, steam_id: str, count: int = 5) -> list[dict[str, Any]]:
        return (self.recent_map.get(steam_id) or [])[:count]

    async def get_game_name(self, appid: str, fallback: str = "") -> str:
        return {"730": "Counter-Strike 2", "105600": "Terraria"}.get(appid, fallback or f"App {appid}")


def test_store_search_details_and_news(tmp_path: Path) -> None:
    rt = SteamMonitorRuntime(tmp_path, {"steam_api_key": "k"})
    rt.store.init()
    fake = _FakeSteamClient()
    fake.json_routes = {
        "/api/storesearch/": (
            200,
            {
                "total": 1,
                "items": [
                    {"id": 105600, "name": "Terraria", "price": {"currency": "CNY", "initial": 4200, "final": 2100}}
                ],
            },
        ),
        "/api/appdetails": (
            200,
            {
                "105600": {
                    "success": True,
                    "data": {
                        "name": "Terraria",
                        "type": "game",
                        "is_free": False,
                        "price_overview": {
                            "currency": "CNY",
                            "initial_formatted": "¥ 42.00",
                            "final_formatted": "¥ 21.00",
                            "discount_percent": 50,
                        },
                        "genres": [{"description": "动作"}, {"description": "冒险"}],
                        "categories": [{"description": "多人"}, {"description": "在线合作"}],
                        "developers": ["Re-Logic"],
                        "publishers": ["Re-Logic"],
                        "release_date": {"date": "2011年5月16日"},
                        "short_description": "<b>挖掘</b>、战斗、探索、建造！",
                    },
                }
            },
        ),
        "GetNumberOfCurrentPlayers": (200, {"response": {"result": 1, "player_count": 32100}}),
        "/appreviews/": (
            200,
            {"query_summary": {"review_score_desc": "好评如潮", "total_reviews": 1000, "total_positive": 975}},
        ),
        "GetNewsForApp": (
            200,
            {
                "appnews": {
                    "newsitems": [
                        {
                            "title": "Patch 1.4.5 Released",
                            "date": 1735689600,
                            "feedlabel": "Community Announcements",
                            "contents": "[b]Big update[/b] with new bosses!",
                            "url": "https://store.steampowered.com/news/1",
                        }
                    ]
                }
            },
        ),
    }
    rt.library.client = fake  # type: ignore[assignment]

    search_res = asyncio.run(rt.library.search_store("泰拉瑞亚"))
    assert search_res["ok"] is True
    assert search_res["items"][0]["appid"] == "105600"
    assert search_res["items"][0]["discount_percent"] == 50

    details_res = asyncio.run(rt.library.get_game_details("泰拉瑞亚"))
    assert details_res["ok"] is True
    assert details_res["current_players"] == 32100
    assert details_res["reviews"]["positive_percent"] == 97.5
    assert "多人" in details_res["multiplayer_features"]
    assert "挖掘" in details_res["short_description"]

    news_res = asyncio.run(rt.library.get_game_news("泰拉瑞亚", count=3))
    assert news_res["ok"] is True
    assert news_res["items"][0]["title"] == "Patch 1.4.5 Released"
    assert "[b]" not in news_res["items"][0]["summary"]
    rt.stop()


def test_player_library_and_common_games_with_qq_bindings(tmp_path: Path) -> None:
    rt = SteamMonitorRuntime(tmp_path, {"steam_api_key": "k"})
    rt.store.init()
    sid_a = "76561198000000001"
    sid_b = "76561198000000002"
    sid_c = "76561198000000003"
    rt.store.upsert_binding(sid_a, qq_id="10001", nickname="张三", last_persona_name="ZhangSan", group_id="aiocqhttp:999")
    rt.store.upsert_binding(sid_b, qq_id="10002", nickname="李四", last_persona_name="LiSi", group_id="aiocqhttp:999")
    rt.store.upsert_binding(sid_c, qq_id="10003", nickname="王五", last_persona_name="WangWu", group_id="aiocqhttp:999")

    fake = _FakeSteamClient()
    fake.summaries[sid_a] = PlayerStatus(steam_id=sid_a, persona_name="ZhangSan", personastate=1, game_id="730", game_name="CS2", visibility=3)
    fake.owned_map[sid_a] = (
        3,
        [
            {"appid": 730, "name": "Counter-Strike 2", "playtime_forever": 6000, "playtime_2weeks": 120},
            {"appid": 105600, "name": "Terraria", "playtime_forever": 1800, "playtime_2weeks": 0},
            {"appid": 646570, "name": "Slay the Spire", "playtime_forever": 900, "playtime_2weeks": 60},
        ],
    )
    fake.owned_map[sid_b] = (
        2,
        [
            {"appid": 730, "name": "Counter-Strike 2", "playtime_forever": 3000, "playtime_2weeks": 30},
            {"appid": 105600, "name": "Terraria", "playtime_forever": 600, "playtime_2weeks": 0},
        ],
    )
    fake.owned_map[sid_c] = (None, [])  # Private profile
    rt.library.client = fake  # type: ignore[assignment]

    # Self lookup via sender_id
    lib_res = asyncio.run(
        rt.library.get_player_library("我", group_id="999", umo="aiocqhttp:GroupMessage:999", sender_id="10001")
    )
    assert lib_res["ok"] is True
    assert lib_res["player"] == "张三"
    assert lib_res["total_games"] == 3
    assert lib_res["games"][0]["appid"] == "730"

    # Filtered lookup by nickname
    filtered = asyncio.run(
        rt.library.get_player_library("张三", group_id="999", umo="aiocqhttp:GroupMessage:999", query="terraria")
    )
    assert filtered["matched_count"] == 1
    assert filtered["games"][0]["appid"] == "105600"

    # Private library lookup
    priv = asyncio.run(rt.library.get_player_library("王五", group_id="999", umo="aiocqhttp:GroupMessage:999"))
    assert priv["ok"] is True
    assert priv["library_private"] is True

    # Common games across whole group (skips private player gracefully)
    common = asyncio.run(
        rt.library.find_common_games("本群", group_id="999", umo="aiocqhttp:GroupMessage:999", sender_id="10001")
    )
    assert common["ok"] is True
    assert common["common_count"] == 2
    assert common["private_players_skipped"] == ["王五"]
    assert common["common_games"][0]["appid"] == "730"
    assert common["common_games"][0]["combined_hours"] == 150.0
    rt.stop()
