"""K01, K04, K06 and K12 with in-memory SQLite and deterministic sources."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from game_wiki.main import GameWikiPlugin
from game_wiki.services import GameWikiService
from game_wiki.store import WikiCacheStore


@pytest.fixture
def wiki():
    cache = WikiCacheStore(":memory:")
    config = {}
    client = SimpleNamespace(search=AsyncMock(), get_page=AsyncMock(), aclose=AsyncMock())
    svc = GameWikiService(cache, lambda: config, mediawiki=client)
    try:
        yield svc, config
    finally:
        asyncio.run(svc.aclose())
        cache.close()


def custom(game, host, **overrides):
    return {"id": game, "sources": [{"source_id": "main", "api_url": f"https://{host}/api.php",
                                     "page_base": f"https://{host}/wiki/", **overrides}]}


def test_search_and_page_scope_includes_game_api_and_page_base_even_after_config_change(wiki):
    svc, config = wiki
    label = "g1-site1"

    async def search(source, query, *, limit):
        return [{"title": query, "source_id": source.source_id, "snippet": label, "url": source.page_base + query}]

    async def page(source, title, *, section, max_chars):
        return {"ok": True, "title": title, "content_markdown": label, "url": source.page_base + title}

    svc.mediawiki.get_page.side_effect = page
    svc.mediawiki.search.side_effect = search

    async def check(game, expected, cached):
        result = await svc.search(game, "武器")
        body = await svc.get_page(game, "武器")
        assert result["cached"] == body["cached"] == cached
        assert result["hits"][0]["snippet"] == body["content_markdown"] == expected
        assert result["hits"][0]["url"] == body["url"]
        assert body["url"].startswith(svc.resolve_game(game).sources[0].page_base)

    async def run():
        nonlocal label
        first, second = custom("g1", "one.example"), custom("g2", "two.example")
        config["custom_wikis_json"] = json.dumps([first, second])
        await check("g1", "g1-site1", False)
        label = "g2-site2"
        await check("g2", "g2-site2", False)
        await check("g1", "g1-site1", True)
        await check("g2", "g2-site2", True)
        for i, source in enumerate([
            custom("g1", "three.example"),
            custom("g1", "three.example", api_url="https://three.example/other/api.php"),
            custom("g1", "two.example", api_url="https://three.example/other/api.php"),
            custom("g1", "two.example"),
        ]):
            label = f"g1-update-{i}"
            config["custom_wikis_json"] = json.dumps([source, second])
            await check("g1", label, False)
            await check("g2", "g2-site2", True)
        assert svc.mediawiki.get_page.await_count == svc.mediawiki.search.await_count == 6
        assert set(svc.cache.stats()["by_game"]) == {"g1", "g2"}

    asyncio.run(run())


def test_unavailable_replacement_never_falls_back_to_previous_source(wiki):
    svc, config = wiki
    cfg = custom("g1", "one.example")
    config["custom_wikis_json"] = json.dumps([cfg])
    svc.mediawiki.get_page.return_value = {"ok": True, "title": "物品", "content_markdown": "旧站"}
    svc.mediawiki.search.return_value = [{"title": "物品", "source_id": "main"}]
    assert asyncio.run(svc.search("g1", "物品"))["ok"]
    assert asyncio.run(svc.get_page("g1", "物品"))["ok"]
    config["custom_wikis_json"] = json.dumps([custom("g1", "new.example")])
    svc.mediawiki.search.side_effect = svc.mediawiki.get_page.side_effect = TimeoutError()
    assert not asyncio.run(svc.search("g1", "物品", limit=1))["ok"]
    assert not asyncio.run(svc.search("g1", "物品", force_refresh=True))["ok"]
    assert not asyncio.run(svc.get_page("g1", "物品", force_refresh=True))["ok"]


def test_force_refresh_replaces_every_budget_and_search_preview_but_keeps_other_pages(wiki):
    svc, _ = wiki
    version = 1

    async def page(source, title, *, section, max_chars):
        return {"ok": True, "title": title, "revid": version, "content_markdown": f"密码{version}" + "字" * 1100,
                "truncated": False}

    async def search(source, query, *, limit):
        # The external search index lags the parsed revision.
        return [{"title": "每日密码", "source_id": source.source_id, "snippet": "密码1"},
                {"title": "攻略", "source_id": source.source_id, "snippet": "其他结果"}][:limit]

    svc.mediawiki.get_page.side_effect = page
    svc.mediawiki.search.side_effect = search

    async def run():
        nonlocal version
        for limit in (1, 5):
            assert (await svc.search("三角洲", "每日密码", limit=limit))["hits"][0]["snippet"] == "密码1"
        await svc.get_page("三角洲", "其他页")
        first = await svc.get_page("三角洲", "每日密码")
        assert first["revid"] == 1
        version = 2
        live = await svc.get_page("三角洲", "每日密码", max_chars=20000, force_refresh=True)
        assert live["revid"] == 2 and not live["cached"]
        for cap in (6000, 1000, 20000):
            result = await svc.get_page("三角洲", "每日密码", max_chars=cap)
            assert result["cached"] and result["revid"] == 2
            assert result["content_markdown"].startswith("密码2") and len(result["content_markdown"]) <= cap
        for limit in (1, 5, 8):
            hits = (await svc.search("三角洲", "每日密码", limit=limit))["hits"]
            assert hits[0]["snippet"].startswith("密码2")
            if limit > 1:
                assert hits[1]["snippet"] == "其他结果"
        assert (await svc.get_page("三角洲", "其他页"))["revid"] == 1
        assert svc.mediawiki.get_page.await_count == 3
        svc.mediawiki.get_page.side_effect = TimeoutError()
        fallback = await svc.get_page("三角洲", "每日密码", force_refresh=True)
        assert fallback["cached"] and fallback["revid"] == 2 and fallback["warning"]

    asyncio.run(run())


def test_late_old_response_cannot_replace_a_newer_revision(wiki):
    svc, _ = wiki

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()

        async def fetch(source, title, *, section, max_chars):
            if max_chars == 6000:
                started.set()
                await resume.wait()
                return {"ok": True, "title": title, "revid": 9, "content_markdown": "旧密码"}
            return {"ok": True, "title": title, "revid": 10, "content_markdown": "新密码"}

        svc.mediawiki.get_page.side_effect = fetch
        old = asyncio.create_task(svc.get_page("三角洲", "密码"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            latest = await svc.get_page("三角洲", "密码", force_refresh=True, max_chars=20000)
            assert latest["revid"] == 10
        finally:
            resume.set()
            await old
        read = await svc.get_page("三角洲", "密码")
        assert read["cached"] and read["revid"] == 10
        assert (await svc.search("三角洲", "密码", limit=1))["hits"][0]["snippet"] == "新密码"

    asyncio.run(run())


def test_scope_normalization_and_removing_then_restoring_site(wiki):
    svc, config = wiki
    svc.mediawiki.get_page.side_effect = [
        {"ok": True, "title": "技能", "content_markdown": text} for text in ("甲", "乙", "新甲")
    ]
    results = []
    for source in [
        custom("g1", "one.example"),
        custom("g1", "ONE.example:443", page_base="https://one.example/wiki"),
        custom("g1", "two.example"),
        custom("g1", "one.example"),
    ]:
        config["custom_wikis_json"] = json.dumps([source])
        results.append(asyncio.run(svc.get_page("g1", "技能")))
    assert [result["content_markdown"] for result in results] == ["甲", "甲", "乙", "新甲"]
    assert [result["cached"] for result in results] == [False, True, False, False]


def test_incompatible_old_key_never_supplies_builtin_preview_or_stale_page(wiki):
    svc, _ = wiki
    for game, text in (("other_game", "跨游戏"), ("delta_force", "别站")):
        svc.cache.set_json(
            f"page:delta_force:bwiki:{text}:sec=:max=6000",
            game_id=game, source_id="delta_force:bwiki", kind="page", ttl_seconds=60,
            payload={"ok": True, "title": text, "url": "https://other.example/x", "content_markdown": "不应出现"},
        )
        svc.mediawiki.get_page.side_effect = svc.mediawiki.search.side_effect = TimeoutError()
        assert not asyncio.run(svc.search("三角洲", text, limit=1))["ok"]
        assert not asyncio.run(svc.get_page("三角洲", text, force_refresh=True))["ok"]


def test_preview_survives_index_misses_and_lagging_search_results(wiki):
    svc, _ = wiki
    svc.mediawiki.get_page.return_value = {"ok": True, "title": "每日密码", "content_markdown": "新版"}
    svc.mediawiki.search.side_effect = [
        [{"title": "每日密码", "source_id": "delta_force:bwiki", "snippet": "旧版"}],
        [],
        [{"title": "其他攻略", "source_id": "delta_force:bwiki", "snippet": "其他说明"}],
    ]
    assert asyncio.run(svc.search("三角洲", "密码", limit=4))["hits"][0]["snippet"] == "旧版"
    assert asyncio.run(svc.get_page("三角洲", "每日密码", force_refresh=True))["ok"]
    for term, limit in [("密码", 4), ("每日密码", 3), ("每日密码", 5)]:
        result = asyncio.run(svc.search("三角洲", term, limit=limit))
        assert result["hits"][0]["snippet"] == "新版"
        if limit == 5:
            assert result["hits"][1]["snippet"] == "其他说明"


def test_liquipedia_disabled_for_language_source_override_default_and_cached_results(wiki):
    svc, config = wiki
    esports = "cs:liquipedia"
    svc.mediawiki.search.return_value = [{"title": "NAVI", "source_id": esports}]
    svc.mediawiki.get_page.return_value = {"ok": True, "title": "NAVI", "content_markdown": "队员"}
    assert asyncio.run(svc.search("CS2", "NAVI", source_id=esports))["ok"]
    assert asyncio.run(svc.get_page("CS2", "NAVI", source_id=esports))["ok"]
    config["enable_esports_liquipedia"] = False
    svc.mediawiki.search.reset_mock()
    svc.mediawiki.get_page.reset_mock()
    svc.mediawiki.search.return_value = [{"title": "NAVI", "source_id": "cs:fandom"}]
    for result in (
        asyncio.run(svc.search("CS2", "NAVI", lang="zh")),
        asyncio.run(svc.search("CS2", "NAVI", source_id=esports)),
        asyncio.run(svc.get_page("CS2", "NAVI", source_id=esports, include_esports=True)),
    ):
        assert not result["ok"] and "「」" not in result["error"]
    svc.mediawiki.search.assert_not_awaited()
    svc.mediawiki.get_page.assert_not_awaited()
    for options in ({"include_esports": True}, {}, {"lang": "en"}):
        assert asyncio.run(svc.search("CS2", "NAVI", **options))["queried_sources"] == ["cs:fandom"]
    assert asyncio.run(svc.get_page("CS2", "NAVI", include_esports=True))["ok"]
    for method in (svc.mediawiki.search, svc.mediawiki.get_page):
        assert {call.args[0].source_id for call in method.await_args_list} == {"cs:fandom"}
    assert not any(s["is_esports"] for game in svc.list_sources()["games"] for s in game["sources"])


@pytest.mark.parametrize(("label", "game"), [
    ("杀戮尖塔 2", "slay_the_spire_2"), ("杀戮尖塔2", "slay_the_spire_2"),
    ("《杀戮尖塔　２》", "slay_the_spire_2"), ("Slay the Spire™ 2", "slay_the_spire_2"),
    ("2868840", "slay_the_spire_2"), ("杀戮尖塔", "slay_the_spire"),
])
def test_command_uses_longest_shared_catalog_name_and_keeps_query(wiki, label, game):
    svc, _ = wiki
    plugin = GameWikiPlugin.__new__(GameWikiPlugin)
    plugin.runtime = SimpleNamespace(service=svc)
    event = SimpleNamespace(message_str=f"/wiki {label}  One for All")
    svc.spire_codex.search = AsyncMock(return_value=[{"source_id": "slay_the_spire_2:spire_codex", "title": "一心化万"}])
    svc.mediawiki.search.return_value = [{"source_id": "slay_the_spire:wikigg", "title": "One for All"}]

    async def run():
        return [item async for item in plugin.cmd_wiki(event)]

    output = asyncio.run(run())[0]["text"]
    assert svc.resolve_game(game).name in output and "「One for All」" in output
    if game == "slay_the_spire":
        svc.spire_codex.search.assert_not_awaited()
        assert svc.mediawiki.search.await_args.args[1] == "One for All"
    else:
        svc.mediawiki.search.assert_not_awaited()
        assert svc.spire_codex.search.await_args.args[1] == "One for All"
