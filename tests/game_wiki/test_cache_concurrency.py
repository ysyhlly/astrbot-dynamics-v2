"""Offline service-level concurrency and cache recovery regressions."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from game_wiki.runtime import GameWikiRuntime
from game_wiki.store.wiki_cache import STALE_GRACE_SECONDS

SOURCE = "duckov:bwiki"
TITLE = "地窖钥匙"
BODY = "钥匙" * 1600 + "\n## 获取\n" + "掉落" * 800


@pytest.fixture
def runtime(tmp_path):
    rt = GameWikiRuntime(tmp_path)
    rt.start(register_sdk=False)
    rt.service.mediawiki.search = AsyncMock(side_effect=OSError("offline"))
    rt.service.mediawiki.get_page = AsyncMock(side_effect=OSError("offline"))
    try:
        yield rt
    finally:
        rt.stop()


def page():
    return {"ok": True, "source_id": SOURCE, "title": TITLE, "content_markdown": BODY, "truncated": False}


@pytest.mark.parametrize("operation", ["get_page", "search"])
def test_concurrent_requests_survive_waiter_cancellation(runtime, operation):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return page() if operation == "get_page" else [{"title": TITLE, "source_id": SOURCE}]

        service = runtime.service
        mock = getattr(service.mediawiki, operation)
        mock.side_effect = delayed

        def request():
            return getattr(service, operation)("鸭科夫", TITLE, source_id=SOURCE, force_refresh=True)

        leader = asyncio.create_task(request())
        await asyncio.wait_for(started.wait(), 2)
        others = [asyncio.create_task(request()) for _ in range(10)]
        await asyncio.sleep(0)
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        release.set()
        results = await asyncio.gather(*others)
        assert all(r["ok"] for r in results)
        assert mock.await_count == 1 and not service._flights.tasks
        if operation == "search":
            results[0]["hits"][0]["title"] = "changed"
            assert results[1]["hits"][0]["title"] == TITLE
        await request()
        assert mock.await_count == 2

    asyncio.run(run())


def test_complete_page_supports_smaller_budget_and_late_section(runtime):
    async def run():
        svc = runtime.service
        mock = svc.mediawiki.get_page
        mock.side_effect = [page(), OSError("offline")]
        first = await svc.get_page("鸭科夫", TITLE, source_id=SOURCE, max_chars=9900)
        short = await svc.get_page("鸭科夫", TITLE, source_id=SOURCE, max_chars=1200)
        section = await svc.get_page("鸭科夫", TITLE, source_id=SOURCE, section="获取", max_chars=1000)
        assert short["cached"] and short["truncated"] and short["content_markdown"] == BODY[:1200]
        assert section["cached"] and section["truncated"] and section["content_markdown"].startswith("## 获取")
        again = await svc.get_page("鸭科夫", TITLE, source_id=SOURCE, max_chars=9900)
        assert again["content_markdown"] == first["content_markdown"] == BODY
        assert mock.await_count == 1
        fallback = await svc.get_page("鸭科夫", TITLE, source_id=SOURCE, force_refresh=True)
        assert mock.await_count == 2 and fallback["cached"] and not fallback["stale"]

    asyncio.run(run())


def test_restart_grace_stale_search_page_and_manual_prune(runtime):
    store = runtime.store
    for key, kind, value in [
        (f"page:{SOURCE}:{TITLE}:sec=:max=8000", "page", page()),
        (f"search:{SOURCE}:{TITLE}:8", "search", [{"title": TITLE, "source_id": SOURCE}]),
        ("old", "page", page()),
    ]:
        store.set_json(key, game_id="duckov", source_id=SOURCE, kind=kind, payload=value, ttl_seconds=60)
    store.execute("UPDATE wiki_cache SET expires_at=?", (time.time() - 90,))
    store.execute("UPDATE wiki_cache SET expires_at=? WHERE cache_key='old'", (time.time() - STALE_GRACE_SECONDS - 1,))
    assert store.get_json("old", allow_stale=True) == (None, False)
    runtime.stop()
    runtime.start(register_sdk=False)
    assert store.stats()["total_entries"] == 2 and not store.stats()["active_entries"]
    svc = runtime.service
    article = asyncio.run(svc.get_page("鸭科夫", TITLE, source_id=SOURCE, max_chars=1000))
    search = asyncio.run(svc.search("鸭科夫", TITLE, source_id=SOURCE))
    assert article["cached"] and article["stale"] and article["content_markdown"] == BODY[:1000]
    assert search["cached"] and search["stale"] and search["hits"][0]["stale"]
    assert store.prune_expired() == 2
    assert not asyncio.run(svc.get_page("鸭科夫", TITLE, source_id=SOURCE))["ok"]


def test_flight_registry_is_bounded_and_closed():
    from game_wiki.services.singleflight import Flights

    async def run():
        flights = Flights(limit=1)
        started = asyncio.Event()

        async def wait():
            started.set()
            await asyncio.Event().wait()

        request = asyncio.create_task(flights.run(("a",), wait))
        await asyncio.wait_for(started.wait(), 2)
        assert await flights.run(("b",), AsyncMock(return_value=42)) == 42
        assert list(flights.tasks) == [("a",)]
        await flights.close()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not flights.tasks

    asyncio.run(run())


def test_incomplete_or_wrong_section_cache_does_not_supply_short_page(runtime):
    for section, truncated in [("获取", False), ("", True)]:
        runtime.store.set_json(
            f"page:{SOURCE}:{TITLE}:sec={section}:max=9000", game_id="duckov", source_id=SOURCE,
            kind="page", payload={**page(), "truncated": truncated}, ttl_seconds=60,
        )
    result = asyncio.run(runtime.service.get_page("鸭科夫", TITLE, source_id=SOURCE, max_chars=1000))
    assert not result["ok"]
    runtime.service.mediawiki.get_page.assert_awaited_once()
