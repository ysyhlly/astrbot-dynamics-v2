"""Steam Store search/details/news, player library, and multi-player common games service."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from typing import Any

from ..defaults import PERSONA_STATE_LABELS
from ..models import PlayerBinding
from ..store import SteamStore
from .steam_client import SteamApiClient
from .steam_parsers import (
    KNOWN_APP_ALIASES,
    STEAM_STORE_COOKIES,
    clean_store_text,
    derive_scoped_group_id,
    extract_qq_hint,
    fmt_store_price,
    fmt_utc_date,
)

_KNOWN_APP_ALIASES = KNOWN_APP_ALIASES
_STEAM_STORE_COOKIES = STEAM_STORE_COOKIES
_clean_text = clean_store_text
_extract_qq_hint = extract_qq_hint
_fmt_price = fmt_store_price
_fmt_ts = fmt_utc_date


class SteamLibraryService:
    """Provides Steam Store lookup, game news, player library, and common-game matching."""

    def __init__(
        self,
        store: SteamStore,
        client: SteamApiClient,
        config_getter: Callable[[], dict[str, Any]],
    ) -> None:
        self.store = store
        self.client = client
        self._config_getter = config_getter
        self._cache: dict[str, tuple[float, Any]] = {}

    def _cfg(self) -> dict[str, Any]:
        try:
            cfg = self._config_getter()
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def _default_cc(self, country_code: str = "") -> str:
        cc = str(country_code or self._cfg().get("price_region") or "CN").strip().upper()
        return cc if len(cc) == 2 and cc.isalpha() else "CN"

    def _cache_get(self, key: str, ttl: float) -> Any | None:
        item = self._cache.get(key)
        if item and (time.time() - item[0]) < ttl:
            return item[1]
        return None

    def _cache_set(self, key: str, value: Any) -> None:
        if len(self._cache) >= 256:
            oldest_key = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest_key, None)
        self._cache[key] = (time.time(), value)

    # ------------------------------------------------------------------
    # Steam Store Search / Game Details / Game News (Public, No API Key)
    # ------------------------------------------------------------------

    async def search_store(self, query: str, *, country_code: str = "", limit: int = 8) -> dict[str, Any]:
        term = str(query or "").strip()
        if not term:
            return {"ok": False, "error": "搜索关键词不能为空。"}
        cc = self._default_cc(country_code)
        cap = max(1, min(int(limit or 8), 20))
        ckey = f"storesearch:{cc}:{term.lower()}"
        cached = self._cache_get(ckey, 600.0)
        if cached is not None:
            return {**cached, "items": cached["items"][:cap], "cached": True}

        url = f"{self.client.steam_store_base}/api/storesearch/"
        try:
            status, data = await self.client._get_json(
                url,
                params={"term": term, "l": "schinese", "cc": cc},
                cookies=_STEAM_STORE_COOKIES,
                timeout=12.0,
            )
        except Exception as exc:
            return {"ok": False, "error": f"Steam 商店搜索失败：{exc}"}

        if status != 200 or not isinstance(data, dict):
            return {"ok": False, "error": f"Steam 商店搜索返回异常状态（HTTP {status}）。"}

        items: list[dict[str, Any]] = []
        for raw in data.get("items") or []:
            if not isinstance(raw, dict):
                continue
            appid = str(raw.get("id") or "").strip()
            if not appid:
                continue
            price = raw.get("price") if isinstance(raw.get("price"), dict) else None
            if price:
                currency = str(price.get("currency") or cc)
                initial = int(price.get("initial") or 0)
                final = int(price.get("final") or 0)
                discount = int(round((1.0 - final / initial) * 100)) if initial > 0 and final < initial else 0
                price_text = "免费游玩" if final == 0 else _fmt_price(final, currency)
                orig_text = _fmt_price(initial, currency) if discount > 0 else ""
            else:
                price_text, orig_text, discount = "免费 / 未定价", "", 0
            items.append(
                {
                    "appid": appid,
                    "name": str(raw.get("name") or f"App {appid}"),
                    "price": price_text,
                    "original_price": orig_text,
                    "discount_percent": discount,
                    "store_url": f"https://store.steampowered.com/app/{appid}/",
                }
            )
        payload = {"ok": True, "query": term, "country_code": cc, "total": int(data.get("total") or len(items)), "items": items}
        self._cache_set(ckey, payload)
        return {**payload, "items": items[:cap], "cached": False}

    async def resolve_appid(self, app_or_query: str, *, country_code: str = "") -> tuple[str | None, str]:
        raw = str(app_or_query or "").strip()
        if not raw:
            return None, "游戏名称或 AppID 不能为空。"
        if raw.isdigit():
            return raw, ""
        alias_hit = _KNOWN_APP_ALIASES.get(raw.lower())
        if alias_hit:
            return alias_hit, ""
        res = await self.search_store(raw, country_code=country_code, limit=3)
        if not res.get("ok"):
            return None, str(res.get("error") or "无法解析游戏 AppID。")
        items = res.get("items") or []
        if not items:
            return None, f"未在 Steam 商店找到与「{raw}」匹配的游戏。"
        return str(items[0]["appid"]), ""

    async def _fetch_player_count(self, appid: str) -> int | None:
        url = f"{self.client.steam_api_base}/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
        try:
            st, data = await self.client._get_json(url, params={"appid": appid}, timeout=8.0)
            if st == 200 and isinstance(data, dict):
                resp = data.get("response") or {}
                if resp.get("result") == 1 and resp.get("player_count") is not None:
                    return int(resp["player_count"])
        except Exception:
            pass
        return None

    async def _fetch_review_summary(self, appid: str) -> dict[str, Any]:
        url = f"{self.client.steam_store_base}/appreviews/{appid}"
        try:
            st, data = await self.client._get_json(
                url,
                params={"json": 1, "language": "all", "purchase_type": "all", "num_per_page": 0},
                timeout=8.0,
            )
            if st == 200 and isinstance(data, dict):
                qs = data.get("query_summary") or {}
                total = int(qs.get("total_reviews") or 0)
                pos = int(qs.get("total_positive") or 0)
                pct = round((pos / total) * 100.0, 1) if total > 0 else None
                return {
                    "score_desc": str(qs.get("review_score_desc") or ""),
                    "total_reviews": total,
                    "positive_percent": pct,
                }
        except Exception:
            pass
        return {}

    async def get_game_details(self, app_or_query: str, *, country_code: str = "") -> dict[str, Any]:
        cc = self._default_cc(country_code)
        appid, err = await self.resolve_appid(app_or_query, country_code=cc)
        if not appid:
            return {"ok": False, "error": err}

        ckey = f"appdetails:{cc}:{appid}"
        cached = self._cache_get(ckey, 900.0)
        if cached is not None:
            return {**cached, "cached": True}

        details_url = f"{self.client.steam_store_base}/api/appdetails"
        try:
            (st, payload), players, reviews = await asyncio.gather(
                self.client._get_json(
                    details_url,
                    params={"appids": appid, "l": "schinese", "cc": cc},
                    cookies=_STEAM_STORE_COOKIES,
                    timeout=12.0,
                ),
                self._fetch_player_count(appid),
                self._fetch_review_summary(appid),
            )
        except Exception as exc:
            return {"ok": False, "error": f"获取 Steam 游戏详情失败：{exc}"}

        entry = payload.get(appid) if st == 200 and isinstance(payload, dict) else None
        if not isinstance(entry, dict) or not entry.get("success") or not isinstance(entry.get("data"), dict):
            return {"ok": False, "error": f"未找到 AppID {appid} 的 Steam 商店详情（可能锁区或已下架）。"}

        d = entry["data"]
        po = d.get("price_overview") if isinstance(d.get("price_overview"), dict) else None
        if d.get("is_free"):
            price_info = {"is_free": True, "current": "免费游玩", "original": "", "discount_percent": 0}
        elif po:
            price_info = {
                "is_free": False,
                "current": str(po.get("final_formatted") or _fmt_price(po.get("final"), str(po.get("currency") or cc))),
                "original": str(po.get("initial_formatted") or ""),
                "discount_percent": int(po.get("discount_percent") or 0),
                "currency": str(po.get("currency") or cc),
            }
        else:
            price_info = {"is_free": False, "current": "暂未发售或无价格", "original": "", "discount_percent": 0}

        genres = [str(g.get("description") or "") for g in (d.get("genres") or []) if isinstance(g, dict) and g.get("description")]
        categories = [str(c.get("description") or "") for c in (d.get("categories") or []) if isinstance(c, dict) and c.get("description")]
        multiplayer_tags = [c for c in categories if any(k in c for k in ("多人", "合作", "联机", "PvP", "Multi", "Co-op", "Online"))]

        result: dict[str, Any] = {
            "ok": True,
            "appid": appid,
            "name": str(d.get("name") or f"App {appid}"),
            "type": str(d.get("type") or "game"),
            "country_code": cc,
            "price": price_info,
            "current_players": players,
            "reviews": reviews,
            "release_date": str((d.get("release_date") or {}).get("date") or ""),
            "developers": [str(x) for x in (d.get("developers") or [])[:4]],
            "publishers": [str(x) for x in (d.get("publishers") or [])[:4]],
            "genres": genres[:8],
            "multiplayer_features": multiplayer_tags[:8],
            "short_description": _clean_text(str(d.get("short_description") or ""), max_len=450),
            "store_url": f"https://store.steampowered.com/app/{appid}/",
        }
        self._cache_set(ckey, result)
        return {**result, "cached": False}

    async def get_game_news(self, app_or_query: str, *, count: int = 5) -> dict[str, Any]:
        appid, err = await self.resolve_appid(app_or_query)
        if not appid:
            return {"ok": False, "error": err}
        cap = max(1, min(int(count or 5), 10))
        ckey = f"appnews:{appid}:{cap}"
        cached = self._cache_get(ckey, 600.0)
        if cached is not None:
            return {**cached, "cached": True}

        url = f"{self.client.steam_api_base}/ISteamNews/GetNewsForApp/v2/"
        try:
            st, data = await self.client._get_json(
                url,
                params={
                    "appid": appid,
                    "count": cap,
                    "maxlength": 500,
                    "feeds": "steam_community_announcements",
                    "format": "json",
                },
                timeout=12.0,
            )
            items_raw = ((data.get("appnews") or {}).get("newsitems") or []) if st == 200 and isinstance(data, dict) else []
            if not items_raw:
                st, data = await self.client._get_json(
                    url,
                    params={"appid": appid, "count": cap, "maxlength": 500, "format": "json"},
                    timeout=12.0,
                )
                items_raw = ((data.get("appnews") or {}).get("newsitems") or []) if st == 200 and isinstance(data, dict) else []
        except Exception as exc:
            return {"ok": False, "error": f"获取游戏更新公告失败：{exc}"}
        news_items = [
            {
                "title": str(it.get("title") or "").strip(),
                "date": _fmt_ts(it.get("date")),
                "feed": str(it.get("feedlabel") or it.get("feedname") or ""),
                "summary": _clean_text(str(it.get("contents") or ""), max_len=360),
                "url": str(it.get("url") or ""),
            }
            for it in items_raw
            if isinstance(it, dict)
        ]
        game_name = await self.client.get_game_name(appid, fallback=str(app_or_query))
        payload = {"ok": True, "appid": appid, "game_name": game_name, "count": len(news_items), "items": news_items}
        self._cache_set(ckey, payload)
        return {**payload, "cached": False}

    # ------------------------------------------------------------------
    # Member Resolution (reuses steam_monitor bindings, QQ-isolated)
    # ------------------------------------------------------------------

    def _list_candidate_bindings(self, scoped_gid: str) -> list[PlayerBinding]:
        if scoped_gid:
            sids = self.store.list_group_players(scoped_gid)
            bindings = [b for sid in sids if (b := self.store.get_binding(sid)) is not None]
            if bindings:
                return bindings
        return self.store.list_bindings()

    async def resolve_member(
        self,
        target: str = "",
        *,
        group_id: str = "",
        umo: str = "",
        sender_id: str = "",
    ) -> tuple[str | None, str, str]:
        """Resolve a target (self/QQ/nickname/SteamID/URL/FriendCode) to ``(steam_id, display_name, error)``."""
        scoped_gid = derive_scoped_group_id(umo, group_id)
        raw = str(target or "").strip()

        if not raw or raw.lower() in {"me", "self", "我", "自己", "本人"}:
            if not sender_id:
                return None, "", "未识别到发送者 QQ，请指定群友昵称、QQ 号或 SteamID。"
            b = await asyncio.to_thread(self.store.find_binding_by_qq, sender_id)
            if not b:
                return None, "", "你还没有在本群绑定 Steam 账号，可先发送 `/steam 绑定 <好友码或主页链接>`。"
            return b.steam_id, b.display_name, ""

        qq_hint = _extract_qq_hint(raw)
        if qq_hint:
            b = await asyncio.to_thread(self.store.find_binding_by_qq, qq_hint)
            if b:
                return b.steam_id, b.display_name, ""

        candidates = await asyncio.to_thread(self._list_candidate_bindings, scoped_gid)
        low = raw.lower()
        for b in candidates:
            if low in {b.nickname.lower(), b.last_persona_name.lower(), b.display_name.lower(), b.steam_id}:
                return b.steam_id, b.display_name, ""
        partial = [
            b
            for b in candidates
            if low in b.nickname.lower() or low in b.last_persona_name.lower() or low in b.display_name.lower()
        ]
        if len(partial) == 1:
            return partial[0].steam_id, partial[0].display_name, ""
        if len(partial) > 1:
            names = "、".join(b.display_name for b in partial[:5])
            return None, "", f"「{raw}」匹配到多位群友（{names}），请提供更精确的昵称或 QQ 号。"

        resolved_sid = await self.client.resolve_steam_input(raw)
        if resolved_sid:
            existing = await asyncio.to_thread(self.store.get_binding, resolved_sid)
            return resolved_sid, (existing.display_name if existing else resolved_sid), ""

        return None, "", f"未找到与「{raw}」对应的绑定群友或有效 SteamID。"

    # ------------------------------------------------------------------
    # Player Library & Multi-Player Common Games
    # ------------------------------------------------------------------

    async def get_player_library(
        self,
        target: str = "",
        *,
        group_id: str = "",
        umo: str = "",
        sender_id: str = "",
        query: str = "",
        limit: int = 20,
        sort_by: str = "playtime",
    ) -> dict[str, Any]:
        if not self.client.api_key:
            return {"ok": False, "error": "Steam 监控尚未配置 steam_api_key，无法查询个人游戏库（商店搜索/详情/更新公告仍可正常使用）。"}

        sid, label, err = await self.resolve_member(target, group_id=group_id, umo=umo, sender_id=sender_id)
        if not sid:
            return {"ok": False, "error": err}

        cap = max(1, min(int(limit or 20), 50))
        q = str(query or "").strip().lower()
        (statuses, _), (game_count, owned), recent = await asyncio.gather(
            self.client.get_player_summaries([sid]),
            self.client.get_owned_games(sid),
            self.client.get_recently_played_games(sid, count=10),
        )
        ps = statuses.get(sid)
        display_name = label if label != sid else (ps.persona_name if ps else sid)
        status_block = (
            {
                "persona_name": ps.persona_name,
                "online_state": PERSONA_STATE_LABELS.get(ps.personastate, "未知"),
                "current_game": ps.game_name or "",
                "current_game_id": ps.game_id or "",
                "profile_public": ps.visibility == 3,
            }
            if ps
            else {}
        )

        recent_items = [
            {
                "appid": str(g.get("appid") or ""),
                "name": str(g.get("name") or f"App {g.get('appid')}"),
                "recent_2w_hours": round(float(g.get("playtime_2weeks") or 0) / 60.0, 1),
                "total_hours": round(float(g.get("playtime_forever") or 0) / 60.0, 1),
            }
            for g in recent
        ]

        if game_count is None:
            return {
                "ok": True,
                "player": display_name,
                "steam_id": sid,
                "status": status_block,
                "library_private": True,
                "note": "该玩家的 Steam「游戏详情」可能未设为公开，无法读取已购游戏库。",
                "recent_games": recent_items,
                "games": [],
            }

        total_hours = round(sum(float(g.get("playtime_forever") or 0) for g in owned) / 60.0, 1)
        filtered = [g for g in owned if not q or q in str(g.get("name") or "").lower()]
        if str(sort_by or "playtime").lower() == "recent":
            filtered.sort(key=lambda g: (int(g.get("playtime_2weeks") or 0), int(g.get("playtime_forever") or 0)), reverse=True)
        else:
            filtered.sort(key=lambda g: int(g.get("playtime_forever") or 0), reverse=True)

        games_out = [
            {
                "appid": str(g.get("appid") or ""),
                "name": str(g.get("name") or f"App {g.get('appid')}"),
                "total_hours": round(float(g.get("playtime_forever") or 0) / 60.0, 1),
                "recent_2w_hours": round(float(g.get("playtime_2weeks") or 0) / 60.0, 1),
            }
            for g in filtered[:cap]
        ]
        return {
            "ok": True,
            "player": display_name,
            "steam_id": sid,
            "status": status_block,
            "library_private": False,
            "total_games": game_count,
            "total_hours": total_hours,
            "matched_count": len(filtered),
            "query": query,
            "recent_games": recent_items,
            "games": games_out,
        }

    async def find_common_games(
        self,
        targets: list[str] | str = "",
        *,
        group_id: str = "",
        umo: str = "",
        sender_id: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        if not self.client.api_key:
            return {"ok": False, "error": "Steam 监控尚未配置 steam_api_key，无法对比群友游戏库。"}

        scoped_gid = derive_scoped_group_id(umo, group_id)
        if isinstance(targets, str):
            raw_list = [tok.strip() for tok in re.split(r"[,，、\s]+", targets) if tok.strip()]
        else:
            raw_list = [str(tok).strip() for tok in (targets or []) if str(tok).strip()]

        resolved: list[tuple[str, str]] = []
        unresolved: list[str] = []
        if not raw_list or (len(raw_list) == 1 and raw_list[0].lower() in {"all", "全部", "本群", "群里"}):
            bindings = await asyncio.to_thread(self._list_candidate_bindings, scoped_gid)
            resolved = [(b.steam_id, b.display_name) for b in bindings[:10]]
        else:
            seen_sids: set[str] = set()
            for item in raw_list[:10]:
                sid, label, err = await self.resolve_member(item, group_id=group_id, umo=umo, sender_id=sender_id)
                if sid and sid not in seen_sids:
                    seen_sids.add(sid)
                    resolved.append((sid, label))
                elif not sid:
                    unresolved.append(f"{item}（{err}）")

        if len(resolved) < 2:
            return {
                "ok": False,
                "error": "至少需要 2 位有效 Steam 玩家才能计算共同游戏。",
                "resolved": [name for _, name in resolved],
                "unresolved": unresolved,
            }

        results = await asyncio.gather(*(self.client.get_owned_games(sid) for sid, _ in resolved))
        public_players: list[tuple[str, str, dict[str, dict[str, Any]]]] = []
        private_players: list[str] = []
        for (sid, label), (cnt, games) in zip(resolved, results, strict=False):
            if cnt is None:
                private_players.append(label)
                continue
            by_app = {str(g.get("appid") or ""): g for g in games if g.get("appid")}
            public_players.append((sid, label, by_app))

        if len(public_players) < 2:
            return {
                "ok": False,
                "error": "公开游戏库的玩家不足 2 位，无法计算共同游戏。",
                "public_players": [p[1] for p in public_players],
                "private_players": private_players,
                "unresolved": unresolved,
            }

        common_appids = set.intersection(*(set(by_app.keys()) for _, _, by_app in public_players))
        common_rows: list[dict[str, Any]] = []
        for appid in common_appids:
            per_player: dict[str, float] = {}
            total_min = 0.0
            game_name = ""
            for _, label, by_app in public_players:
                g = by_app[appid]
                if not game_name:
                    game_name = str(g.get("name") or f"App {appid}")
                mins = float(g.get("playtime_forever") or 0)
                total_min += mins
                per_player[label] = round(mins / 60.0, 1)
            common_rows.append(
                {
                    "appid": appid,
                    "name": game_name,
                    "combined_hours": round(total_min / 60.0, 1),
                    "player_hours": per_player,
                }
            )
        common_rows.sort(key=lambda r: (r["combined_hours"], r["name"]), reverse=True)
        cap = max(1, min(int(limit or 20), 50))
        return {
            "ok": True,
            "players": [p[1] for p in public_players],
            "private_players_skipped": private_players,
            "unresolved": unresolved,
            "common_count": len(common_rows),
            "common_games": common_rows[:cap],
        }
