"""Lean async Steam Web API, Store, SGDB & ITAD client with lazy aiohttp import."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import ssl
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..defaults import (
    DEFAULT_ITAD_API_BASE,
    DEFAULT_SGDB_API_BASE,
    DEFAULT_STEAM_API_BASE,
    DEFAULT_STEAM_STORE_BASE,
    STEAM_ACHIEVEMENT_ICON_BASE,
    STEAM_CDN_APP_ASSETS,
)
from ..models import PlayerStatus
from ..store import SteamStore
from .steam_parsers import (
    STEAM_STORE_COOKIES,
    decode_steam_invite_code,
    parse_player_summary,
    parse_steam_input_local,
)

logger = logging.getLogger("steam_monitor.client")

_ALLOWED_CA_EXTS = frozenset({".pem", ".crt", ".cer"})
_STEAM_STORE_COOKIES = STEAM_STORE_COOKIES


class SteamApiClient:
    """Async Steam client using lazy-imported aiohttp with retries, caching, and proxy support."""

    def __init__(
        self,
        config_getter: Callable[[], dict[str, Any]],
        store: SteamStore | None = None,
    ) -> None:
        self._config_getter = config_getter
        self.store = store
        self._session: Any = None
        self._session_loop_id: int = 0
        self._ssl_cache: tuple[str, ssl.SSLContext | None] = ("", None)
        self._game_name_cache: dict[str, tuple[str, str, float]] = {}
        self._cover_cache: dict[str, tuple[str, float]] = {}
        self._ach_schema_cache: dict[str, tuple[dict[str, dict[str, Any]], float]] = {}
        self._no_ach_apps: set[str] = set()
        self.last_api_error: str = ""

    def _cfg(self) -> dict[str, Any]:
        try:
            c = self._config_getter()
            return c if isinstance(c, dict) else {}
        except Exception:
            return {}

    @property
    def api_key(self) -> str:
        return str(self._cfg().get("steam_api_key") or "").strip()

    @property
    def sgdb_api_key(self) -> str:
        return str(self._cfg().get("sgdb_api_key") or "").strip()

    @property
    def itad_api_key(self) -> str:
        return str(self._cfg().get("itad_api_key") or "").strip()

    @property
    def proxy_url(self) -> str | None:
        cfg = self._cfg()
        if not cfg.get("enable_proxy"):
            return None
        url = str(cfg.get("proxy_url") or "").strip()
        return url or None

    @property
    def steam_api_base(self) -> str:
        return (str(self._cfg().get("steam_api_base") or "").strip() or DEFAULT_STEAM_API_BASE).rstrip("/")

    @property
    def steam_store_base(self) -> str:
        return (str(self._cfg().get("steam_store_base") or "").strip() or DEFAULT_STEAM_STORE_BASE).rstrip("/")

    @property
    def sgdb_api_base(self) -> str:
        return (str(self._cfg().get("sgdb_api_base") or "").strip() or DEFAULT_SGDB_API_BASE).rstrip("/")

    @property
    def itad_api_base(self) -> str:
        return (str(self._cfg().get("itad_api_base") or "").strip() or DEFAULT_ITAD_API_BASE).rstrip("/")

    @property
    def retry_times(self) -> int:
        try:
            return max(1, min(10, int(self._cfg().get("retry_times", 3))))
        except (TypeError, ValueError):
            return 3

    def _get_ssl_context(self) -> ssl.SSLContext | None:
        raw = str(self._cfg().get("ssl_ca_file") or "").strip()
        if not raw:
            self._ssl_cache = ("", None)
            return None
        if "\x00" in raw or ".." in Path(raw).parts:
            return None
        resolved = os.path.abspath(os.path.expanduser(raw))
        if Path(resolved).suffix.lower() not in _ALLOWED_CA_EXTS or not os.path.isfile(resolved):
            return None
        if resolved == self._ssl_cache[0]:
            return self._ssl_cache[1]
        try:
            ctx = ssl.create_default_context(cafile=resolved)
            self._ssl_cache = (resolved, ctx)
            return ctx
        except Exception:
            return None

    @staticmethod
    async def _close_session_obj(sess: Any) -> None:
        if sess is None or getattr(sess, "closed", True):
            return
        try:
            await sess.close()
        except Exception:
            connector = getattr(sess, "_connector", None)
            if connector is not None and not getattr(connector, "closed", True):
                try:
                    res = connector.close()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    pass
            try:
                sess._connector = None
            except Exception:
                pass

    async def _get_session(self) -> Any:
        import aiohttp

        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        if self._session is not None and not self._session.closed:
            if self._session_loop_id == loop_id:
                return self._session
            old_sess = self._session
            self._session = None
            self._session_loop_id = 0
            await self._close_session_obj(old_sess)
        connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300)
        self._session = aiohttp.ClientSession(connector=connector)
        self._session_loop_id = loop_id
        return self._session

    async def aclose(self) -> None:
        sess, self._session, self._session_loop_id = self._session, None, 0
        await self._close_session_obj(sess)

    def close_sync(self) -> None:
        """Best-effort synchronous cleanup of any live aiohttp session."""
        sess, self._session, self._session_loop_id = self._session, None, 0
        if sess is None or getattr(sess, "closed", True):
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and not running_loop.is_closed():
            try:
                running_loop.create_task(self._close_session_obj(sess))
                return
            except Exception:
                pass
        try:
            asyncio.run(self._close_session_obj(sess))
        except Exception:
            connector = getattr(sess, "_connector", None)
            if connector is not None and not getattr(connector, "closed", True):
                try:
                    close_now = getattr(connector, "_close_immediately", None)
                    if callable(close_now):
                        close_now()
                except Exception:
                    pass
            try:
                sess._connector = None
            except Exception:
                pass

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, Any]:
        import aiohttp

        sess = await self._get_session()
        ssl_ctx = self._get_ssl_context()
        req_kwargs: dict[str, Any] = {
            "params": params,
            "headers": headers,
            "cookies": cookies,
            "timeout": aiohttp.ClientTimeout(total=timeout),
            "proxy": self.proxy_url,
            "ssl": ssl_ctx if ssl_ctx is not None else True,
        }
        async with sess.get(url, **req_kwargs) as resp:
            status = int(resp.status)
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = None
            return status, data

    def clear_caches(self) -> dict[str, int]:
        counts = {
            "game_names": len(self._game_name_cache),
            "covers": len(self._cover_cache),
            "achievement_schemas": len(self._ach_schema_cache),
            "no_achievement_apps": len(self._no_ach_apps),
        }
        self._game_name_cache.clear()
        self._cover_cache.clear()
        self._ach_schema_cache.clear()
        self._no_ach_apps.clear()
        if self.store is not None:
            counts["db_game_cache"] = self.store.clear_game_cache()
        return counts

    # ------------------------------------------------------------------
    # SteamID resolution (SteamID64 / URL / Vanity / SteamID2/3 / FriendCode)
    # ------------------------------------------------------------------

    _decode_steam_invite_code = staticmethod(decode_steam_invite_code)
    _parse_player = staticmethod(parse_player_summary)

    async def resolve_steam_input(self, raw: str) -> str | None:
        sid, vanity = parse_steam_input_local(raw)
        if sid:
            return sid
        if vanity:
            return await self.resolve_vanity_url(vanity)
        return None

    async def resolve_vanity_url(self, vanity: str) -> str | None:
        key = self.api_key
        clean = str(vanity or "").strip()
        if not key or not clean:
            return None
        url = f"{self.steam_api_base}/ISteamUser/ResolveVanityURL/v1/"
        try:
            status, data = await self._get_json(url, params={"key": key, "vanityurl": clean}, timeout=12.0)
            if status == 200 and isinstance(data, dict):
                resp = data.get("response") or {}
                if resp.get("success") == 1:
                    sid = str(resp.get("steamid") or "").strip()
                    if sid.isdigit() and len(sid) == 17:
                        return sid
        except Exception as exc:
            logger.warning("ResolveVanityURL failed (%s): %s", clean, exc)
        return None

    # ------------------------------------------------------------------
    # Player Summaries (batched <= 100, failure-freezing semantics)
    # ------------------------------------------------------------------

    async def get_player_summaries(self, steam_ids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        """Batch fetch summaries in chunks of 100. Returns ``(statuses, failed_sids)``."""
        deduped = list(dict.fromkeys(str(s).strip() for s in steam_ids if str(s).strip()))
        if not deduped:
            return {}, set()
        key = self.api_key
        if not key:
            self.last_api_error = "未配置 Steam Web API Key"
            return {}, set(deduped)
        self.last_api_error = ""

        statuses: dict[str, PlayerStatus] = {}
        failed: set[str] = set()
        url = f"{self.steam_api_base}/ISteamUser/GetPlayerSummaries/v2/"
        retries = self.retry_times

        for idx in range(0, len(deduped), 100):
            batch = deduped[idx : idx + 100]
            batch_set = set(batch)
            ok = False
            delay = 0.8
            for attempt in range(retries):
                try:
                    status, data = await self._get_json(
                        url,
                        params={"key": key, "steamids": ",".join(batch)},
                        timeout=15.0,
                    )
                    if status in (401, 403):
                        self.last_api_error = f"Steam Web API Key 无效或无权限（HTTP {status}）"
                        logger.warning("GetPlayerSummaries unauthorized (HTTP %d); skipping retries.", status)
                        break
                    if status != 200 or not isinstance(data, dict):
                        raise RuntimeError(f"HTTP {status}")
                    players = (data.get("response") or {}).get("players")
                    if not isinstance(players, list):
                        raise ValueError("Malformed players payload")
                    seen: set[str] = set()
                    for p in players:
                        if isinstance(p, dict):
                            ps = self._parse_player(p)
                            if ps.steam_id in batch_set:
                                statuses[ps.steam_id] = ps
                                seen.add(ps.steam_id)
                    failed.update(batch_set - seen)
                    ok = True
                    break
                except Exception as exc:
                    self.last_api_error = "Steam 状态查询失败"
                    logger.warning("GetPlayerSummaries batch failed (%d/%d): %s", attempt + 1, retries, type(exc).__name__)
                    if attempt < retries - 1:
                        await asyncio.sleep(delay)
                        delay *= 2.0
            if not ok:
                failed.update(batch_set)
                if "无效或无权限" in self.last_api_error:
                    failed.update(deduped[idx + 100 :])
                    break
        return statuses, failed

    # ------------------------------------------------------------------
    # Recently Played & Owned Games
    # ------------------------------------------------------------------

    async def get_recently_played_games(self, steam_id: str, count: int = 5) -> list[dict[str, Any]]:
        key = self.api_key
        if not key or not steam_id.strip():
            return []
        url = f"{self.steam_api_base}/IPlayerService/GetRecentlyPlayedGames/v1/"
        try:
            status, data = await self._get_json(
                url, params={"key": key, "steamid": steam_id.strip(), "count": max(1, min(count, 20))}, timeout=12.0
            )
            if status == 200 and isinstance(data, dict):
                games = (data.get("response") or {}).get("games")
                if isinstance(games, list):
                    return [g for g in games if isinstance(g, dict)]
        except Exception as exc:
            logger.debug("GetRecentlyPlayedGames failed (%s): %s", steam_id, exc)
        return []

    async def get_owned_games(self, steam_id: str) -> tuple[int | None, list[dict[str, Any]]]:
        key = self.api_key
        if not key or not steam_id.strip():
            return None, []
        url = f"{self.steam_api_base}/IPlayerService/GetOwnedGames/v1/"
        try:
            status, data = await self._get_json(
                url,
                params={
                    "key": key,
                    "steamid": steam_id.strip(),
                    "include_appinfo": 1,
                    "include_played_free_games": 1,
                },
                timeout=15.0,
            )
            if status == 200 and isinstance(data, dict):
                resp = data.get("response") or {}
                if isinstance(resp, dict) and resp:
                    games = resp.get("games") if isinstance(resp.get("games"), list) else []
                    cnt = resp.get("game_count")
                    return (int(cnt) if cnt is not None else len(games)), games
        except Exception as exc:
            logger.debug("GetOwnedGames failed (%s): %s", steam_id, exc)
        return None, []

    # ------------------------------------------------------------------
    # Achievements & Schema
    # ------------------------------------------------------------------

    def is_no_achievement_app(self, appid: str) -> bool:
        return str(appid or "").strip() in self._no_ach_apps

    async def get_player_achievements(self, steam_id: str, appid: str) -> set[str] | None:
        sid, gid, key = str(steam_id).strip(), str(appid).strip(), self.api_key
        if not sid or not gid.isdigit() or not key or gid in self._no_ach_apps:
            return None
        url = f"{self.steam_api_base}/ISteamUserStats/GetPlayerAchievements/v1/"
        try:
            status, data = await self._get_json(
                url, params={"key": key, "steamid": sid, "appid": gid, "l": "schinese"}, timeout=12.0
            )
            if status in (200, 400) and isinstance(data, dict):
                stats = data.get("playerstats") or {}
                if status == 200 and stats.get("success"):
                    achs = stats.get("achievements") or []
                    return {str(a["apiname"]) for a in achs if isinstance(a, dict) and a.get("apiname") and int(a.get("achieved") or 0) == 1}
                if "no stats" in str(stats.get("error") or "").lower():
                    self._no_ach_apps.add(gid)
        except Exception as exc:
            logger.debug("GetPlayerAchievements failed (%s/%s): %s", sid, gid, exc)
        return None

    async def get_achievement_schema(self, appid: str, lang: str = "schinese") -> dict[str, dict[str, Any]]:
        gid, key = str(appid).strip(), self.api_key
        if not gid.isdigit() or not key or gid in self._no_ach_apps:
            return {}
        now = time.time()
        cached = self._ach_schema_cache.get(gid)
        if cached and (now - cached[1]) < 86400.0:
            return cached[0]

        percents: dict[str, float | None] = {}
        try:
            st, pct_data = await self._get_json(
                f"{self.steam_api_base}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/",
                params={"gameid": gid},
                timeout=10.0,
            )
            if st == 200 and isinstance(pct_data, dict):
                for item in (pct_data.get("achievementpercentages") or {}).get("achievements") or ():
                    if isinstance(item, dict) and item.get("name"):
                        try:
                            percents[str(item["name"])] = float(item["percent"])
                        except (TypeError, ValueError):
                            percents[str(item["name"])] = None
        except Exception:
            pass

        result: dict[str, dict[str, Any]] = {}
        try:
            st, data = await self._get_json(
                f"{self.steam_api_base}/ISteamUserStats/GetSchemaForGame/v2/",
                params={"appid": gid, "key": key, "l": lang or "schinese"},
                timeout=12.0,
            )
            if st == 200 and isinstance(data, dict):
                achs = ((data.get("game") or {}).get("availableGameStats") or {}).get("achievements") or []
                for a in achs:
                    if not isinstance(a, dict) or not a.get("name"):
                        continue
                    api_name = str(a["name"])
                    icon_raw = str(a.get("icon") or "").strip()
                    icon_url = (
                        icon_raw
                        if icon_raw.startswith(("http://", "https://"))
                        else (f"{STEAM_ACHIEVEMENT_ICON_BASE}/{gid}/{quote(icon_raw, safe='')}.jpg" if icon_raw else "")
                    )
                    result[api_name] = {
                        "apiname": api_name,
                        "display_name": str(a.get("displayName") or api_name),
                        "description": str(a.get("description") or ""),
                        "icon": icon_url,
                        "global_percent": percents.get(api_name),
                    }
        except Exception as exc:
            logger.debug("GetSchemaForGame failed (%s): %s", gid, exc)

        if result:
            if len(self._ach_schema_cache) >= 64:
                self._ach_schema_cache.pop(next(iter(self._ach_schema_cache)), None)
            self._ach_schema_cache[gid] = (result, now)
        return result

    # ------------------------------------------------------------------
    # Localized Game Names, Covers (Steam Store + optional SGDB/ITAD)
    # ------------------------------------------------------------------

    @staticmethod
    def default_cover_url(appid: str) -> str:
        gid = str(appid or "").strip()
        return f"{STEAM_CDN_APP_ASSETS}/{gid}/header.jpg" if gid else ""

    @property
    def _cover_ttl_seconds(self) -> float | None:
        raw = self._cfg().get("cache_cover_hours", 168)
        try:
            hours = int(raw if raw is not None else 168)
        except (TypeError, ValueError):
            hours = 168
        return None if hours <= 0 else float(hours) * 3600.0

    async def get_game_name(self, appid: str, fallback: str = "") -> str:
        """Resolve localized Chinese game name with memory cache -> SQLite cache -> Steam Store API."""
        gid = str(appid or "").strip()
        fb = str(fallback or "").strip() or (f"App {gid}" if gid else "未知游戏")
        if not gid:
            return fb
        now = time.time()
        ttl = self._cover_ttl_seconds
        cached = self._game_name_cache.get(gid)
        if cached and (ttl is None or (now - cached[2]) < ttl):
            return cached[0] or fb

        stale_zh = ""
        if self.store is not None:
            row = await asyncio.to_thread(self.store.get_game_cache, gid)
            if row and (row.get("name_zh") or row.get("name_en")):
                zh = str(row.get("name_zh") or row.get("name_en") or fb).strip()
                en = str(row.get("name_en") or zh).strip()
                updated_at = float(row.get("updated_at") or 0.0)
                if ttl is None or (updated_at > 0.0 and (now - updated_at) < ttl):
                    self._game_name_cache[gid] = (zh, en, updated_at if updated_at > 0.0 else now)
                    return zh
                stale_zh = zh

        if not gid.isdigit():
            return stale_zh or fb

        name_zh, name_en, header_url = "", "", ""
        cc = str(self._cfg().get("price_region") or "CN").strip().lower() or "cn"
        try:
            st, payload = await self._get_json(
                f"{self.steam_store_base}/api/appdetails",
                params={"appids": gid, "l": "schinese", "cc": cc},
                cookies=_STEAM_STORE_COOKIES,
                timeout=10.0,
            )
            item = payload.get(gid) if st == 200 and isinstance(payload, dict) else None
            if isinstance(item, dict) and item.get("success") and isinstance(item.get("data"), dict):
                name_zh = str(item["data"].get("name") or "").strip()
                header_url = str(item["data"].get("header_image") or "").strip()
        except Exception as exc:
            logger.debug("Steam Store appdetails failed (%s): %s", gid, exc)

        if name_zh:
            final_en = name_en or fallback or name_zh
            if len(self._game_name_cache) >= 512:
                self._game_name_cache.pop(next(iter(self._game_name_cache)), None)
            self._game_name_cache[gid] = (name_zh, final_en, now)
            if self.store is not None:
                await asyncio.to_thread(
                    self.store.upsert_game_cache, gid, name_zh, final_en, header_url or self.default_cover_url(gid)
                )
            return name_zh
        return stale_zh or fb

    async def get_cover_url(self, appid: str) -> str:
        gid = str(appid or "").strip()
        if not gid:
            return ""
        now = time.time()
        ttl = self._cover_ttl_seconds
        if gid in self._cover_cache and (ttl is None or (now - self._cover_cache[gid][1]) < ttl):
            return self._cover_cache[gid][0]
        sgdb_key = self.sgdb_api_key
        if sgdb_key and gid.isdigit():
            try:
                st, payload = await self._get_json(
                    f"{self.sgdb_api_base}/grids/steam/{gid}",
                    params={"dimensions": "460x215,920x430"},
                    headers={"Authorization": f"Bearer {sgdb_key}"},
                    timeout=8.0,
                )
                items = payload.get("data") if st == 200 and isinstance(payload, dict) else None
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    sgdb_url = str(items[0].get("url") or items[0].get("thumb") or "").strip()
                    if sgdb_url:
                        self._cover_cache[gid] = (sgdb_url, now)
                        return sgdb_url
            except Exception:
                pass
        url = self.default_cover_url(gid)
        self._cover_cache[gid] = (url, now)
        return url

    async def itad_lookup_appid(self, appid: str) -> dict[str, Any] | None:
        key, gid = self.itad_api_key, str(appid or "").strip()
        if not key or not gid:
            return None
        try:
            st, payload = await self._get_json(
                f"{self.itad_api_base}/games/lookup/v1",
                params={"appid": gid, "key": key},
                timeout=10.0,
            )
            game = payload.get("game") if st == 200 and isinstance(payload, dict) else None
            if isinstance(game, dict) and game.get("id"):
                return {"id": str(game["id"]), "title": str(game.get("title") or ""), "appid": gid}
        except Exception:
            pass
        return None
