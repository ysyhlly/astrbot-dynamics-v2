"""Duckov title conventions, public tool paths, BWIKI layouts and network fallback."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from game_wiki.defaults import DEFAULT_GAMES
from game_wiki.main import GameWikiPlugin
from game_wiki.runtime import GameWikiRuntime
from game_wiki.services.duckov import article_snippet, duckov_terms, english_title
from game_wiki.services.html_cleaner import html_to_markdown

from chat_dynamics.sdk import get_hub, reset_hub

DUCKOV = next(g for g in DEFAULT_GAMES if g.game_id == "duckov")
ZH, EN = DUCKOV.sources


@pytest.fixture
def runtime(tmp_path: Path):
    rt = GameWikiRuntime(tmp_path)
    rt.start(register_sdk=False)
    try:
        yield rt
    finally:
        asyncio.run(rt.astop())


def test_duckov_registration_and_command_boundaries(runtime):
    svc = runtime.service
    assert [s.source_id for s in DUCKOV.sources] == ["duckov:bwiki", "duckov:fandom"]
    assert ZH.api_url == "https://wiki.biligame.com/duckov/api.php"
    assert EN.page_base == "https://escape-from-duckov.fandom.com/wiki/"
    for alias in (*DUCKOV.aliases, "《逃离鸭科夫》", "Duckov", "Escape  From Duckov"):
        assert svc.resolve_game(alias) == DUCKOV
    for other in ("逃离塔科夫", "塔科夫", "鸭", "Escape from", "Duck", "Escape from Tarkov"):
        assert svc.resolve_game(other) is None
    assert svc.split_command("Escape  from Duckov   Ground Zero") == ("escape from duckov", "Ground Zero")
    assert svc.split_command("Slay the Spire 2  One for All") == ("slay the spire 2", "One for All")
    assert svc.split_command("Duckov") == ("duckov", "")
    assert svc.split_command("duckovich gun") == ("duckovich", "gun")


@pytest.mark.parametrize(("query", "title"), [
    ("鸭科夫的仓库区怎么去", "仓库区"),
    ("逃离鸭科夫0号区怎么撤离？", "零号区"),
    ("鸭科夫劳登在哪儿", "劳登"),
    ("鸭科夫农场镇有哪些钥匙", "农场镇"),
    ("鸭科夫AK-47怎么获得", "AK-47"),
    ("鸭科夫 AK47 怎么拿", "AK-47"),
    ("鸭科夫 J-Lab 1级凭证在哪里获得", "J-Lab一级凭证"),
    ("鸭科夫jlab实验室怎么进", "J-Lab实验室"),
    ("鸭科夫地窖钥匙在哪刷", "地窖钥匙"),
    ("鸭科夫零号区的神秘商人在哪", "神秘商人（零号区）"),
    ("神秘商人（农场镇）", "神秘商人（农场镇）"),
    ("鸭科夫信号塔任务怎么做", "任务/信号塔"),
    ("任务/欢迎来到Duckov哟", "任务/欢迎来到Duckov哟"),
    ("Escape from Duckov Ground Zero", "Ground Zero"),
    ("鸭科夫安全屋隔间钥匙有什么用", "安全屋隔间钥匙"),
])
def test_titles_do_not_split_item_codes_and_subpages(query, title):
    assert duckov_terms(query, DUCKOV.aliases)[0] == title


def test_command_aliases_share_title_cache_and_exact_result_skips_english(runtime):
    svc = runtime.service
    plugin = GameWikiPlugin.__new__(GameWikiPlugin)
    plugin.runtime = runtime
    svc.mediawiki.search = AsyncMock(return_value=[{"source_id": ZH.source_id, "title": "仓库区", "url": "wiki"}])

    async def run():
        event = SimpleNamespace(message_str="/wiki Escape from Duckov 仓库区", call_llm=False)
        result = [item async for item in plugin.cmd_wiki(event)]
        assert "仓库区" in result[0]["text"] and "逃离鸭科夫" in result[0]["text"]
        data = await plugin.wiki_search(event, "鸭科夫", "鸭科夫的仓库区怎么去", limit=5)
        assert data["matched_query"] == "仓库区" and data["cached"] and data["rewritten"]
        assert data["queried_sources"] == [ZH.source_id] and data["count"] == 1
        svc.mediawiki.search.assert_awaited_once_with(ZH, "仓库区", limit=5)
        event.message_str = "wiki 列表"
        listing = [item async for item in plugin.cmd_wiki(event)]
        assert DUCKOV.name in listing[0]["text"]
        assert len((await plugin.wiki_list_sources(event))["games"]) == len(DEFAULT_GAMES)

    asyncio.run(run())


def test_english_only_fallback_uses_verified_title_and_respects_opt_out(runtime):
    svc = runtime.service
    hit = {"source_id": EN.source_id, "title": "Ground Zero"}
    svc.mediawiki.search = AsyncMock(side_effect=[[], [hit]])
    result = asyncio.run(svc.search("Duckov", "鸭科夫零号区怎么去"))
    assert result["hits"] == [hit] and result["matched_query"] == "Ground Zero"
    assert [call.args for call in svc.mediawiki.search.await_args_list] == [(ZH, "零号区"), (EN, "Ground Zero")]
    runtime.config["enable_english_fallback"] = False
    svc.mediawiki.search = AsyncMock(return_value=[])
    result = asyncio.run(svc.search("鸭科夫", "零号区", force_refresh=True))
    assert result["ok"] and not result["hits"]
    svc.mediawiki.search.assert_awaited_once_with(ZH, "零号区", limit=8)
    row = runtime.store.fetchone("SELECT expires_at - fetched_at AS ttl FROM wiki_cache WHERE source_id = ?", (ZH.source_id,))
    assert 0 < row["ttl"] <= 300


def test_error_is_not_a_six_hour_empty_search(runtime):
    svc = runtime.service
    svc.mediawiki._request_json = AsyncMock(return_value={"error": {"code": "maxlag"}})
    result = asyncio.run(svc.search("鸭科夫", "信号塔任务怎么做"))
    assert result["all_sources_failed"] and not result["ok"] and "暂时不可用" in result["error"]
    assert result["query_variants"] == ["任务/信号塔"]
    assert runtime.store.stats()["total_entries"] == 0
    assert "maxlag" in runtime.store.recent_misses()[0]["reason"]
    svc.mediawiki._request_json = AsyncMock(return_value={"query": {"search": [{"title": "任务/信号塔"}]}})
    assert asyncio.run(svc.search("鸭科夫", "信号塔任务怎么做"))["count"] == 1


def test_bwiki_widgets_are_scoped_and_preserve_item_names_attributes_and_sources():
    html = """<div class="mw-parser-output"><h2>武器</h2>
    <ul class="gallery"><li><div class="gallerytext"><a>AK-47</a></div></li></ul>
    <div class="panel-body text-center"><strong><a title="地窖钥匙">地窖钥匙</a></strong></div>
    <div class="druid-infobox"><div class="druid-title">凭证</div>
    <div class="druid-row"><div>价格</div><div>2000</div></div></div>
    <div class="dd-archive"><div class="dd-kv"><span>重量</span><b>4.3 kg</b></div></div>
    <div class="dd-sources"><div class="dd-source">敌人：矮鸭</div></div>
    <div class="basicAttributes"><div class="th">基础属性</div>
    <div class="td"><span>生命</span><span>190</span></div>
    <div class="td"><span>区域</span><span>全部仓库区域</span></div></div>
    <p>正常正文</p><script>ignored()</script></div>"""
    md, truncated = html_to_markdown(html, source_id=ZH.source_id)
    assert not truncated and "ignored" not in md
    for value in ("AK-47", "地窖钥匙", "凭证", "2000", "4.3 kg", "敌人：矮鸭", "| 生命 | 190 |", "全部仓库区域", "正常正文"):
        assert md.count(value) == 1
    assert "AK-47" not in html_to_markdown(html, source_id="other:bwiki")[0]


def test_real_client_page_normalization_section_and_cache(runtime):
    svc = runtime.service
    target = "J-Lab一级凭证"
    toc = [{"index": "2", "line": "获取"}]
    svc.mediawiki._request_json = AsyncMock(side_effect=[
        {"parse": {"title": target, "sections": toc}},
        {"parse": {"title": target, "text": '<div class="dd-sources"><div class="dd-source">商店：小明</div></div>'}},
    ])
    page = asyncio.run(svc.get_page("鸭科夫", "鸭科夫JLab一级凭证在哪刷", section="获取"))
    assert page["ok"] and page["title"] == target and "商店：小明" in page["content_markdown"]
    assert page["resolved_from_query"].startswith("鸭科夫") and page["url"].startswith(ZH.page_base)
    assert svc.mediawiki._request_json.await_args.args[1]["section"] == "2"
    assert asyncio.run(svc.get_page("Duckov", target, section="获取"))["cached"]
    assert svc.mediawiki._request_json.await_count == 2


def test_dashboard_search_allows_pinned_source_and_language(tmp_path: Path):
    reset_hub()
    rt = GameWikiRuntime(tmp_path)
    rt.start()
    try:
        rt.service.mediawiki.search = AsyncMock(return_value=[{"source_id": EN.source_id, "title": "Farm Town"}])
        for opts in ({"lang": "en"}, {"source_id": EN.source_id}):
            result = asyncio.run(get_hub().panel.dispatch("GET", "/api/dynamics/wiki/search", query={
                "game": "鸭科夫", "q": "农场镇", **opts,
            }))
            assert result["queried_sources"] == [EN.source_id] and result["hits"][0]["title"] == "Farm Town"
        rt.service.mediawiki.search.assert_awaited_once_with(EN, "Farm Town", limit=8)
    finally:
        asyncio.run(rt.astop())
        reset_hub()


@pytest.mark.parametrize("limit", [1, 5])
def test_exact_english_title_beats_chinese_body_mention_even_with_limit_one(runtime, limit):
    svc = runtime.service
    loose = [{"source_id": ZH.source_id, "title": t} for t in ("成就", "其他", "杂项")]
    exact = {"source_id": EN.source_id, "title": "Ground Zero"}
    svc.mediawiki.search = AsyncMock(side_effect=[loose[:limit], [exact]])
    result = asyncio.run(svc.search("Escape from Duckov", "Ground Zero", limit=limit))
    assert result["hits"][0] == exact and result["count"] <= limit
    assert result["queried_sources"] == [ZH.source_id, EN.source_id]
    assert result["matched_query"] == "Ground Zero"


@pytest.mark.parametrize("status", [429, 503, 567])
def test_server_cooldown_is_shared_by_search_and_parse_without_affecting_other_domains(runtime, status):
    svc = runtime.service
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "wiki.biligame.com":
            return httpx.Response(status, headers={"Retry-After": "45"})
        if request.url.params["action"] == "parse":
            assert request.url.params["page"] == "Lordon"
            return httpx.Response(200, json={"parse": {"title": "Lordon", "text": "<p>Warehouse Area</p>"}})
        return httpx.Response(200, json={"query": {"search": [{"title": "Lordon"}]}})

    async def run():
        svc.mediawiki._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        found = await svc.search("鸭科夫", "劳登在哪")
        assert found["ok"] and found["warnings"] and found["hits"][0]["title"] == "Lordon"
        pinned = await svc.get_page("鸭科夫", "劳登", source_id=ZH.source_id)
        assert not pinned["ok"] and pinned["rate_limited"] and 40 < pinned["retry_after_sec"] <= 45
        page = await svc.get_page("鸭科夫", "劳登")
        assert page["ok"] and page["source_id"] == EN.source_id and "Warehouse Area" in page["content_markdown"]
        assert calls == ["wiki.biligame.com", "escape-from-duckov.fandom.com", "escape-from-duckov.fandom.com"]

    asyncio.run(run())


def test_partial_source_failure_is_not_reported_as_missing(runtime):
    svc = runtime.service
    svc.mediawiki.search = AsyncMock(side_effect=[RuntimeError("暂不可用"), []])
    res = asyncio.run(svc.search("鸭科夫", "地窖钥匙在哪刷"))
    assert not res["ok"] and not res["all_sources_failed"] and "部分" in res["error"]
    assert res["query_variants"] == ["地窖钥匙"]
    assert svc.mediawiki.search.await_args.args[1] == "Cellar Key"
    assert english_title("地窖钥匙扣") == "地窖钥匙扣"
    assert english_title("仓库区钥匙卡") == "仓库区钥匙卡"
    svc.mediawiki._request_json = AsyncMock(return_value={"error": {"code": "maxlag"}})
    page = asyncio.run(svc.get_page("鸭科夫", "劳登", source_id=ZH.source_id))
    assert not page["ok"] and page["source_error"] and "暂时不可用" in page["error"]
    assert svc.cache.stats()["active_entries"] == 1  # only the valid Fandom empty response


def test_english_fallback_preserves_english_title_and_translates_section(runtime):
    svc = runtime.service
    assert duckov_terms("J-Lab Research Facility", DUCKOV.aliases) == ["J-Lab Research Facility"]
    svc.mediawiki.get_page = AsyncMock(side_effect=[
        RuntimeError("temporary outage"),
        {"ok": True, "source_id": EN.source_id, "title": "Lv.1 J-Lab Certificate", "section": "Locations"},
    ])
    page = asyncio.run(svc.get_page("鸭科夫", "J-Lab 1级凭证", section="获取"))
    assert page["section"] == "Locations"
    assert svc.mediawiki.get_page.await_args.args == (EN, "Lv.1 J-Lab Certificate")
    assert svc.mediawiki.get_page.await_args.kwargs["section"] == "Locations"


def test_fresh_full_page_supports_search_and_sections_without_network(runtime):
    svc = runtime.service
    svc.mediawiki.search = AsyncMock(side_effect=AssertionError("network"))
    svc.mediawiki.get_page = AsyncMock(side_effect=AssertionError("network"))
    body = "## 介绍\n\n地窖钥匙\n\n## 获取\n\n### 敌人\n炸弹狂人\n\n## 用途\n打开地窖"
    runtime.store.set_json("page:duckov:bwiki:地窖钥匙:sec=:max=6000", game_id="duckov", source_id=ZH.source_id,
                           kind="page", payload={"ok": True, "title": "地窖钥匙", "content_markdown": body,
                           "source_id": ZH.source_id, "truncated": False}, ttl_seconds=600)
    for limit in (1, 5, 8):
        result = asyncio.run(svc.search("鸭科夫", "地窖钥匙在哪刷", limit=limit))
        assert result["cached"] and result["count"] == 1 and "炸弹狂人" in result["hits"][0]["snippet"]
    article = asyncio.run(svc.get_page("Duckov", "地窖钥匙", section="获取"))
    assert article["cached"] and article["section"] == "获取"
    assert article["content_markdown"] == "## 获取\n\n### 敌人\n炸弹狂人"
    svc.mediawiki.get_page.assert_not_awaited()
    svc.mediawiki.search.assert_not_awaited()
    svc.mediawiki.search = AsyncMock(return_value=[{"title": "地窖钥匙", "source_id": ZH.source_id}])
    live = asyncio.run(svc.search("鸭科夫", "地窖钥匙", force_refresh=True))
    assert not live["cached"] and svc.mediawiki.search.await_count == 1


def test_key_list_does_not_resolve_to_achievement(runtime):
    svc = runtime.service
    svc.mediawiki.search = AsyncMock(return_value=[
        {"title": t, "source_id": EN.source_id} for t in ("Master Key Recorded", "Key Case", "Cellar Key", "Mysterious Key X")
    ])
    result = asyncio.run(svc.search("鸭科夫", "钥匙", lang="en", limit=1))
    assert result["count"] == 1 and result["hits"][0]["title"] == "Cellar Key"


def test_command_snippets_prioritize_obtaining_items_and_task_steps():
    item = "### 地窖钥匙\n| 属性 | 数值 |\n| ID | 426 |\n## 获取\n- 炸弹狂人掉落\n## 用途\n打开地窖"
    task = "**杰夫**\n## 任务对话\n" + "一段很长的对话" * 36 + "\n## 任务要求\n- 平头螺丝刀 ×1\n## 任务目标\n- 修理信号塔"
    boss = "| 掉落 | [[file:malformed.png]] |\n### 基础属性\n| 生命 | 190 |\n| 区域 | 仓库区 |"
    assert article_snippet(item).startswith("炸弹狂人掉落；打开地窖")
    assert article_snippet(task).startswith("平头螺丝刀 ×1；修理信号塔")
    assert article_snippet(boss) == "生命：190；区域：仓库区"
