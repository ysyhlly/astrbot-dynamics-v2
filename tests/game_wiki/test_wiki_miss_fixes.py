"""Tests for the Game Wiki miss fixes: query rewrite, glossary fallback, miss log, wiki tool profile."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from game_wiki.defaults import TERM_GLOSSARY, WikiSourceSpec
from game_wiki.services.query_rewrite import build_query_variants, strip_game_aliases
from game_wiki.services.wiki_service import GameWikiService
from game_wiki.store import WikiCacheStore


class _FakeMediaWiki:
    def __init__(self) -> None:
        self.search_calls: list[tuple[str, str]] = []
        self.hits: dict[str, list[dict[str, Any]]] = {}

    async def search(self, source: WikiSourceSpec, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        self.search_calls.append((source.source_id, query))
        return [
            {
                "title": title,
                "source_id": source.source_id,
                "source_label": source.label,
                "lang": source.lang,
                "is_esports": source.is_esports,
                "snippet": "",
                "url": f"{source.page_base}{title}",
            }
            for title in (self.hits.get(query) or [])[:limit]
        ]

    async def aclose(self) -> None:
        return None


class _FakeCodex:
    async def search(self, source: WikiSourceSpec, query: str, *, limit: int = 8, force_refresh: bool = False) -> list[dict[str, Any]]:
        _ = (source, query, limit, force_refresh)
        return []

    async def get_page(self, source: WikiSourceSpec, title: str, *, max_chars: int = 6000, force_refresh: bool = False) -> dict[str, Any]:
        _ = (source, title, max_chars, force_refresh)
        return {"ok": False, "error": "not_found"}

    async def aclose(self) -> None:
        return None


def _service(tmp_path: Path, fake: _FakeMediaWiki) -> GameWikiService:
    store = WikiCacheStore(tmp_path / "game_wiki.db")
    store.init()
    return GameWikiService(store, lambda: {"max_query_variants": 3}, mediawiki=fake, spire_codex=_FakeCodex())


def test_variants_strip_game_alias_and_extract_core_term() -> None:
    aliases = ("endfield", "zmd", "终末地")
    assert strip_game_aliases("在终末地，萌新前期", aliases) == "在 ，萌新前期"
    variants = build_query_variants(
        "在终末地，萌新前期拥有一把80级武器会有多舒服",
        aliases=aliases,
        max_variants=3,
    )
    assert variants[0] == "在终末地，萌新前期拥有一把80级武器会有多舒服"
    assert "80级武器" in variants
    assert "武器" in variants  # level prefix stripped
    assert all(len(v) <= 24 for v in variants)


def test_variants_use_glossary_for_english_only_sources() -> None:
    variants = build_query_variants(
        "铁甲战士",
        glossary=TERM_GLOSSARY["slay_the_spire"],
        max_variants=3,
    )
    assert variants[0] == "铁甲战士"
    assert "Ironclad" in variants


def test_search_retries_with_rewritten_variant(tmp_path: Path) -> None:
    fake = _FakeMediaWiki()
    fake.hits["80级武器"] = ["80级武器"]
    svc = _service(tmp_path, fake)
    res = asyncio.run(svc.search("终末地", "在终末地，萌新前期拥有一把80级武器会有多舒服", limit=5))
    assert res["ok"] is True
    assert res["count"] >= 1
    assert res["hits"][0]["title"] == "80级武器"
    assert res["rewritten"] is True
    assert res["matched_query"] == "80级武器"
    assert res["query_variants"][0].startswith("在终末地")
    assert "80级武器" in res["query_variants"]
    assert svc.cache.recent_misses() == []


def test_search_records_miss_when_all_variants_empty(tmp_path: Path) -> None:
    fake = _FakeMediaWiki()
    svc = _service(tmp_path, fake)
    res = asyncio.run(svc.search("终末地", "萌新前期怎么开荒", limit=5))
    assert res["ok"] is True
    assert res["count"] == 0
    misses = svc.cache.recent_misses()
    assert len(misses) == 1
    assert misses[0]["game_id"] == "endfield"
    assert misses[0]["query"] == "萌新前期怎么开荒"
    assert misses[0]["variants"] == res["query_variants"]
    assert misses[0]["reason"] == "no_hit"
    stats = svc.cache.stats()
    assert stats["miss_total"] == 1
    assert stats["miss_last_24h"] == 1


def test_miss_table_created_on_schema_upgrade(tmp_path: Path) -> None:
    db = tmp_path / "game_wiki.db"
    store = WikiCacheStore(db)
    store.init()
    store.record_miss(game_id="cs", query="沙鹰", variants=["沙鹰", "Desert Eagle"], sources=["cs:fandom"], reason="no_hit")
    rows = store.recent_misses(game_id="cs")
    assert len(rows) == 1
    assert rows[0]["variants"] == ["沙鹰", "Desert Eagle"]
    assert store.clear_misses() == 1
    assert store.recent_misses() == []
