"""Offline boundary checks for wiki request sharing, cache fallback and routing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from game_wiki.services.singleflight import Flights
from game_wiki.services.wiki_service import GameWikiService
from game_wiki.store import wiki_cache

from chat_dynamics.services.tool_profiles import WIKI_TOOL_NAMES, requested_profiles

SOURCE = "duckov:bwiki"


@pytest.fixture
def cache():
    store = wiki_cache.WikiCacheStore(":memory:")
    try:
        yield store
    finally:
        store.close()


def test_orphaned_failure_is_consumed_and_same_key_can_retry():
    async def run():
        flights = Flights()
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            raise TimeoutError("offline")

        waiters = [asyncio.create_task(flights.run(("page",), fetch)) for _ in range(2)]
        await asyncio.wait_for(started.wait(), 2)
        for waiter in waiters:
            waiter.cancel()
        for waiter in waiters:
            with pytest.raises(asyncio.CancelledError):
                await waiter
        assert calls == 1
        flights.tasks[("page",)].add_done_callback(lambda _: finished.set())
        release.set()
        await asyncio.wait_for(finished.wait(), 2)
        assert not flights.tasks
        assert await flights.run(("page",), AsyncMock(return_value="retried")) == "retried"

    asyncio.run(run())


def test_page_flights_separate_budget_section_and_service(cache):
    async def run():
        release = asyncio.Event()
        ready = asyncio.Event()
        seen = []

        def make_service(name):
            async def fetch(source, title, *, section, max_chars):
                marker = (name, section, max_chars)
                seen.append(marker)
                if len(seen) == 4:
                    ready.set()
                await release.wait()
                return {"ok": True, "content_markdown": str(marker), "toc": [{"title": title}]}

            return GameWikiService(cache, dict, mediawiki=SimpleNamespace(get_page=fetch))

        a, b = make_service("a"), make_service("b")
        cases = [(a, "", 1000), (a, "", 1000), (a, "获取", 1000), (a, "", 2000), (b, "", 1000)]
        tasks = [
            asyncio.create_task(service.get_page(
                "鸭科夫", "钥匙", source_id=SOURCE, section=section, max_chars=cap, force_refresh=True,
            ))
            for service, section, cap in cases
        ]
        try:
            await asyncio.wait_for(ready.wait(), 2)
        finally:
            release.set()
            pages = await asyncio.gather(*tasks)
        assert len(seen) == 4
        for page, (service, section, cap) in zip(pages, cases, strict=True):
            assert page["content_markdown"] == str(("a" if service is a else "b", section, cap))
        pages[0]["toc"][0]["title"] = "changed"
        assert pages[1]["toc"][0]["title"] == "钥匙"

    asyncio.run(run())


def seed(cache, key, body, ttl):
    cache.set_json(
        key, game_id="duckov", source_id=SOURCE, kind="page", ttl_seconds=ttl,
        payload={"ok": True, "content_markdown": body, "truncated": False},
    )


def test_fresh_alternate_budget_wins_over_stale_exact_and_literal_titles(cache, monkeypatch):
    now = 10000
    monkeypatch.setattr(wiki_cache, "time", SimpleNamespace(time=lambda: now))
    prefix = f"page:{SOURCE}:a%_b:sec=:max="
    exact = prefix + "1000"
    body = "物品" * 900
    seed(cache, exact, "expired", 60)
    seed(cache, prefix + "3000", body, 120)
    seed(cache, prefix.replace("a%_b", "axxb") + "4000", "wrong title", 240)
    now += 60
    page, fresh = cache.get_page(exact, allow_stale=True)
    assert fresh and page["truncated"] and page["content_markdown"] == body[:1000]
    assert cache.get_page(prefix + "3000")[0]["content_markdown"] == body
    now += 60
    assert cache.get_page(exact) == (None, False)
    stale, fresh = cache.get_page(exact, allow_stale=True)
    assert not fresh and stale["content_markdown"] == body[:1000]


@pytest.mark.parametrize("budget", [1000, 2000])
def test_timeout_grace_is_exclusive_even_for_another_budget(cache, monkeypatch, budget):
    now = 10000
    monkeypatch.setattr(wiki_cache, "time", SimpleNamespace(time=lambda: now))
    seed(cache, f"page:{SOURCE}:钥匙:sec=:max={budget}", "原文", 60)
    client = SimpleNamespace(get_page=AsyncMock(side_effect=TimeoutError), search=AsyncMock())
    service = GameWikiService(cache, dict, mediawiki=client)

    async def lookup():
        return await service.get_page("鸭科夫", "钥匙", source_id=SOURCE, max_chars=1000)

    now += 60 + wiki_cache.STALE_GRACE_SECONDS - 1
    result = asyncio.run(lookup())
    assert result["ok"] and result["cached"] and result["stale"]
    now += 1
    result = asyncio.run(lookup())
    assert not result["ok"] and result["source_error"]
    assert client.get_page.await_count == 2
    client.search.assert_not_awaited()


@pytest.mark.parametrize(("text", "quote"), [
    ("收到", "鸭科夫的装备怎么合成"),
    ("毕业设计材料怎么获取", "鸭科夫"),
    ("怎么打", "毕业证申请材料"),
    ("requests 怎么用", ""),
    ("文件上传机制是什么", ""),
    ("办公软件的权限管理机制是什么", ""),
])
def test_non_game_question_does_not_request_game_wiki(text, quote):
    assert "wiki" not in requested_profiles(text, quote)


@pytest.mark.parametrize(("text", "quote"), [
    ("还有吗", "鸭科夫，帮我画个猫"),
    ("装备怎么合成", ""),
    ("这件材料怎么刷", ""),
])
def test_game_follow_up_only_requests_read_only_wiki(text, quote):
    assert requested_profiles(text, quote) == {"wiki": WIKI_TOOL_NAMES}
