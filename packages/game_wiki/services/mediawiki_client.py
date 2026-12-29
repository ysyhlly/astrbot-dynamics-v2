"""Async MediaWiki API client with per-domain rate limiting (Liquipedia-compliant) and gzip."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from ..defaults import FOREGROUND_MAX_WAIT_SEC, USER_AGENT, WikiSourceSpec, validate_public_http_url
from .html_cleaner import clean_snippet, format_toc, html_to_markdown
from .search_results import SearchHits
from .sections import Toc, match_section, missing_section


class WikiRateLimitDeferred(Exception):
    """Raised when a domain rate-limit wait exceeds the foreground call cap."""

    def __init__(self, host: str, wait_sec: float) -> None:
        self.host = host
        self.wait_sec = float(wait_sec)
        super().__init__(f"{host} 频控冷却中（还需约 {self.wait_sec:.1f}s）")


class DomainRateLimiter:
    """Simple per-domain async rate limiter respecting general and heavy-parse intervals."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_req: dict[str, float] = {}
        self._last_parse: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}

    def defer(self, api_url: str, wait_sec: float) -> None:
        """Remember a server-requested pause across search, OpenSearch and parse calls."""
        host = urlparse(api_url).netloc.lower() or api_url
        self._cooldown_until[host] = max(self._cooldown_until.get(host, 0.0), time.monotonic() + wait_sec)

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def acquire(
        self,
        api_url: str,
        *,
        min_interval: float,
        parse_interval: float = 0.0,
        is_parse: bool = False,
        max_wait_sec: float | None = FOREGROUND_MAX_WAIT_SEC,
    ) -> None:
        host = urlparse(api_url).netloc.lower() or api_url
        deadline = None if max_wait_sec is None else time.monotonic() + max_wait_sec
        lock = self._lock_for(host)
        if deadline is None or (max_wait_sec == 0 and not lock.locked()):
            await lock.acquire()
        else:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=deadline - time.monotonic())
            except asyncio.TimeoutError as exc:
                raise WikiRateLimitDeferred(host, max(0.1, min_interval)) from exc
        try:
            now = time.monotonic()
            cooldown = self._cooldown_until.get(host, 0.0) - now
            if cooldown > 0:
                raise WikiRateLimitDeferred(host, cooldown)
            wait_sec = 0.0
            if min_interval > 0 and host in self._last_req:
                wait_sec = max(wait_sec, (self._last_req[host] + min_interval) - now)
            if is_parse and parse_interval > 0 and host in self._last_parse:
                wait_sec = max(wait_sec, (self._last_parse[host] + parse_interval) - now)
            if deadline is not None and wait_sec > max(0.0, deadline - now):
                raise WikiRateLimitDeferred(host, wait_sec)
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)
            ts = time.monotonic()
            if deadline is not None and max_wait_sec and ts > deadline:
                raise WikiRateLimitDeferred(host, max(0.1, min_interval))
            cooldown = self._cooldown_until.get(host, 0.0) - ts
            if cooldown > 0:
                raise WikiRateLimitDeferred(host, cooldown)
            self._last_req[host] = ts
            if is_parse:
                self._last_parse[host] = ts
        finally:
            lock.release()


