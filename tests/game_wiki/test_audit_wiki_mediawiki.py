"""K02, K03, K05, K07 and K13 through the service and synthetic MediaWiki responses."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from game_wiki.api import register_wiki_api
from game_wiki.services import GameWikiService, mediawiki_client
from game_wiki.store import WikiCacheStore


@pytest.fixture
def service():
    store = WikiCacheStore(":memory:")
    svc = GameWikiService(store, dict)
    svc.mediawiki._ensure_client = AsyncMock(side_effect=AssertionError("unexpected HTTP"))
    try:
        yield svc
    finally:
        asyncio.run(svc.aclose())
        store.close()


@pytest.mark.parametrize("numeric_first", [False, True])
def test_liquipedia_name_can_resume_after_one_parse_cooldown(service, monkeypatch, numeric_first):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(mediawiki_client, "time", SimpleNamespace(monotonic=lambda: clock.now))
    calls = []

    def respond(request):
        params = request.url.params
        assert params["action"] == "parse"
        calls.append((params["page"], params.get("section")))
        if "section" not in params:
            return httpx.Response(200, json={"parse": {"sections": [{"index": "2", "line": "Roster"}]}})
        return httpx.Response(200, json={"parse": {"text": "<p>Player list</p>"}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            service.mediawiki._ensure_client = AsyncMock(return_value=client)

            async def read(section):
                return await service.get_page("cs2", "NAVI", source_id="cs:liquipedia", section=section)

            first = await read("Roster")
            assert first["rate_limited"] and first["retry_after_sec"] == 30.5
            assert (await read("Roster"))["rate_limited"]
            assert calls == [("NAVI", None)]
            clock.now += 31
            if numeric_first:
                assert (await read("2"))["content_markdown"] == "Player list"
                clock.now += 31
            named = await read("Roster")
            assert named["ok"] and named["content_markdown"] == "Player list"
            assert calls[1:] and all(call == ("NAVI", "2") for call in calls[1:])
            clock.now += 31
            by_number = await read("2")
            assert by_number["ok"] and by_number["content_markdown"] == named["content_markdown"]
            assert all(section == "2" for _, section in calls[1:])

    asyncio.run(run())


@pytest.mark.parametrize("section", ["4", "不存在"])
def test_absent_section_is_terminal_even_when_toc_empty(service, section):
    calls = []

    async def respond(source, params, **kwargs):
        calls.append(params["action"])
        if params["action"] == "query":
            return {"query": {"search": [{"title": "B"}]}}
        if params["action"] == "opensearch":
            return ["A", []]
        if params["page"] == "B":
            return {"parse": {"title": "B", "text": "<p>另一篇文章</p>"}}
        if "section" in params:
            return {"error": {"code": "nosuchsection", "info": "Section missing"}}
        return {"parse": {"title": "A", "sections": []}}

    service.mediawiki._request_json = respond
    result = asyncio.run(service.get_page("三角洲", "A", section=section))
    assert not result["ok"] and result["section_not_found"]
    assert result["title"] == "A" and section in result["error"] and "章节" in result["error"]
    assert not result.get("not_found") and calls == ["parse"]


def test_only_missing_title_allows_fuzzy_lookup_and_second_page_keeps_section_error(service):
    async def run():
        mw = service.mediawiki
        mw.search = AsyncMock(return_value=[{"title": "B", "source_id": "delta_force:bwiki"}])
        mw._request_json = AsyncMock(side_effect=[
            {"error": {"code": "invalidtitle", "info": "invalid"}},
            {"error": {"code": "missingtitle"}},
            {"error": {"code": "nosuchsection"}},
            {"error": {"code": "missingtitle"}},
            {"parse": {"title": "B", "text": "<p>正文</p>"}},
        ])
        assert not (await service.get_page("三角洲", "bad", section="2"))["ok"]
        mw.search.assert_not_awaited()
        absent = await service.get_page("三角洲", "A", section="2")
        assert not absent["ok"] and absent["section_not_found"] and absent["title"] == "B"
        found = await service.get_page("三角洲", "A", section="3")
        assert found["ok"] and found["title"] == "B" and found["resolved_from_query"] == "A"
        assert found["content_markdown"] == "正文"

    asyncio.run(run())


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize(("term", "number"), [("技能", "2"), ("升级", "1"), ("技", None)])
def test_title_precedence_and_unambiguous_substrings_match_cold_and_warm(service, warm, term, number):
    toc = [{"index": "1", "line": "技能升级"}, {"index": "2", "line": "技能"}]
    rows = {"1": "<h2>技能升级</h2><p>费用</p>", "2": "<h2>技能</h2><p>数值</p>"}
    calls = []

    async def respond(source, params, **kwargs):
        calls.append(params.get("section"))
        part = rows[params["section"]] if "section" in params else "".join(rows.values())
        return {"parse": {"title": "干员", "sections": toc, "text": part}}

    service.mediawiki._request_json = respond

    async def read(section=""):
        return await service.get_page("鸭科夫", "干员", source_id="duckov:bwiki", section=section)

    if warm:
        assert asyncio.run(read())["ok"]
        calls.clear()
    result = asyncio.run(read(term))
    if number:
        assert result["ok"] and result["cached"] == warm
        assert result["content_markdown"] == ("## 技能\n\n数值" if number == "2" else "## 技能升级\n\n费用")
    else:
        assert not result["ok"] and result["ambiguous_section"]
        assert [entry["index"] for entry in result["toc"]] == ["1", "2"]
    assert calls == ([] if warm else [None, number] if number else [None])


@pytest.mark.parametrize("failure", [TimeoutError(), {"error": {"code": "maxlag"}}, ["A", None], ["A", [None]]])
def test_opensearch_failure_is_retryable_not_a_cached_miss(service, failure):
    mw = service.mediawiki
    empty = {"query": {"search": []}}
    mw._request_json = AsyncMock(side_effect=[empty, failure, empty, ["武器", ["武器"]]])

    async def search():
        return await service.search("三角洲", "武器")

    first = asyncio.run(search())
    assert not first["ok"] and first["all_sources_failed"] and first["warnings"]
    assert service.cache.stats()["total_entries"] == 0
    assert service.cache.recent_misses()[0]["reason"].startswith("source_error:")
    second = asyncio.run(search())
    assert second["ok"] and second["hits"][0]["title"] == "武器" and not second["cached"]
    assert asyncio.run(search())["cached"] and mw._request_json.await_count == 4


def test_valid_empty_search_can_be_cached_and_partial_search_has_warning(service):
    service.mediawiki._request_json = AsyncMock(side_effect=[
        {"query": {"search": []}}, ["空白", []],
        {"query": {"search": [{"title": "弓箭"}]}}, TimeoutError(),
    ])
    empty = asyncio.run(service.search("三角洲", "空白"))
    assert empty["ok"] and not empty["hits"] and not empty["warnings"]
    assert asyncio.run(service.search("三角洲", "空白"))["cached"]
    assert service.cache.recent_misses()[0]["reason"] == "no_hit"
    partial = asyncio.run(service.search("三角洲", "弓"))
    assert partial["ok"] and partial["hits"][0]["title"] == "弓箭"
    assert partial["warnings"] and not partial["all_sources_failed"]


def test_full_toc_and_total_markdown_budget_reach_public_service(service):
    toc = [{"index": str(i), "line": f"章节{i}"} for i in range(1, 55)]
    service.mediawiki._request_json = AsyncMock(return_value={"parse": {
        "title": "手册", "sections": toc, "text": "<p>" + "字" * 2000 + "</p>",
    }})
    page = asyncio.run(service.get_page("三角洲", "手册", max_chars=1500))
    assert page["ok"] and page["truncated"]
    assert len(page["toc"]) == 54 and page["toc"][-1]["title"] == "章节54"
    assert "截断" in page["content_markdown"] and len(page["content_markdown"]) <= 1500


def test_read_api_passes_requested_budget_and_reuses_complete_toc(service):
    handlers = {}

    def register(method, path, handler, **kwargs):
        handlers[method, path] = handler

    handle = SimpleNamespace(register_api=register, register_schema_tab=lambda *args, **kwargs: None)
    register_wiki_api(handle, store=service.cache, service=service, get_config=dict, update_config=dict)
    service.mediawiki._request_json = AsyncMock(return_value={"parse": {
        "title": "手册", "sections": [{"index": str(i), "line": f"节{i}"} for i in range(1, 55)],
        "text": "<p>" + "字" * 2500 + "</p>",
    }})
    read = handlers["GET", "/api/dynamics/wiki/page"]
    for cap in (1500, 5000, 1500):
        result = asyncio.run(read(query={"game": "三角洲", "title": "手册", "max_chars": str(cap)}))
        assert len(result["content_markdown"]) <= cap and result["truncated"] == (cap == 1500)
        assert len(result["toc"]) == 54
    assert service.mediawiki._request_json.await_count == 2


def test_cached_full_article_uses_named_toc_for_other_mediawiki_sources(service):
    service.mediawiki._request_json = AsyncMock(return_value={"parse": {
        "sections": [{"index": "1", "line": "技能升级"}, {"index": "2", "line": "技能"}],
        "text": "<h2>技能升级</h2><p>费用</p><h2>技能</h2><p>数值</p>",
    }})
    assert asyncio.run(service.get_page("三角洲", "角色"))["ok"]
    exact = asyncio.run(service.get_page("三角洲", "角色", section="技能"))
    assert exact["cached"] and exact["section_title"] == "技能" and "费用" not in exact["content_markdown"]
    ambiguous = asyncio.run(service.get_page("三角洲", "角色", section="技"))
    assert not ambiguous["ok"] and len(ambiguous["candidates"]) == 2
    service.mediawiki._request_json.assert_awaited_once()


def test_complete_refresh_supersedes_an_older_cached_section(service):
    toc = [{"index": "1", "line": "技能"}]
    service.mediawiki._request_json = AsyncMock(side_effect=[
        {"parse": {"sections": toc}},
        {"parse": {"revid": 1, "text": "<h2>技能</h2><p>旧版</p>"}},
        {"parse": {"revid": 2, "text": "<h2>技能</h2><p>新版</p>", "sections": toc}},
    ])

    async def run():
        old = await service.get_page("三角洲", "角色", section="技能")
        assert old["revid"] == 1
        full = await service.get_page("三角洲", "角色", force_refresh=True, max_chars=20000)
        assert full["revid"] == 2
        section = await service.get_page("三角洲", "角色", section="技能")
        assert section["cached"] and section["revid"] == 2 and "新版" in section["content_markdown"]
        assert service.mediawiki._request_json.await_count == 3

    asyncio.run(run())


def test_short_budget_applies_to_fresh_and_cached_markdown_including_old_entries(service):
    service.mediawiki._request_json = AsyncMock(return_value={"parse": {"text": "<p>" + "长" * 2000 + "</p>"}})
    page = asyncio.run(service.get_page("三角洲", "小预算", max_chars=250))
    assert page["ok"] and page["truncated"] and len(page["content_markdown"]) <= 250
    service.cache.set_json(
        "page:delta_force:bwiki:存量:sec=:max=1500", game_id="delta_force", source_id="delta_force:bwiki",
        kind="page", ttl_seconds=3600,
        payload={"ok": True, "title": "存量", "content_markdown": "旧" * 1542, "truncated": True},
    )
    old = asyncio.run(service.get_page("三角洲", "存量", max_chars=1500))
    assert old["cached"] and old["truncated"] and len(old["content_markdown"]) <= 1500
    service.mediawiki._request_json.assert_awaited_once()
