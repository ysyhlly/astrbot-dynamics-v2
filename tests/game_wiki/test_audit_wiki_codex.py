"""K08, K09 and K14: each synthetic catalog request records its source, category and language."""

import asyncio
import json
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from game_wiki.services import GameWikiService, spire_codex_client
from game_wiki.store import WikiCacheStore

EN = {"id": "ONE_FOR_ALL", "name": "One for All", "description": "Return every zero cost card."}
ZH = {"id": "ONE_FOR_ALL", "name": "一心化万", "description": "取回所有零费牌。"}
CARD = "cards:ONE_FOR_ALL"


@pytest.fixture
def codex():
    state = SimpleNamespace(calls=Counter(), items={}, failures=set(), down=False, config={})

    def respond(request):
        cat, lang = request.url.path.rsplit("/", 1)[1], request.url.params["lang"]
        state.calls[request.url.host, cat, lang] += 1
        if state.down or (cat, lang) in state.failures:
            raise httpx.ReadTimeout("synthetic transport failure")
        return httpx.Response(200, json=state.items.get((cat, lang), []))

    store = WikiCacheStore(":memory:")
    svc = GameWikiService(store, lambda: state.config)
    svc.spire_codex._client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
    svc.mediawiki._ensure_client = AsyncMock(side_effect=AssertionError("unexpected MediaWiki"))
    state.service = svc
    try:
        yield state
    finally:
        asyncio.run(svc.aclose())
        store.close()


