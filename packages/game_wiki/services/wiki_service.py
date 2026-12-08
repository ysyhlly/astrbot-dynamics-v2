"""Unified Game Wiki orchestrator with alias routing, language/esports fallback, and SQLite TTL cache."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from ..defaults import DEFAULT_GAMES, ESPORTS_KEYWORDS, GameWikiSpec, WikiSourceSpec, parse_custom_games
from ..store import WikiCacheStore
from .mediawiki_client import MediaWikiClient, WikiRateLimitDeferred
from .spire_codex_client import SpireCodexClient


class GameWikiService:
    """Routes queries across 10 built-in games (+ custom MediaWiki sites) with SQLite TTL caching."""

    def __init__(
        self,
        cache: WikiCacheStore,
        config_getter: Callable[[], dict[str, Any]],
        *,
        mediawiki: MediaWikiClient | None = None,
        spire_codex: SpireCodexClient | None = None,
    ) -> None:
        self.cache = cache
        self._config_getter = config_getter
        self.mediawiki = mediawiki or MediaWikiClient(lambda: str(self._cfg().get("proxy_url") or ""))
        self.spire_codex = spire_codex or SpireCodexClient(
            cache,
            lambda: str(self._cfg().get("proxy_url") or ""),
            lambda: float(self._cfg().get("codex_cache_ttl_hours", 12)) * 3600.0,
        )

    def _cfg(self) -> dict[str, Any]:
        try:
            cfg = self._config_getter()
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def all_games(self) -> list[GameWikiSpec]:
        games: dict[str, GameWikiSpec] = {g.game_id: g for g in DEFAULT_GAMES}
        for custom in parse_custom_games(str(self._cfg().get("custom_wikis_json") or "[]")):
            games[custom.game_id] = custom
        return list(games.values())

    def resolve_game(self, game: str) -> GameWikiSpec | None:
        raw = str(game or "").strip().lower()
        if not raw:
            return None
        games = self.all_games()
        for g in games:
            if raw == g.game_id.lower() or raw == g.name.lower() or raw in (a.lower() for a in g.aliases):
                return g
        for g in games:
            if raw in g.name.lower() or any(raw in a.lower() for a in g.aliases):
                return g
        return None

    def _find_source(self, game_spec: GameWikiSpec, source_id: str) -> WikiSourceSpec | None:
        sid = str(source_id or "").strip().lower()
        if not sid:
            return None
        for src in game_spec.sources:
            if src.source_id.lower() == sid:
                return src
        return None

    def _select_sources(
        self,
        game_spec: GameWikiSpec,
        *,
        query: str = "",
        lang: str = "auto",
        include_esports: bool = False,
        source_id: str = "",
    ) -> list[WikiSourceSpec]:
        if source_id:
            hit = self._find_source(game_spec, source_id)
            return [hit] if hit else []

        cfg = self._cfg()
        allow_esports = bool(cfg.get("enable_esports_liquipedia", True))
        allow_en_fallback = bool(cfg.get("enable_english_fallback", True))

        qlow = str(query or "").lower()
        want_esports = allow_esports and (include_esports or any(kw in qlow for kw in ESPORTS_KEYWORDS))
        lang_mode = str(lang or "auto").strip().lower()

        general = [s for s in game_spec.sources if not s.is_esports]
        esports = [s for s in game_spec.sources if s.is_esports] if want_esports else []

        if lang_mode == "zh":
            ordered = [s for s in general if s.lang in ("zh", "multi")]
        elif lang_mode == "en":
            ordered = [s for s in general if s.lang in ("en", "multi")]
        else:
            zh_first = [s for s in general if s.lang in ("zh", "multi")]
            en_rest = [s for s in general if s.lang == "en"]
            if zh_first and not allow_en_fallback:
                ordered = zh_first
            else:
                ordered = [*zh_first, *en_rest]

        if want_esports and esports:
            # If query looks strongly esports-oriented or explicitly requested, put esports high
            if include_esports:
                ordered = [*esports, *ordered]
            else:
                ordered = [*ordered, *esports]
        return ordered or list(game_spec.sources)

    def list_sources(self) -> dict[str, Any]:
        games_out = []
        for g in self.all_games():
            games_out.append(
                {
                    "game_id": g.game_id,
                    "name": g.name,
                    "aliases": list(g.aliases),
                    "sources": [
                        {
                            "source_id": s.source_id,
                            "label": s.label,
                            "lang": s.lang,
                            "kind": s.kind,
                            "is_esports": s.is_esports,
                            "url": s.page_base,
                        }
                        for s in g.sources
                    ],
                }
            )
        return {
            "ok": True,
            "game_count": len(games_out),
            "games": games_out,
            "cache_stats": self.cache.stats(),
        }

    async def _search_single_source(
        self,
        game_spec: GameWikiSpec,
        source: WikiSourceSpec,
        query: str,
        *,
        limit: int,
        force_refresh: bool,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        if source.kind == "spire_codex":
            try:
                hits = await self.spire_codex.search(source, query, limit=limit, force_refresh=force_refresh)
                return hits, False, ""
            except Exception as exc:
                return [], False, f"{source.label}: {exc}"

        ckey = f"search:{source.source_id}:{query.strip().lower()}:{limit}"
        ttl = float(self._cfg().get("search_cache_ttl_hours", 6)) * 3600.0
        if not force_refresh:
            cached, fresh = await asyncio.to_thread(self.cache.get_json, ckey)
            if fresh and isinstance(cached, list):
                return cached, True, ""

        try:
            hits = await self.mediawiki.search(source, query, limit=limit)
            await asyncio.to_thread(
                self.cache.set_json,
                ckey,
                game_id=game_spec.game_id,
                source_id=source.source_id,
                kind="search",
                payload=hits,
                ttl_seconds=ttl,
            )
            return hits, False, ""
        except WikiRateLimitDeferred as exc:
            stale, _ = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, list):
                return stale, True, f"{source.label} 触发频控（需等待约 {exc.wait_sec:.0f}s），已优先返回本地缓存。"
            return [], False, f"{source.label} 处于频控冷却期（约 {exc.wait_sec:.0f}s 后可重试），已快速返回以避免阻塞对话。"
        except Exception as exc:
            stale, _ = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, list):
                return stale, True, f"{source.label} 网络异常，已返回过期缓存：{exc}"
            return [], False, f"{source.label}: {exc}"

    async def search(
        self,
        game: str,
        query: str,
        *,
        limit: int = 8,
        lang: str = "auto",
        include_esports: bool = False,
        source_id: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        spec = self.resolve_game(game)
        if spec is None:
            supported = "、".join(f"{g.name}[{g.game_id}]" for g in self.all_games())
            return {"ok": False, "error": f"未识别的游戏「{game}」。当前支持：{supported}"}
        term = str(query or "").strip()
        if not term:
            return {"ok": False, "error": "搜索关键词不能为空。"}

        cap = max(1, min(int(limit or 8), 20))
        sources = self._select_sources(spec, query=term, lang=lang, include_esports=include_esports, source_id=source_id)
        if not sources:
            return {"ok": False, "error": f"游戏「{spec.name}」未找到数据源「{source_id}」。"}

        merged_hits: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        errors: list[str] = []
        queried_sources: list[str] = []
        any_cached = False

        for src in sources:
            queried_sources.append(src.source_id)
            hits, from_cache, err = await self._search_single_source(
                spec, src, term, limit=cap, force_refresh=force_refresh
            )
            any_cached = any_cached or from_cache
            if err:
                errors.append(err)
            for h in hits:
                key = (str(h.get("source_id") or src.source_id), str(h.get("title") or "").lower())
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged_hits.append(h)

            # Stop early if primary ZH source already gave strong coverage and esports wasn't explicitly needed
            if (
                not include_esports
                and src.lang in ("zh", "multi")
                and len(merged_hits) >= min(3, cap)
                and not any(s.is_esports for s in sources[sources.index(src) + 1 :] if any(kw in term.lower() for kw in ESPORTS_KEYWORDS))
            ):
                break
            if len(merged_hits) >= cap and not any(s.is_esports for s in sources[sources.index(src) + 1 :]):
                break

        return {
            "ok": True,
            "game_id": spec.game_id,
            "game_name": spec.name,
            "query": term,
            "queried_sources": queried_sources,
            "cached": any_cached,
            "count": len(merged_hits[:cap]),
            "hits": merged_hits[:cap],
            "warnings": errors,
        }

    async def _fetch_page_from_source(
        self,
        game_spec: GameWikiSpec,
        source: WikiSourceSpec,
        title: str,
        *,
        section: str,
        max_chars: int,
        force_refresh: bool,
    ) -> dict[str, Any]:
        if source.kind == "spire_codex":
            res = await self.spire_codex.get_page(source, title, max_chars=max_chars, force_refresh=force_refresh)
            res.setdefault("cached", False)
            return res

        ckey = f"page:{source.source_id}:{title.strip().lower()}:sec={section.strip().lower()}:max={max_chars}"
        ttl = float(self._cfg().get("page_cache_ttl_hours", 24)) * 3600.0
        if not force_refresh:
            cached, fresh = await asyncio.to_thread(self.cache.get_json, ckey)
            if fresh and isinstance(cached, dict) and cached.get("ok"):
                return {**cached, "cached": True}

        try:
            res = await self.mediawiki.get_page(source, title, section=section, max_chars=max_chars)
            if res.get("ok"):
                await asyncio.to_thread(
                    self.cache.set_json,
                    ckey,
                    game_id=game_spec.game_id,
                    source_id=source.source_id,
                    kind="page",
                    payload=res,
                    ttl_seconds=ttl,
                )
                return {**res, "cached": False}
            return res
        except WikiRateLimitDeferred as exc:
            stale, _ = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, dict) and stale.get("ok"):
                return {
                    **stale,
                    "cached": True,
                    "stale": True,
                    "rate_limited": True,
                    "retry_after_sec": round(exc.wait_sec, 1),
                    "warning": f"{source.label} 触发频控（需等待约 {exc.wait_sec:.0f}s），已优先返回本地缓存。",
                }
            return {
                "ok": False,
                "rate_limited": True,
                "retry_after_sec": round(exc.wait_sec, 1),
                "error": f"{source.label} 当前处于频控冷却期（约 {exc.wait_sec:.0f} 秒后可重试），已快速返回以避免阻塞对话。",
            }
        except Exception as exc:
            stale, _ = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, dict) and stale.get("ok"):
                return {**stale, "cached": True, "warning": f"实时拉取失败，已回退本地缓存：{exc}"}
            return {"ok": False, "error": f"{source.label} 读取失败：{exc}"}

    async def get_page(
        self,
        game: str,
        title: str,
        *,
        source_id: str = "",
        section: str = "",
        max_chars: int = 0,
        include_esports: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        spec = self.resolve_game(game)
        if spec is None:
            return {"ok": False, "error": f"未识别的游戏「{game}」，请先调用 wiki_list_sources 查看支持列表。"}
        page_title = str(title or "").strip()
        if not page_title:
            return {"ok": False, "error": "条目名称 title 不能为空。"}

        cap = int(max_chars or self._cfg().get("default_max_chars", 6000))
        cap = max(1000, min(cap, 20000))
        sources = self._select_sources(spec, query=page_title, include_esports=include_esports, source_id=source_id)
        if not sources:
            return {"ok": False, "error": f"游戏「{spec.name}」未找到数据源「{source_id}」。"}

        errors: list[str] = []
        rate_limited_wait: float | None = None
        for src in sources:
            res = await self._fetch_page_from_source(
                spec, src, page_title, section=section, max_chars=cap, force_refresh=force_refresh
            )
            if res.get("ok"):
                return {"game_id": spec.game_id, "game_name": spec.name, **res}
            if res.get("toc") and section:
                return {"game_id": spec.game_id, "game_name": spec.name, **res}
            if res.get("rate_limited"):
                wait_val = float(res.get("retry_after_sec") or 0.0)
                rate_limited_wait = wait_val if rate_limited_wait is None else min(rate_limited_wait, wait_val)
            errors.append(f"{src.label}: {res.get('error', '未找到')}")

        # Auto-resolve via search if direct title lookup missed
        if not source_id and not (rate_limited_wait is not None and len(sources) == 1):
            search_res = await self.search(
                spec.game_id, page_title, limit=3, include_esports=include_esports, force_refresh=force_refresh
            )
            hits = search_res.get("hits") or []
            if hits:
                top = hits[0]
                top_src = self._find_source(spec, str(top.get("source_id") or ""))
                if top_src is not None:
                    res = await self._fetch_page_from_source(
                        spec, top_src, str(top["title"]), section=section, max_chars=cap, force_refresh=force_refresh
                    )
                    if res.get("ok"):
                        return {
                            "game_id": spec.game_id,
                            "game_name": spec.name,
                            "resolved_from_query": page_title,
                            **res,
                        }

        if rate_limited_wait is not None:
            return {
                "ok": False,
                "game_id": spec.game_id,
                "game_name": spec.name,
                "rate_limited": True,
                "retry_after_sec": round(rate_limited_wait, 1),
                "error": f"「{spec.name}」对应数据源正处于频控冷却期（约 {rate_limited_wait:.0f} 秒后可重试），已快速返回以避免阻塞回复。",
                "details": errors,
            }
        return {
            "ok": False,
            "game_id": spec.game_id,
            "game_name": spec.name,
            "error": f"未在「{spec.name}」Wiki 找到条目「{page_title}」。",
            "details": errors,
        }

    async def aclose(self) -> None:
        await asyncio.gather(self.mediawiki.aclose(), self.spire_codex.aclose())
