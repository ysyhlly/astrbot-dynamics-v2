"""Derive search previews from the current revision of locally parsed articles."""

from __future__ import annotations

from typing import Any

from ..defaults import WikiSourceSpec
from ..store import WikiCacheStore
from ..store.cache_keys import SourceKeys
from .duckov import article_snippet
from .mediawiki_client import MediaWikiClient


def article_preview(
    cache: WikiCacheStore, keys: SourceKeys, source: WikiSourceSpec, term: str,
) -> dict[str, Any] | None:
    page, fresh = cache.get_page(keys.page(term, "", 20000), preview=True)
    if not fresh or not page or not page.get("title"):
        return None
    body = str(page.get("content_markdown") or "")
    snippet = article_snippet(body) if source.source_id == "duckov:bwiki" else ""
    return {
        "title": page["title"], "source_id": source.source_id, "source_label": source.label,
        "lang": source.lang, "is_esports": source.is_esports,
        "url": page.get("url") or MediaWikiClient.build_page_url(source, page["title"]),
        "snippet": snippet or " ".join(body.split())[:180],
    }


def with_previews(
    cache: WikiCacheStore, keys: SourceKeys, source: WikiSourceSpec, hits: list[dict[str, Any]],
    query: str, exact: dict[str, Any] | None, limit: int,
) -> list[dict[str, Any]]:
    """Refresh matching snippets, keeping unrelated search results and their ranking."""
    by_title = {query.casefold(): exact}
    if exact:
        by_title[exact["title"].casefold()] = exact
    output = []
    for hit in hits:
        title = str(hit.get("title") or "")
        name = title.casefold()
        if name and name not in by_title:
            by_title[name] = article_preview(cache, keys, source, title)
        preview = by_title.get(name)
        if preview and preview["snippet"]:
            hit = {**hit, "snippet": preview["snippet"]}
        output.append(hit)
    if exact and not any(str(hit.get("title")).casefold() == exact["title"].casefold() for hit in output):
        output.insert(0, exact)
    return output[:limit]
