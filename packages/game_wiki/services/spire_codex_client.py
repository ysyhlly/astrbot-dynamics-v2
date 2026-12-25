"""Structured Spire Codex API adapter for Slay the Spire 2 (Official Simplified Chinese & English)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from typing import Any

import httpx

from ..defaults import USER_AGENT, WikiSourceSpec, validate_public_http_url
from ..store import WikiCacheStore
from ..store.cache_keys import SourceKeys
from .codex_catalog import CATEGORIES, Catalog, CatalogPart
from .codex_catalog import clean_codex_text as _clean_codex_text
from .search_results import SearchHits
from .singleflight import Flights

_REQUEST_CATALOGS: ContextVar[dict[tuple, Catalog] | None] = ContextVar("wiki_request_catalogs", default=None)
_RETRY_SECONDS = 30.0


def catalog_request(method):
    """Keep one snapshot across lookup, fuzzy resolution and rewrites, including force_refresh."""

    @wraps(method)
    async def wrapped(*args, **kwargs):
        if _REQUEST_CATALOGS.get() is not None:
            return await method(*args, **kwargs)
        token = _REQUEST_CATALOGS.set({})
        try:
            return await method(*args, **kwargs)
        finally:
            _REQUEST_CATALOGS.reset(token)

    return wrapped


def _format_entity_markdown(category: str, cat_label: str, item: dict[str, Any], en_item: dict[str, Any] | None = None) -> str:
    name = str(item.get("name") or item.get("id") or "")
    en_name = str(en_item.get("name") or "") if isinstance(en_item, dict) else ""
    header = f"## {name}" + (f" ({en_name})" if en_name and en_name != name else "")
    lines = [header, "", "| 属性 | 数值 |", "| --- | --- |", f"| 分类 | {cat_label} ({category}) |", f"| ID | `{item.get('id', '')}` |"]

    field_labels = (
        ("color", "职业/颜色"),
        ("character", "所属角色"),
        ("type", "类型"),
        ("rarity", "稀有度"),
        ("cost", "费用"),
        ("pool", "池子"),
        ("act", "章节"),
        ("starting_hp", "初始生命"),
        ("starting_gold", "初始金币"),
        ("max_energy", "最大能量"),
        ("min_hp", "最低生命"),
        ("max_hp", "最高生命"),
        ("min_hp_ascension", "进阶最低生命"),
        ("max_hp_ascension", "进阶最高生命"),
    )
    for key, label in field_labels:
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            lines.append(f"| {label} | {val} |")

    if item.get("keywords"):
        kws = ", ".join(str(k) for k in item["keywords"]) if isinstance(item["keywords"], list) else str(item["keywords"])
        lines.append(f"| 关键词 | {kws} |")

    desc = _clean_codex_text(item.get("description") or item.get("flavor") or "")
    if desc:
        lines.extend(["", "### 效果说明", desc])

    if isinstance(item.get("upgrade"), dict) and item["upgrade"]:
        upg_desc = _clean_codex_text(item["upgrade"].get("description") or "")
        upg_parts = [f"{k}: {v}" for k, v in item["upgrade"].items() if k != "description" and v is not None]
        lines.append("")
        lines.append("### 升级变化 (+)")
        if upg_desc:
            lines.append(upg_desc)
        if upg_parts:
            lines.append("- " + " / ".join(upg_parts))

    for list_key, section_title in (("starting_deck", "初始卡组"), ("starting_relics", "初始遗物"), ("moves", "怪物行动/意图"), ("options", "事件选项")):
        val = item.get(list_key)
        if isinstance(val, list) and val:
            lines.append("")
            lines.append(f"### {section_title}")
            for entry in val[:20]:
                if isinstance(entry, dict):
                    etitle = entry.get("name") or entry.get("title") or entry.get("id") or ""
                    edesc = _clean_codex_text(entry.get("description") or entry.get("text") or "")
                    lines.append(f"- **{etitle}**: {edesc}" if etitle and edesc else f"- {etitle or edesc}")
                else:
                    lines.append(f"- {_clean_codex_text(entry)}")

    if item.get("flavor") and item.get("description"):
        lines.extend(["", f"> 风格文本：{_clean_codex_text(item['flavor'])}"])

    return "\n".join(lines).strip()


class SpireCodexClient:
    """Caches and searches Slay the Spire 2 data from spire-codex.com/api (zhs + eng)."""

    def __init__(
        self,
        cache: WikiCacheStore,
        proxy_getter: Callable[[], str],
        ttl_getter: Callable[[], float],
    ) -> None:
        self.cache = cache
        self._proxy_getter = proxy_getter
        self._ttl_getter = ttl_getter
        self._flights = Flights()
        self._retry_at: dict[str, float] = {}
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
            "timeout": httpx.Timeout(20.0, connect=8.0),
            "follow_redirects": True,
            "event_hooks": {"request": [self._validate_request_url]},
            "headers": {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip, deflate"},
        }
        if proxy:
            kwargs["proxy"] = proxy
        self._client = httpx.AsyncClient(**kwargs)
        self._client_proxy = proxy
        return self._client

    async def aclose(self) -> None:
        await self._flights.close()
        self._retry_at.clear()
        client, self._client = self._client, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _fetch_category(
        self, source: WikiSourceSpec, category: str, lang: str, *, force_refresh: bool = False
    ) -> CatalogPart:
        game_id = source.game_id or "slay_the_spire_2"
        key = SourceKeys(game_id, source).codex(lang, category)
        if not force_refresh:
            cached, fresh = await asyncio.to_thread(self.cache.get_json, key, allow_stale=True)
            if fresh and isinstance(cached, list):
                return CatalogPart(cached, cached=True)
            if self._retry_at.get(key.value, 0) > time.monotonic():
                if isinstance(cached, list):
                    return CatalogPart(cached, cached=True, stale=True, failed=True)
                return CatalogPart(None, failed=True)

        try:
            base = validate_public_http_url(source.api_url).rstrip("/")
            client = await self._ensure_client()
            resp = await client.get(f"{base}/{category}", params={"lang": lang})
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list) or any(not isinstance(item, dict) or not item.get("id") for item in data):
                raise ValueError("Invalid Spire Codex category")
        except Exception:
            if len(self._retry_at) >= 512 and key.value not in self._retry_at:
                self._retry_at.pop(next(iter(self._retry_at)))
            self._retry_at[key.value] = time.monotonic() + _RETRY_SECONDS
            cached, fresh = await asyncio.to_thread(self.cache.get_json, key, allow_stale=True)
            if isinstance(cached, list):
                return CatalogPart(cached, cached=True, stale=not fresh, failed=True)
            return CatalogPart(None, failed=True)

        self._retry_at.pop(key.value, None)
        await asyncio.to_thread(
            self.cache.set_json, key, game_id=game_id, source_id=source.source_id,
            kind=f"codex:{category}", payload=data, ttl_seconds=self._ttl_getter(),
        )
        return CatalogPart(data)

    async def _load_catalog(self, source: WikiSourceSpec, force_refresh: bool) -> Catalog:
        keys = [(category, lang) for category, _ in CATEGORIES for lang in ("zhs", "eng")]
        parts = await asyncio.gather(*(
            self._fetch_category(source, cat, lang, force_refresh=force_refresh) for cat, lang in keys
        ))
        return Catalog(dict(zip(keys, parts, strict=True)))

    async def _catalog(self, source: WikiSourceSpec, force_refresh: bool) -> Catalog:
        snapshots = _REQUEST_CATALOGS.get()
        key = (self, source, force_refresh)
        if snapshots is not None and key in snapshots:
            return snapshots[key]
        catalog = await self._flights.run(
            (asyncio.get_running_loop(), source, force_refresh),
            lambda: self._load_catalog(source, force_refresh), copy_result=False,
        )
        if snapshots is not None:
            snapshots[key] = catalog
        return catalog

    async def search(
        self, source: WikiSourceSpec, query: str, *, limit: int = 8, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        term = str(query or "").strip()
        if not term:
            return []
        catalog = await self._catalog(source, force_refresh)
        matches = catalog.matches(term, max(1, min(int(limit or 8), 20)))
        if catalog.unavailable and not matches:
            raise RuntimeError(catalog.warning)
        hits = []
        for entity in matches:
            desc = _clean_codex_text(entity.item.get("description") or (entity.english or {}).get("description"))
            hits.append({
                "title": entity.token, "display_name": entity.display_name, "category": entity.label,
                "source_id": source.source_id, "source_label": source.label,
                "lang": entity.lang, "is_esports": False, "cached": entity.cached, "stale": entity.stale,
                "snippet": f"[{entity.label}] {desc[:180] or entity.display_name}",
                "url": f"{source.page_base.rstrip('/')}/{entity.category}/{str(entity.item['id']).lower()}",
            })
        return SearchHits(hits, warning=catalog.warning, cached=catalog.cached, stale=catalog.stale)

    async def get_page(
        self, source: WikiSourceSpec, title: str, *, max_chars: int = 6000, force_refresh: bool = False
    ) -> dict[str, Any]:
        raw = str(title or "").strip()
        if not raw:
            return {"ok": False, "error": "条目名称不能为空。"}
        catalog = await self._catalog(source, force_refresh)
        matches = catalog.matches(raw, 1)
        if not matches:
            if catalog.warning:
                return {"ok": False, "source_error": True, "error": catalog.warning}
            return {"ok": False, "not_found": True, "error": f"未在杀戮尖塔 2 Spire Codex 找到「{raw}」。"}

        entity = matches[0]
        md = _format_entity_markdown(entity.category, entity.label, entity.item, entity.english)
        cap = max(1, int(max_chars or 6000))
        truncated = len(md) > cap
        if truncated:
            md = md[:cap - 1].rstrip() + "…"
        return {
            "ok": True,
            "source_id": source.source_id,
            "source_label": source.label,
            "lang": entity.lang,
            "title": entity.name,
            "stale": entity.stale,
            "cached": entity.cached,
            **({"warning": catalog.warning} if catalog.warning else {}),
            "canonical_id": entity.token,
            "category": entity.label,
            "url": f"{source.page_base.rstrip('/')}/{entity.category}/{str(entity.item['id']).lower()}",
            "toc": [],
            "content_markdown": md,
            "truncated": truncated,
        }