class MediaWikiClient:
    """Async client for querying MediaWiki-powered game wikis (BWIKI, PRTS, wiki.gg, Miraheze, Fandom, Liquipedia)."""

    def __init__(self, proxy_getter: Callable[[], str], *, foreground_max_wait_sec: float = FOREGROUND_MAX_WAIT_SEC) -> None:
        self._proxy_getter = proxy_getter
        self._foreground_max_wait_sec = float(foreground_max_wait_sec)
        self._limiter = DomainRateLimiter()
        self._pending_tocs: dict[tuple[WikiSourceSpec, str], tuple[float, Toc]] = {}
        self._client: httpx.AsyncClient | None = None
        self._client_proxy: str = ""

    @staticmethod
    async def _validate_request_url(request: httpx.Request) -> None:
        validate_public_http_url(str(request.url))

    async def _ensure_client(self) -> httpx.AsyncClient:
        proxy = str(self._proxy_getter() or "").strip()
        if self._client is not None and not self._client.is_closed and self._client_proxy == proxy:
            return self._client
        old_client, self._client = self._client, None
        if old_client is not None and not old_client.is_closed:
            try:
                await old_client.aclose()
            except Exception:
                pass
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(18.0, connect=8.0),
            "follow_redirects": True,
            "event_hooks": {"request": [self._validate_request_url]},
            "headers": {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate",
            },
        }
        if proxy:
            kwargs["proxy"] = proxy
        self._client = httpx.AsyncClient(**kwargs)
        self._client_proxy = proxy
        return self._client

    async def aclose(self) -> None:
        self._pending_tocs.clear()
        client, self._client = self._client, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _request_json(
        self,
        source: WikiSourceSpec,
        params: dict[str, Any],
        *,
        is_parse: bool = False,
        max_wait_sec: float | None = None,
    ) -> Any:
        safe_url = validate_public_http_url(source.api_url)
        eff_max_wait = self._foreground_max_wait_sec if max_wait_sec is None else max_wait_sec
        await self._limiter.acquire(
            safe_url,
            min_interval=source.min_interval_sec,
            parse_interval=source.parse_interval_sec,
            is_parse=is_parse,
            max_wait_sec=eff_max_wait,
        )
        client = await self._ensure_client()
        full_params = {"format": "json", "formatversion": "2", **params}
        resp = await client.get(safe_url, params=full_params)
        host = urlparse(safe_url).netloc.lower()
        retry_after = resp.headers.get("Retry-After", "")
        if resp.status_code == 429 or (resp.status_code == 567 and host == "wiki.biligame.com") or (
            resp.status_code == 503 and retry_after
        ):
            delay = int(retry_after) if retry_after.isdecimal() and len(retry_after) < 9 else 60
            self._limiter.defer(safe_url, max(1, delay))
            raise WikiRateLimitDeferred(host, max(1, delay))
        if resp.is_error:
            raise ValueError(f"MediaWiki HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, (dict, list)):
            raise ValueError("MediaWiki API returned non-JSON container payload.")
        return data

    @staticmethod
    def build_page_url(source: WikiSourceSpec, title: str) -> str:
        safe = quote(str(title or "").replace(" ", "_"), safe="/:@!$&'()*+,;=-._~")
        base = source.page_base.rstrip("/") + "/"
        return f"{base}{safe}"

    async def search(self, source: WikiSourceSpec, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        term = str(query or "").strip()
        if not term:
            return []
        cap = max(1, min(int(limit or 8), 20))

        hits: list[dict[str, Any]] = []
        seen_titles: set[str] = set()
        data = await self._request_json(
            source,
            {
                "action": "query",
                "list": "search",
                "srsearch": term,
                "srlimit": cap,
                "srprop": "snippet|titlesnippet|size|timestamp",
            },
        )
        result = data.get("query") if isinstance(data, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("search"), list):
            error = data.get("error") if isinstance(data, dict) else None
            code = error.get("code") if isinstance(error, dict) else "invalid_response"
            raise ValueError(f"MediaWiki 检索失败（{code}）")
        raw_list = result["search"]
        for item in raw_list:
            if not isinstance(item, dict) or not item.get("title"):
                continue
            title = str(item["title"])
            seen_titles.add(title)
            hits.append(
                {
                    "title": title,
                    "source_id": source.source_id,
                    "source_label": source.label,
                    "lang": source.lang,
                    "is_esports": source.is_esports,
                    "snippet": clean_snippet(str(item.get("snippet") or "")),
                    "url": self.build_page_url(source, title),
                }
            )

        # Also query opensearch when exact match wasn't ranked #1 or fulltext missed (e.g. 1-char CJK on BWIKI, PRTS exact operator name)
        has_exact = bool(hits and hits[0]["title"].lower() == term.lower())
        warning = ""
        if not has_exact and not source.is_esports:
            try:
                os_data = await self._request_json(
                    source,
                    {"action": "opensearch", "search": term, "limit": min(5, cap), "redirects": "resolve"},
                )
                if not isinstance(os_data, list) or len(os_data) < 2 or not isinstance(os_data[1], list):
                    raise ValueError("OpenSearch 响应缺少标题列表。")
                descs = os_data[2] if len(os_data) >= 3 and isinstance(os_data[2], list) else []
                urls = os_data[3] if len(os_data) >= 4 and isinstance(os_data[3], list) else []
                prefix_hits: list[dict[str, Any]] = []
                for idx, title in enumerate(os_data[1]):
                    if not isinstance(title, str) or not title.strip():
                        raise ValueError("OpenSearch 响应包含无效标题。")
                    t = title.strip()
                    if t in seen_titles:
                        continue
                    seen_titles.add(t)
                    prefix_hits.append(
                        {
                            "title": t,
                            "source_id": source.source_id,
                            "source_label": source.label,
                            "lang": source.lang,
                            "is_esports": source.is_esports,
                            "snippet": str(descs[idx]) if idx < len(descs) else "",
                            "url": str(urls[idx]) if idx < len(urls) and urls[idx] else self.build_page_url(source, t),
                        }
                    )
                hits = [*prefix_hits, *hits]
            except Exception as exc:
                if not hits:
                    if isinstance(exc, WikiRateLimitDeferred):
                        raise
                    raise ValueError(f"OpenSearch 补查失败（{type(exc).__name__}）") from exc
                warning = f"{source.label} OpenSearch 补查失败，仅返回主搜索结果。"

        # Promote exact title match to #1
        hits.sort(key=lambda h: (0 if str(h.get("title") or "").lower() == term.lower() else 1))
        return SearchHits(hits[:cap], warning=warning)

    async def get_sections(self, source: WikiSourceSpec, title: str) -> tuple[str, list[dict[str, str]]]:
        data = await self._request_json(
            source,
            {"action": "parse", "page": title, "prop": "sections|displaytitle", "redirects": "1"},
            is_parse=True,
        )
        if "error" in data:
            error = data["error"] or {}
            if error.get("code") == "missingtitle":
                raise KeyError(str(error.get("info") or "Page not found"))
            raise ValueError(f"MediaWiki 目录读取失败（{error.get('code', 'unknown')}）")
        parsed = data.get("parse")
        if not isinstance(parsed, dict):
            raise ValueError("MediaWiki 目录响应缺少 parse 字段。")
        canonical = str(parsed.get("title") or title)
        toc = format_toc(parsed.get("sections") or [])
        return canonical, toc

    async def get_page(
        self,
        source: WikiSourceSpec,
        title: str,
        *,
        section: str = "",
        max_chars: int = 6000,
    ) -> dict[str, Any]:
        sec_req = str(section or "").strip()
        sec_index = ""
        toc_preloaded: Toc = []
        toc_key = (source, title)
        entry: dict[str, str] = {}
        if sec_req:
            if sec_req.isdigit():
                sec_index = sec_req
            else:
                pending = self._pending_tocs.get(toc_key)
                if pending and pending[0] > time.monotonic():
                    toc_preloaded = pending[1]
                else:
                    try:
                        _, toc_preloaded = await self.get_sections(source, title)
                    except KeyError as exc:
                        return {"ok": False, "error": str(exc), "not_found": True}
                entry, failure = match_section(title, sec_req, toc_preloaded)
                if failure:
                    return failure
                sec_index = entry["index"]

        params: dict[str, Any] = {
            "action": "parse",
            "page": title,
            "prop": "text|sections|displaytitle|revid|categories",
            "redirects": "1",
            "disableeditsection": "1",
            "disabletoc": "1",
        }
        if sec_index:
            params["section"] = sec_index

        try:
            data = await self._request_json(source, params, is_parse=True)
        except WikiRateLimitDeferred as exc:
            # Both requests are heavy parses. Resume with the section number after
            # cooldown, without lengthening the foreground wait or bypassing the limiter.
            if toc_preloaded:
                if len(self._pending_tocs) >= 64 and toc_key not in self._pending_tocs:
                    self._pending_tocs.pop(next(iter(self._pending_tocs)))
                self._pending_tocs[toc_key] = (time.monotonic() + exc.wait_sec + 90, toc_preloaded)
            raise
        if not sec_req.isdigit():
            self._pending_tocs.pop(toc_key, None)
        if "error" in data:
            error = data["error"] or {}
            if error.get("code") == "nosuchsection":
                return missing_section(title, sec_req, toc_preloaded)
            if error.get("code") == "missingtitle":
                return {"ok": False, "error": str(error.get("info") or "页面不存在"), "not_found": True}
            if error.get("code") == "invalidtitle":
                return {"ok": False, "error": f"页面标题「{title}」无效。", "invalid_title": True}
            raise ValueError(f"MediaWiki 正文读取失败（{error.get('code', 'unknown')}）")

        parsed = data.get("parse")
        if not isinstance(parsed, dict) or "text" not in parsed:
            raise ValueError("MediaWiki 正文响应缺少 parse.text 字段。")
        canonical = str(parsed.get("title") or title)
        raw_html = parsed.get("text")
        if isinstance(raw_html, dict):
            raw_html = raw_html.get("*") or ""
        content_md, truncated = html_to_markdown(str(raw_html or ""), max_chars=max_chars, source_id=source.source_id)
        toc = toc_preloaded or format_toc(parsed.get("sections") or [])
        cats = [
            str(c.get("category") or c.get("*") or "").replace("_", " ")
            for c in (parsed.get("categories") or [])
            if isinstance(c, dict) and not c.get("hidden")
        ][:10]

        return {
            "ok": True,
            "source_id": source.source_id,
            "source_label": source.label,
            "lang": source.lang,
            "title": canonical,
            "section": sec_req or "",
            **({"section_title": entry["title"]} if entry else {}),
            "revid": parsed.get("revid"),
            "url": self.build_page_url(source, canonical),
            "categories": cats,
            "toc": toc,
            "content_markdown": content_md,
            "truncated": truncated,
        }