@pytest.mark.parametrize("first", ["search", "page"])
def test_failures_are_bounded_across_lookups_and_retry_after_cooldown(codex, first, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(spire_codex_client, "time", SimpleNamespace(monotonic=lambda: clock.now), raising=False)
    codex.down = True
    svc = codex.service

    async def run():
        if first == "page":
            result = await svc.get_page("sts2", CARD)
            assert not result["ok"] and result["source_error"] and "不可用" in result["error"]
        for term in ("一心化万", "铁甲战士", "一心化万"):
            result = await svc.search("sts2", term)
            assert not result["ok"] and result["all_sources_failed"] and result["warnings"]
            assert result["query_variants"] == [term] and "不可用" in result["error"]
        missing = await svc.get_page("尖塔2", CARD)
        assert not missing["ok"] and missing["source_error"]
        assert 0 < len(codex.calls) <= 18 and max(codex.calls.values()) == 1
        assert all(row["reason"].startswith("source_error:") for row in svc.cache.recent_misses())
        assert svc.cache.stats()["total_entries"] == 0
        clock.now += 31
        codex.down = False
        codex.items["cards", "zhs"] = [ZH]
        recovered = await svc.search("sts2", "一心化万")
        assert recovered["ok"] and recovered["hits"][0]["title"] == CARD and not recovered["cached"]
        assert max(codex.calls.values()) == 2

    asyncio.run(run())


def test_english_only_entries_and_case_insensitive_id_round_trip(codex):
    codex.items["cards", "eng"] = [EN]
    svc = codex.service
    first = asyncio.run(svc.search("sts2", "One for All", lang="en"))
    assert first["ok"] and first["count"] == 1 and not first["cached"]
    hit = first["hits"][0]
    assert hit["title"] == CARD and hit["display_name"] == EN["name"] and hit["lang"] == "en"
    assert EN["description"] in hit["snippet"]
    for term in (CARD, "ONE_FOR_ALL", "zero cost", "One for All"):
        result = asyncio.run(svc.search("sts2", term))
        assert result["cached"] and result["hits"][0]["title"] == CARD and not result["stale"]
    for title in (CARD.lower(), CARD, "One for All", "zero cost"):
        page = asyncio.run(svc.get_page("sts2", title))
        assert page["ok"] and page["lang"] == "en" and page["canonical_id"] == CARD
        assert EN["description"] in page["content_markdown"] and page["cached"] and not page["stale"]
    assert len(codex.calls) == 18 and max(codex.calls.values()) == 1


def test_bilingual_union_deduplicates_and_reports_fresh_stale_and_refresh_separately(codex):
    codex.items["cards", "eng"] = [EN, {"id": "OTHER", "name": "Other"}]
    codex.items["cards", "zhs"] = [ZH]
    svc = codex.service
    first = asyncio.run(svc.get_page("sts2", CARD))
    assert first["ok"] and not first["cached"] and not first["stale"]
    hits = asyncio.run(svc.search("sts2", "One for All"))
    assert hits["count"] == 1 and hits["cached"] and not hits["stale"]
    assert hits["hits"][0]["display_name"] == "一心化万 (One for All)"
    assert asyncio.run(svc.search("sts2", "Other"))["hits"][0]["lang"] == "en"
    warm = asyncio.run(svc.get_page("sts2", CARD))
    assert warm["cached"] and not warm["stale"] and max(codex.calls.values()) == 1
    refresh = asyncio.run(svc.search("sts2", "一心化万", force_refresh=True))
    assert refresh["ok"] and not refresh["cached"] and not refresh["stale"]
    codex.down = True
    svc.cache.execute("UPDATE wiki_cache SET expires_at = ?", (time.time() - 10,))
    stale_search = asyncio.run(svc.search("sts2", "One for All"))
    stale_page = asyncio.run(svc.get_page("sts2", CARD))
    for result in (stale_search, stale_page):
        assert result["ok"] and result["cached"] and result["stale"]
    assert max(codex.calls.values()) == 3


def test_partial_outage_has_warning_and_successfully_empty_is_a_real_cached_miss(codex):
    svc = codex.service
    codex.failures.add(("cards", "zhs"))
    codex.items["cards", "eng"] = [EN]
    partial = asyncio.run(svc.search("sts2", "One for All"))
    assert partial["ok"] and partial["warnings"] and partial["hits"][0]["lang"] == "en"
    page = asyncio.run(svc.get_page("sts2", CARD))
    assert page["ok"] and page["warning"] and page["lang"] == "en"
    absent = asyncio.run(svc.search("sts2", "不存在"))
    assert not absent["ok"] and not absent["all_sources_failed"] and absent["warnings"]
    assert svc.cache.recent_misses()[0]["reason"].startswith("source_error:")
    assert max(codex.calls.values()) == 1
    codex.failures.clear()
    codex.items.clear()
    empty = asyncio.run(svc.search("sts2", "铁甲战士", force_refresh=True))
    assert empty["ok"] and not empty["warnings"] and not empty["hits"]
    assert "Ironclad" in empty["query_variants"] and max(codex.calls.values()) == 2
    cached_empty = asyncio.run(svc.search("sts2", "铁甲战士"))
    assert cached_empty["cached"] and not cached_empty["stale"] and not cached_empty["hits"]
    assert svc.cache.recent_misses()[0]["reason"] == "no_hit"
    assert max(codex.calls.values()) == 2


def test_codex_catalogs_are_scoped_and_invalid_payload_is_not_an_empty_category(codex):
    svc = codex.service
    codex.items["cards", "zhs"] = {"error": "bad response"}
    codex.items["cards", "eng"] = [EN]
    games = {}
    for gid, site in (("g1", "a.example"), ("g2", "a.example"), ("g1", "b.example")):
        games[gid] = {"id": gid, "sources": [
            {"source_id": "main", "api_url": f"https://{site}/api", "kind": "spire_codex", "lang": "multi"},
        ]}
        codex.config["custom_wikis_json"] = json.dumps(list(games.values()))
        result = asyncio.run(svc.search(gid, "One for All"))
        assert result["ok"] and result["warnings"] and not result["cached"]
        assert result["hits"][0]["url"].startswith(f"https://{site}/")
    assert codex.calls["a.example", "cards", "eng"] == 2 and codex.calls["b.example", "cards", "eng"] == 1
    assert set(svc.cache.stats()["by_game"]) == {"g1", "g2"}
    assert svc.cache.stats()["by_game"]["g1"]["entries"] == 17
    assert asyncio.run(svc.search("g2", "One for All"))["cached"]


def test_concurrent_different_queries_and_page_share_one_catalog(codex):
    svc = codex.service
    codex.items["cards", "zhs"] = [ZH]
    codex.items["cards", "eng"] = [EN]

    async def run():
        first, second, page = await asyncio.gather(
            svc.search("sts2", "一心化万", force_refresh=True),
            svc.search("sts2", "One for All", force_refresh=True),
            svc.get_page("sts2", CARD, force_refresh=True),
        )
        assert first["hits"][0]["title"] == second["hits"][0]["title"] == page["canonical_id"] == CARD
        assert len(codex.calls) == 18 and max(codex.calls.values()) == 1
        assert not svc.spire_codex._flights.tasks
        first["hits"][0]["title"] = "更改返回值"
        assert (await svc.search("sts2", "一心化万"))["hits"][0]["title"] == CARD

    asyncio.run(run())


def test_empty_forced_page_and_its_rewrites_share_one_snapshot(codex):
    result = asyncio.run(codex.service.get_page("sts2", "铁甲战士", force_refresh=True))
    assert not result["ok"] and "未在" in result["error"]
    assert len(codex.calls) == 18 and max(codex.calls.values()) == 1
    assert codex.service.cache.recent_misses()[0]["variants"] == ["铁甲战士", "Ironclad"]


def test_short_foreground_budget_includes_codex_truncation_marker(codex):
    codex.items["cards", "eng"] = [{**EN, "description": "long description " * 200}]
    page = asyncio.run(codex.service.get_page("sts2", CARD, max_chars=1500))
    assert page["ok"] and page["truncated"] and len(page["content_markdown"]) <= 1500
    assert page["content_markdown"].endswith("…")


def test_stale_empty_categories_do_not_disguise_a_total_outage(codex):
    svc = codex.service
    assert asyncio.run(svc.search("sts2", "空白"))["ok"]
    svc.cache.execute("UPDATE wiki_cache SET expires_at = ?", (time.time() - 10,))
    codex.down = True
    result = asyncio.run(svc.search("sts2", "铁甲战士"))
    assert not result["ok"] and result["all_sources_failed"] and result["query_variants"] == ["铁甲战士"]
    assert svc.cache.recent_misses()[0]["reason"].startswith("source_error:")
    assert max(codex.calls.values()) == 2


def test_a_failing_unrelated_category_does_not_mark_fresh_card_as_stale(codex):
    svc = codex.service
    codex.items["cards", "zhs"] = [ZH]
    assert asyncio.run(svc.search("sts2", "一心化万"))["ok"]
    svc.cache.execute("UPDATE wiki_cache SET expires_at = ? WHERE kind='codex:monsters'", (time.time() - 10,))
    codex.down = True
    found = asyncio.run(svc.search("sts2", "一心化万"))
    page = asyncio.run(svc.get_page("sts2", CARD))
    for result in (found, page):
        assert result["ok"] and result["cached"] and not result["stale"]
    assert found["warnings"] and page["warning"]
    assert sum(codex.calls.values()) == 20


def test_cached_catalog_does_not_leak_mutable_hits_across_calls(codex):
    svc = codex.service
    codex.items["cards", "eng"] = [EN]
    hit = asyncio.run(svc.search("sts2", "One for All"))["hits"][0]
    hit["title"] = "新 ID"
    assert asyncio.run(svc.search("sts2", "One for All"))["hits"][0]["title"] == CARD
    assert max(codex.calls.values()) == 1
