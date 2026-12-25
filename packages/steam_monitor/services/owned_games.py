"""Parse owned-game responses and compare every requested public library in bounded batches."""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from typing import Any

# Keep the public (count, games) tuple. Only a successful, empty Steam
# response means the library is hidden. Zero is a genuinely empty library.
UNAVAILABLE = -1
OwnedGames = tuple[int | None, list[dict[str, Any]]]
_BATCH = 10


def parse_owned_games(status: int, data: Any) -> OwnedGames:
    response = data.get("response") if status == 200 and isinstance(data, dict) else None
    if not isinstance(response, dict):
        return UNAVAILABLE, []
    if not response:
        return None, []
    games = response.get("games", [])
    if not isinstance(games, list) or not ("game_count" in response or "games" in response):
        return UNAVAILABLE, []
    try:
        count = int(response.get("game_count", len(games)))
        if count < 0 or (count and not games):
            return UNAVAILABLE, []
        for game in games:
            if not isinstance(game, dict) or not str(game.get("appid") or "").isdigit():
                return UNAVAILABLE, []
            for key in ("playtime_forever", "playtime_2weeks"):
                minutes = float(game.get(key) or 0)
                if not math.isfinite(minutes) or minutes < 0:
                    return UNAVAILABLE, []
    except (TypeError, ValueError, OverflowError):
        return UNAVAILABLE, []
    return count, games


async def read_library(client: Any, sid: str) -> OwnedGames:
    try:
        count, games = await client.get_owned_games(sid)
        if count is not None and count != len(games):
            return UNAVAILABLE, []
        return count, games
    except Exception:
        # Transport failures from alternate clients must not imply a private profile.
        return UNAVAILABLE, []


def _labels(players: list[tuple[str, str]]) -> dict[str, str]:
    """Use stable local numbers for duplicate names. Never append QQ or Steam IDs."""
    counts = Counter(name for _, name in players)
    reserved = set(counts)
    numbers: Counter[str] = Counter()
    result = {}
    for sid, name in players:
        label = name
        if counts[name] > 1:
            while label in reserved:
                numbers[name] += 1
                label = f"{name}（{numbers[name]}）"
            reserved.add(label)
        result[sid] = label
    return result


async def compare_libraries(
    client: Any, players: list[tuple[str, str]], unresolved: list[str], limit: int,
) -> dict[str, Any]:
    labels = _labels(players)
    public: list[str] = []
    private: list[str] = []
    failed: list[str] = []
    # Key playtimes by SID until the display step. After each library only
    # the running intersection needs to survive, not every inventory.
    common: dict[str, dict[str, float]] = {}
    names: dict[str, str] = {}
    for start in range(0, len(players), _BATCH):
        batch = players[start:start + _BATCH]
        results = await asyncio.gather(*(read_library(client, sid) for sid, _ in batch))
        for (sid, _), (count, games) in zip(batch, results, strict=True):
            if count is None:
                private.append(labels[sid])
                continue
            if count == UNAVAILABLE:
                failed.append(labels[sid])
                continue
            by_app = {str(game["appid"]): game for game in games if game.get("appid")}
            if not public:
                common = {appid: {} for appid in by_app}
                names = {appid: str(game.get("name") or f"App {appid}") for appid, game in by_app.items()}
            else:
                for appid in common.keys() - by_app.keys():
                    del common[appid]
            for appid, minutes in common.items():
                minutes[sid] = float(by_app[appid].get("playtime_forever") or 0)
            public.append(labels[sid])

    complete = not (unresolved or private or failed)
    details = {
        "players": public, "private_players_skipped": private, "failed_players": failed,
        "unresolved": unresolved, "complete": complete, "scope": "all" if complete else "public_players",
    }
    if failed or len(public) < 2:
        error = "部分玩家的 Steam 游戏库查询失败，无法确认共同游戏，请稍后重试。" if failed else "公开游戏库的玩家不足 2 位，无法计算共同游戏。"
        return {"ok": False, "error": error, "public_players": public, "private_players": private, **details}

    rows = [
        {
            "appid": appid, "name": names[appid], "combined_hours": round(sum(minutes.values()) / 60.0, 1),
            "player_hours": {labels[sid]: round(value / 60.0, 1) for sid, value in minutes.items()},
        }
        for appid, minutes in common.items()
    ]
    rows.sort(key=lambda row: (row["combined_hours"], row["name"]), reverse=True)
    cap = max(1, min(int(limit or 20), 50))
    if not complete:
        details["note"] = "仅比较成功读取的公开游戏库。私密或未识别的玩家未参与，无法确认所有目标都拥有这些游戏。"
    return {"ok": True, **details, "common_count": len(rows), "common_games": rows[:cap]}
