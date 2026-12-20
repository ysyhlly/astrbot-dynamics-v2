"""Unified Game Wiki orchestrator with alias routing, language/esports fallback, and SQLite TTL cache."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

from chat_dynamics.sdk.games import Game, GameCatalog

from ..defaults import DEFAULT_GAMES, ESPORTS_KEYWORDS, TERM_GLOSSARY, GameWikiSpec, WikiSourceSpec, parse_custom_games
from ..store import WikiCacheStore
from .duckov import article_snippet, duckov_terms, english_section, english_title
from .mediawiki_client import MediaWikiClient, WikiRateLimitDeferred
from .query_rewrite import build_query_variants
from .singleflight import Flights, singleflight
from .spire_codex_client import SpireCodexClient


class GameWikiService:
    """Routes queries across built-in games (+ custom MediaWiki sites) with SQLite TTL caching."""

    def __init__(
        self,
        cache: WikiCacheStore,
        config_getter: Callable[[], dict[str, Any]],
        *,
        mediawiki: MediaWikiClient | None = None,
        spire_codex: SpireCodexClient | None = None,
    ) -> None:
        self.cache = cache
        self._flights = Flights()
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

    _registry_key: str | None = None

    def all_games(self) -> list[GameWikiSpec]:
        raw = str(self._cfg().get("custom_wikis_json") or "[]")
        if raw != self._registry_key:
            games = {g.game_id: g for g in DEFAULT_GAMES}
            for custom in parse_custom_games(raw):
                games[custom.game_id] = custom
            self._games = games
            self._catalog = GameCatalog(tuple(Game(g.game_id, g.name, g.aliases, g.steam_appid) for g in games.values()))
            self._registry_key = raw
        return list(self._games.values())

    @property
    def catalog(self) -> GameCatalog:
        self.all_games()
        return self._catalog

    def resolve_game(self, game: str) -> GameWikiSpec | None:
        raw = " ".join(str(game or "").casefold().split()).strip("《》")
        if not raw:
            return None
        games = self.all_games()
        if found := self._catalog.match(raw, raw):
            return self._games[found.game_id]
        if raw.isdigit():
            return None
        # Keep the existing fuzzy lookup for older games. The new title shares generic
        # fragments like "逃离" and "Escape from" with Tarkov, so require its full alias.
        for g in games:
            if g.game_id == "duckov":
                continue
            if raw in g.name.lower() or any(raw in a.lower() for a in g.aliases):
                return g
        return None

    def split_command(self, args: str) -> tuple[str, str]:
        """Match the longest complete game alias so a title can contain spaces too."""
        text = " ".join(args.split())
        folded = text.casefold()
        aliases = (alias for game in self.all_games() for alias in (game.game_id, game.name, game.steam_appid, *game.aliases) if alias)
        for alias in sorted(aliases, key=len, reverse=True):
            if folded == alias.casefold() or folded.startswith(alias.casefold() + " "):
                return alias, text[len(alias):].strip()
        game, _, query = text.partition(" ")
        return game, query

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
                    "steam_appid": g.steam_appid,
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

    async def _cached_title(self, source: WikiSourceSpec, term: str) -> dict[str, Any] | None:
        """Reuse a full article when the search index is missing or temporarily unavailable."""
        cap = max(1000, min(int(self._cfg().get("default_max_chars", 6000)), 20000))
        key = f"page:{source.source_id}:{term.strip().lower()}:sec=:max={cap}"
        page, fresh = await asyncio.to_thread(self.cache.get_page, key)
        if not fresh or not isinstance(page, dict) or not page.get("ok") or not page.get("title"):
            return None
        body = str(page.get("content_markdown") or "")
        snippet = article_snippet(body) if source.source_id == "duckov:bwiki" else ""
        return {
            "title": page["title"], "source_id": source.source_id, "source_label": source.label,
            "lang": source.lang, "is_esports": source.is_esports,
            "url": page.get("url") or MediaWikiClient.build_page_url(source, page["title"]),
            "snippet": snippet or " ".join(body.split())[:180],
        }

    @singleflight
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
                return hits, any(h.get("stale") for h in hits), ""
            except Exception as exc:
                return [], False, f"{source.label}: {exc}"

        ckey = f"search:{source.source_id}:{query.strip().lower()}:{limit}"
        ttl = float(self._cfg().get("search_cache_ttl_hours", 6)) * 3600.0
        if not force_refresh:
            cached, fresh = await asyncio.to_thread(self.cache.get_json, ckey)
            if fresh and isinstance(cached, list) and cached:
                return cached, True, ""
            if fresh or limit == 1 or source.source_id == "duckov:bwiki":
                article = await self._cached_title(source, query)
                if article:
                    return [article], True, ""
            if fresh and cached == []:
                return [], True, ""

        try:
            key_list = source.source_id == "duckov:fandom" and query.casefold() == "key"
            hits = await self.mediawiki.search(source, query, limit=max(8, limit) if key_list else limit)
            if key_list:
                # Fandom has individual key pages but no Keys index. Exclude achievement names.
                hits = [h for h in hits if re.search(r" key(?: [xoz])?$", str(h.get("title") or ""), re.I)][:limit]
            await asyncio.to_thread(
                self.cache.set_json,
                ckey,
                game_id=game_spec.game_id,
                source_id=source.source_id,
                kind="search",
                payload=hits,
                ttl_seconds=ttl if hits else min(ttl, 300.0),
            )
            return hits, False, ""
        except WikiRateLimitDeferred as exc:
            article = await self._cached_title(source, query)
            if article:
                return [article], True, f"{source.label} 暂时限流，已返回缓存中的同名条目。"
            stale, fresh = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, list) and stale:
                return [dict(h, stale=not fresh) for h in stale], True, f"{source.label} 触发频控（需等待约 {exc.wait_sec:.0f}s），已优先返回本地缓存。"
            return [], False, f"{source.label} 处于频控冷却期（约 {exc.wait_sec:.0f}s 后可重试），已快速返回以避免阻塞对话。"
        except Exception as exc:
            article = await self._cached_title(source, query)
            if article:
                return [article], True, f"{source.label} 暂时不可用，已返回缓存中的同名条目。"
            stale, fresh = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, list) and stale:
                return [dict(h, stale=not fresh) for h in stale], True, f"{source.label} 网络异常，已返回本地缓存：{exc}"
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

        max_variants = max(1, min(int(self._cfg().get("max_query_variants", 3) or 3), 5))
        if spec.game_id == "duckov":
            variants = duckov_terms(term, spec.aliases)[:max_variants]
        else:
            variants = build_query_variants(
                term,
                aliases=spec.aliases,
                glossary=TERM_GLOSSARY.get(spec.game_id) or {},
                max_variants=max_variants,
            ) or [term]
        attempted: list[str] = []
        found: dict[str, Any] = {}
        warnings: list[str] = []
        queried: list[str] = []
        for variant in variants:
            attempted.append(variant)
            found = await self._search_sources(
                spec,
                variant,
                cap=cap,
                sources=sources,
                include_esports=include_esports,
                force_refresh=force_refresh,
            )
            warnings.extend(found["warnings"])
            queried.extend(found["queried_sources"])
            if found["hits"] or found["all_sources_failed"]:
                break
        matched = found.pop("matched_query", "") or attempted[-1]
        result: dict[str, Any] = {
            "ok": True,
            "game_id": spec.game_id,
            "game_name": spec.name,
            "query": term,
            "query_variants": attempted,
            "matched_query": matched,
            "rewritten": matched != term,
            **found,
            "warnings": list(dict.fromkeys(warnings)),
            "queried_sources": list(dict.fromkeys(queried)),
        }
        if not result["hits"] and result["warnings"]:
            scope = "" if result["all_sources_failed"] else "部分"
            result.update(ok=False, error=f"「{spec.name}」{scope}百科数据源暂时不可用，请稍后重试。")
        if not result.get("hits"):
            warnings = result.get("warnings") or []
            reason = f"source_error: {str(warnings[0])[:120]}" if warnings else "no_hit"
            try:
                await asyncio.to_thread(
                    self.cache.record_miss,
                    game_id=spec.game_id,
                    query=term,
                    variants=attempted,
                    sources=result.get("queried_sources") or [],
                    reason=reason,
                )
            except Exception:
                pass
        return result

    async def _search_sources(
        self,
        spec: GameWikiSpec,
        term: str,
        *,
        cap: int,
        sources: list[WikiSourceSpec],
        include_esports: bool,
        force_refresh: bool,
    ) -> dict[str, Any]:
        """Query the selected sources once for ``term`` and return deduplicated hits."""
        merged_hits: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        errors: list[str] = []
        queried_sources: list[str] = []
        any_cached = False
        lookups: dict[str, str] = {}
        exact_titles: set[tuple[str, str]] = set()
        for index, src in enumerate(sources):
            queried_sources.append(src.source_id)
            lookup = english_title(term) if src.source_id == "duckov:fandom" else term
            hits, from_cache, err = await self._search_single_source(
                spec, src, lookup, limit=cap, force_refresh=force_refresh
            )
            lookups[src.source_id] = lookup
            any_cached = any_cached or from_cache
            if err:
                errors.append(err)
            for h in hits:
                key = (str(h.get("source_id") or src.source_id), str(h.get("title") or "").lower())
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged_hits.append(h)
                    if key[1] == lookup.lower():
                        exact_titles.add(key)

            # A Chinese body mention of an English name (e.g. Ground Zero) must not
            # consume the last slot before the English title has been checked.
            remaining = sources[index + 1:]
            if any(s.is_esports for s in remaining):
                continue
            if not include_esports and src.lang in ("zh", "multi"):
                if exact_titles:
                    break
                if re.search(r"[a-z]", term, re.I) and term.isascii() and any(s.lang == "en" for s in remaining):
                    continue
                if len(merged_hits) >= min(3, cap):
                    break
            if len(merged_hits) >= cap:
                break

        if exact_titles and not include_esports and not any(s.is_esports for s in sources):
            merged_hits.sort(key=lambda h: (h.get("source_id"), str(h.get("title") or "").lower()) not in exact_titles)
        matched_query = lookups.get(merged_hits[0].get("source_id"), term) if merged_hits else ""
        return {
            "queried_sources": queried_sources,
            "matched_query": matched_query,
            "all_sources_failed": not merged_hits and len(errors) == len(queried_sources),
            "cached": any_cached,
            "stale": any(h.get("stale") for h in merged_hits[:cap]),
            "count": len(merged_hits[:cap]),
            "hits": merged_hits[:cap],
            "warnings": errors,
        }

    @staticmethod
    def _extract_section(markdown: str, section: str) -> str:
        """Extract one complete named section including its subsections from cached Markdown."""
        headings = list(re.finditer(r"^(#{2,6})[ \t]+(.+)$", markdown, re.MULTILINE))
        for i, match in enumerate(headings):
            if match[2].strip().casefold() != section.strip().casefold():
                continue
            end = next((m.start() for m in headings[i + 1:] if len(m[1]) <= len(match[1])), len(markdown))
            if markdown[match.end():end].strip():
                return markdown[match.start():end].strip()
        return ""

    @singleflight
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
            cached, fresh = await asyncio.to_thread(self.cache.get_page, ckey)
            if fresh and isinstance(cached, dict) and cached.get("ok"):
                return {**cached, "cached": True}
            if source.source_id == "duckov:bwiki" and section and not section.isdigit():
                full_key = f"page:{source.source_id}:{title.strip().lower()}:sec=:max=20000"
                full, valid = await asyncio.to_thread(self.cache.get_page, full_key)
                if valid and isinstance(full, dict) and full.get("ok") and not full.get("truncated"):
                    body = self._extract_section(full.get("content_markdown", ""), section)
                    if body:
                        return {**full, "section": section, "content_markdown": body[:max_chars],
                                "truncated": len(body) > max_chars, "cached": True}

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
            stale, fresh = await asyncio.to_thread(self.cache.get_page, ckey, allow_stale=True)
            if isinstance(stale, dict) and stale.get("ok"):
                return {
                    **stale,
                    "cached": True,
                    "stale": not fresh,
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
            stale, fresh = await asyncio.to_thread(self.cache.get_page, ckey, allow_stale=True)
            if isinstance(stale, dict) and stale.get("ok"):
                return {**stale, "cached": True, "stale": not fresh, "warning": f"实时拉取失败，已回退本地缓存：{exc}"}
            return {"ok": False, "source_error": True, "error": f"{source.label} 读取失败：{exc}"}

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
        source_error = False
        preferred = duckov_terms(page_title, spec.aliases)[0] if spec.game_id == "duckov" and not source_id else page_title
        for src in sources:
            lookup = english_title(preferred) if src.source_id == "duckov:fandom" else preferred
            page_section = english_section(section) if src.source_id == "duckov:fandom" else section
            res = await self._fetch_page_from_source(
                spec, src, lookup, section=page_section, max_chars=cap, force_refresh=force_refresh
            )
            if res.get("ok"):
                resolved = {"resolved_from_query": page_title} if lookup != page_title else {}
                return {"game_id": spec.game_id, "game_name": spec.name, **resolved, **res}
            if res.get("toc") and section:
                return {"game_id": spec.game_id, "game_name": spec.name, **res}
            source_error = source_error or bool(res.get("source_error"))
            if res.get("rate_limited"):
                wait_val = float(res.get("retry_after_sec") or 0.0)
                rate_limited_wait = wait_val if rate_limited_wait is None else min(rate_limited_wait, wait_val)
            errors.append(f"{src.label}: {res.get('error', '未找到')}")

        # Auto-resolve via search if direct title lookup missed
        if not source_id and rate_limited_wait is None and not source_error:
            search_res = await self.search(
                spec.game_id, page_title, limit=3, include_esports=include_esports, force_refresh=force_refresh
            )
            if not search_res.get("ok") and search_res.get("warnings"):
                source_error = True
                errors.extend(search_res["warnings"])
            hits = search_res.get("hits") or []
            if hits:
                top = hits[0]
                top_src = self._find_source(spec, str(top.get("source_id") or ""))
                if top_src is not None:
                    page_section = english_section(section) if top_src.source_id == "duckov:fandom" else section
                    res = await self._fetch_page_from_source(
                        spec, top_src, str(top["title"]), section=page_section, max_chars=cap, force_refresh=force_refresh
                    )
                    if res.get("rate_limited"):
                        rate_limited_wait = float(res.get("retry_after_sec") or 0.0)
                    source_error = source_error or bool(res.get("source_error"))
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
        if source_error:
            return {
                "ok": False, "game_id": spec.game_id, "game_name": spec.name,
                "source_error": True, "error": f"「{spec.name}」条目读取失败，数据源暂时不可用，请稍后重试。",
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
        await self._flights.close()
        await asyncio.gather(self.mediawiki.aclose(), self.spire_codex.aclose())
