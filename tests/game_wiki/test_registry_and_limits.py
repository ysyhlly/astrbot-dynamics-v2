"""Offline regression tests for the Wiki registry, SDK and media provider boundaries."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from game_wiki import runtime
from game_wiki.defaults import parse_custom_games
from game_wiki.services.mediawiki_client import DomainRateLimiter, WikiRateLimitDeferred
from game_wiki.store.cache_keys import SourceKeys
from steam_monitor.runtime import match_wiki_games

from chat_dynamics.sdk import get_hub, reset_hub

ALPHA = {"id": "a", "name": "Alpha", "url": "https://alpha.example/"}
BETA = {"id": "b", "name": "Beta", "url": "https://beta.example/"}


@pytest.fixture
def wiki(tmp_path):
    reset_hub()
    rt = runtime.GameWikiRuntime(tmp_path)
    try:
        rt.start()
        yield rt
    finally:
        rt.stop()
        reset_hub()


def test_hidden_preset_appid_survives_sdk_publication_and_restart(wiki):
    raw = json.dumps([{**ALPHA, "steam_appid": 730}])
    wiki.update_config({"custom_wikis_json": raw, "enable_builtin_games": False})
    assert wiki.service.resolve_game("730").name == "Alpha"
    wiki.stop()
    reopened = runtime.GameWikiRuntime(wiki.data_dir)
    try:
        reopened.start()
        assert match_wiki_games([{"game_id": "730"}]) == [("a", "Alpha")]
        with pytest.raises(ValueError, match="730"):
            reopened.update_config({"enable_builtin_games": True})
        assert reopened.config["enable_builtin_games"] is False
    finally:
        reopened.stop()


@pytest.mark.parametrize("presets", [True, False])
@pytest.mark.parametrize("left, right", [
    ({"aliases": ["Ｂｅｔａ"]}, {}), ({"aliases": ["b"]}, {}),
    ({"steam_appid": "159"}, {"steam_appid": 159}), ({}, {"aliases": ["Ａｌｐｈａ"]}),
])
def test_registry_rejects_ambiguous_identities(presets, left, right):
    raw = json.dumps([{**ALPHA, **left}, {**BETA, **right}])
    with pytest.raises(ValueError, match="第 2 款游戏.*冲突"):
        parse_custom_games(raw, strict=True, allow_builtin_identity_collisions=not presets)


def test_recovery_preserves_valid_games_and_reports_malformed_entries(tmp_path):
    raw = json.dumps([{**ALPHA, "aliases": ["Beta"]}, {"name": "bad", "sources": 1}, BETA])
    rt = runtime.GameWikiRuntime(tmp_path, {"custom_wikis_json": raw})
    try:
        rt.start()
        sources = asyncio.run(get_hub().panel.dispatch("GET", "/api/dynamics/wiki/sources"))
        assert rt.service.resolve_game("Beta").game_id == "b"
        assert any("第 2 款游戏" in w and "sources" in w for w in sources["warnings"])
        assert any("第 3 款游戏" in w and "冲突" in w for w in sources["warnings"])
        assert rt.config["custom_wikis_json"] == raw
    finally:
        rt.stop()


def test_partial_registration_is_removed_on_failure(tmp_path, monkeypatch):
    def fail(handle, **kwargs):
        handle.register_api("GET", "/api/dynamics/wiki/sources", lambda: {})
        raise RuntimeError("startup interrupted")

    monkeypatch.setattr(runtime, "register_wiki_api", fail)
    rt = runtime.GameWikiRuntime(tmp_path)
    with pytest.raises(RuntimeError, match="interrupted"):
        rt.start()
    assert rt.handle is None
    assert not any(p["plugin_id"] == "game_wiki" for p in get_hub().get_capabilities_payload()["plugins"])
    assert not any(r.path.startswith("/api/dynamics/wiki/") for r in get_hub().panel.list_routes())


@pytest.mark.parametrize("first", ["wiki", "game_wiki"])
def test_editor_and_advanced_settings_share_the_same_registry_baseline(wiki, first):
    second = "game_wiki" if first == "wiki" else "wiki"
    raw = json.dumps([ALPHA])
    wiki.update_config({"custom_wikis_json": raw})
    latest = json.dumps([ALPHA, BETA])

    def post(name, body):
        return asyncio.run(get_hub().panel.dispatch("POST", f"/api/dynamics/{name}/config", body=body))

    assert post(first, {"config": {"custom_wikis_json": latest}, "expected_custom_wikis_json": raw})["ok"]
    assert post(second, {"custom_wikis_json": raw, "expected_custom_wikis_json": raw})["conflict"]
    assert post(second, {"config": {"custom_wikis_json": raw}})["conflict"]
    assert post(second, {"reset": True})["conflict"]
    assert post(second, {"default_max_chars": 3000})["ok"]
    assert wiki.config["custom_wikis_json"] == latest


def test_domain_queue_wait_counts_towards_foreground_cap():
    async def run():
        limiter = DomainRateLimiter()
        lock = limiter._lock_for("alpha.example")
        async with lock:
            with pytest.raises(WikiRateLimitDeferred):
                await asyncio.wait_for(limiter.acquire(ALPHA["url"], min_interval=0, max_wait_sec=0.01), 1)
        assert not limiter._last_req
        await limiter.acquire(ALPHA["url"], min_interval=0)
    asyncio.run(run())


@pytest.mark.parametrize("source", ["minecraft:zh", "minecraft:en"])
def test_title_case_and_redirect_cache_separate(wiki, source):
    async def fetch(src, title, **kwargs):
        return {"ok": True, "title": "Other" if title == "Redirect" else title, "content_markdown": title}

    wiki.service.mediawiki.get_page = AsyncMock(side_effect=fetch)
    for title in ("TestABC", "TestAbc", "Redirect", "redirect"):
        for cached in (False, True):
            result = asyncio.run(wiki.service.get_page("minecraft", title, source_id=source))
            assert result["content_markdown"] == title and result["cached"] is cached
    assert wiki.service.mediawiki.get_page.await_count == 4


def test_optional_mcp_stdio_list_and_offline_query(tmp_path):
    pytest.importorskip("mcp")
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client


    packages = Path(__file__).resolve().parents[2] / "packages"
    app = runtime.GameWikiRuntime(tmp_path)
    app.start(register_sdk=False)
    try:
        source = app.service.resolve_game("minecraft").sources[0]
        app.store.set_json(
            SourceKeys("minecraft", source).page("Fixture", "", 6000), game_id="minecraft",
            source_id=source.source_id, kind="page", ttl_seconds=300,
            payload={"ok": True, "title": "Fixture", "content_markdown": "offline-test"},
        )
    finally:
        app.stop()

    async def run():
        params = StdioServerParameters(
            command=sys.executable, cwd=packages,
            args=["-X", "utf8", "-B", "-m", "game_wiki.mcp_server", "--data-dir", str(tmp_path)],
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = await client.list_tools()
            assert {tool.name for tool in tools.tools} == {"wiki_list_sources", "wiki_search", "wiki_get_page"}
            listing = await client.call_tool("wiki_list_sources", {})
            assert "duckov" in str(listing.content)
            page = await client.call_tool("wiki_get_page", {
                "game": "minecraft", "title": "Fixture", "source_id": source.source_id,
            })
            assert "offline-test" in str(page.content)
            result = await client.call_tool("wiki_search", {"game": "duckov", "query": ""})
            assert "搜索关键词不能为空" in str(result.content)

    asyncio.run(asyncio.wait_for(run(), timeout=30))
