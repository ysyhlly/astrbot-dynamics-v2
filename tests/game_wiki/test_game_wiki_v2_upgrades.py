"""Tests for game_wiki v2 upgrades: ConfigSchemaManager API, SSRF, client cleanup, Liquipedia timeout guard."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from game_wiki.defaults import WikiSourceSpec, is_safe_public_http_url, parse_custom_games
from game_wiki.runtime import GameWikiRuntime
from game_wiki.services.mediawiki_client import DomainRateLimiter, MediaWikiClient, WikiRateLimitDeferred
from game_wiki.services.spire_codex_client import SpireCodexClient

from chat_dynamics.sdk import get_hub, reset_hub


def test_game_wiki_config_console_contract_and_aliases(tmp_path: Path) -> None:
    reset_hub()
    rt = GameWikiRuntime(tmp_path)
    rt.start(register_sdk=True)
    try:
        hub = get_hub()
        routes = {(r.method, r.path): r for r in hub.panel.list_routes()}
        for prefix in ("/api/dynamics/wiki", "/api/dynamics/game_wiki"):
            assert ("GET", f"{prefix}/config") in routes
            assert ("POST", f"{prefix}/config") in routes
            assert ("POST", f"{prefix}/config/reset") in routes

        # GET returns full ConfigSchemaManager contract + top-level flat keys for SchemaTabRenderer
        initial = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/wiki/config"))
        assert initial["ok"] is True
        assert initial["status"] == "ok"
        assert initial["version"] == "2.0"
        assert initial["total_keys"] == 10
        assert initial["config"]["max_query_variants"] == 3
        assert isinstance(initial["groups"], list) and len(initial["groups"]) == 1
        assert initial["groups"][0]["id"] == "wiki_general"
        assert initial["config"]["default_max_chars"] == 6000
        assert initial["values"]["default_max_chars"] == 6000
        assert initial["defaults"]["default_max_chars"] == 6000
        assert initial["default_max_chars"] == 6000
        assert initial["modified_keys"] == []
        assert "default_max_chars" in initial["schema"]

        # POST via alias with ConfigConsoleView payload shape clamps & persists
        updated = asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/game_wiki/config",
                body={"config": {"default_max_chars": 99999, "enable_esports_liquipedia": False}},
            )
        )
        assert updated["ok"] is True
        assert updated["config"]["default_max_chars"] == 20000
        assert updated["config"]["enable_esports_liquipedia"] is False
        assert set(updated["modified_keys"]) == {"default_max_chars", "enable_esports_liquipedia"}

        # POST /config/reset restores defaults
        after_reset = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/game_wiki/config/reset", body={"group_id": "wiki_general"})
        )
        assert after_reset["ok"] is True
        assert after_reset["config"]["default_max_chars"] == 6000
        assert after_reset["config"]["enable_esports_liquipedia"] is True
        assert after_reset["modified_keys"] == []

        # POST /config with reset=True also works (steam_monitor compatibility)
        asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/wiki/config", body={"page_cache_ttl_hours": 48}))
        after_flag_reset = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/wiki/config", body={"reset": True})
        )
        assert after_flag_reset["config"]["page_cache_ttl_hours"] == 24
        assert after_flag_reset["modified_keys"] == []
    finally:
        rt.stop()
        reset_hub()


def test_ssrf_protection_in_custom_wikis_and_mediawiki_client() -> None:
    unsafe_urls = [
        "http://localhost/api.php",
        "http://127.0.0.1:8080/api.php",
        "http://0.0.0.0/api.php",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/api.php",
        "http://172.16.0.1/api.php",
        "http://192.168.1.10/api.php",
        "http://[::1]/api.php",
        "http://[::ffff:127.0.0.1]/api.php",
        "http://0x7f000001/api.php",
        "http://2130706433/api.php",
        "http://internal.service.local/api.php",
        "file:///etc/passwd",
        "ftp://wiki.example.com/api.php",
        "javascript:alert(1)",
    ]
    for bad in unsafe_urls:
        assert is_safe_public_http_url(bad) is False, f"Expected unsafe URL to be blocked: {bad}"

    assert is_safe_public_http_url("https://terraria.wiki.gg/api.php") is True
    assert is_safe_public_http_url("https://prts.wiki/api.php") is True

    raw_custom = json.dumps(
        [
            {
                "id": "bad_local",
                "name": "Local SSRF",
                "sources": [{"api_url": "http://127.0.0.1:8080/api.php"}],
            },
            {
                "id": "bad_meta",
                "name": "Metadata SSRF",
                "sources": [{"api_url": "http://169.254.169.254/latest/api.php"}],
            },
            {
                "id": "good_game",
                "name": "Good Game",
                "aliases": ["gg"],
                "sources": [
                    {"api_url": "http://10.0.0.2/api.php"},
                    {"api_url": "https://goodgame.wiki.gg/api.php", "page_base": "https://goodgame.wiki.gg/wiki/"},
                ],
            },
        ]
    )
    parsed = parse_custom_games(raw_custom)
    assert len(parsed) == 1
    assert parsed[0].game_id == "good_game"
    assert len(parsed[0].sources) == 1
    assert parsed[0].sources[0].api_url == "https://goodgame.wiki.gg/api.php"

    # MediaWikiClient._request_json also blocks SSRF directly
    async def _check_client_ssrf() -> None:
        client = MediaWikiClient(lambda: "")
        try:
            bad_src = WikiSourceSpec(
                source_id="evil:local",
                label="Evil Local",
                lang="en",
                api_url="http://127.0.0.1:6379/api.php",
                page_base="http://127.0.0.1:6379/",
            )
            with pytest.raises(ValueError, match="私有|保留|本地"):
                await client._request_json(bad_src, {"action": "query"})
        finally:
            await client.aclose()

    asyncio.run(_check_client_ssrf())


def test_proxy_change_closes_previous_httpx_client(tmp_path: Path) -> None:
    async def _run() -> None:
        proxy_state = {"url": ""}
        mw = MediaWikiClient(lambda: proxy_state["url"])
        c1 = await mw._ensure_client()
        assert c1.is_closed is False
        assert await mw._ensure_client() is c1

        proxy_state["url"] = "http://127.0.0.1:7890"
        c2 = await mw._ensure_client()
        assert c2 is not c1
        assert c1.is_closed is True
        assert c2.is_closed is False
        await mw.aclose()
        assert c2.is_closed is True

        # Also verify SpireCodexClient closes previous client on proxy change
        rt = GameWikiRuntime(tmp_path)
        rt.store.init()
        codex = SpireCodexClient(rt.store, lambda: proxy_state["url"], lambda: 3600.0)
        sc1 = await codex._ensure_client()
        proxy_state["url"] = ""
        sc2 = await codex._ensure_client()
        assert sc2 is not sc1
        assert sc1.is_closed is True
        await codex.aclose()
        rt.stop()

    asyncio.run(_run())


def test_liquipedia_foreground_timeout_guard_fast_fails_or_uses_stale_cache(tmp_path: Path) -> None:
    async def _run() -> None:
        limiter = DomainRateLimiter()
        url = "https://liquipedia.net/counterstrike/api.php"
        # First parse succeeds immediately
        t0 = time.monotonic()
        await limiter.acquire(url, min_interval=2.2, parse_interval=30.5, is_parse=True, max_wait_sec=6.0)
        assert (time.monotonic() - t0) < 1.0

        # Immediate second parse requires ~30.5s > 6.0s -> fast-fail with WikiRateLimitDeferred
        t1 = time.monotonic()
        with pytest.raises(WikiRateLimitDeferred) as exc_info:
            await limiter.acquire(url, min_interval=2.2, parse_interval=30.5, is_parse=True, max_wait_sec=6.0)
        assert (time.monotonic() - t1) < 1.0
        assert exc_info.value.wait_sec > 20.0

        # Wire GameWikiService with a rate-limited MediaWiki stub
        rt = GameWikiRuntime(tmp_path)
        rt.start(register_sdk=False)

        class _RateLimitedMW:
            async def search(self, source: WikiSourceSpec, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
                _ = (source, query, limit)
                raise WikiRateLimitDeferred("liquipedia.net", 28.4)

            async def get_page(
                self, source: WikiSourceSpec, title: str, *, section: str = "", max_chars: int = 6000
            ) -> dict[str, Any]:
                _ = (source, title, section, max_chars)
                raise WikiRateLimitDeferred("liquipedia.net", 28.4)

            async def aclose(self) -> None:
                return None

        rt.service.mediawiki = _RateLimitedMW()  # type: ignore[assignment]

        # 1) Without stale cache -> clean fast-fail response
        res_fail = await rt.service.get_page("cs", "Natus Vincere", source_id="cs:liquipedia")
        assert res_fail["ok"] is False
        assert res_fail["rate_limited"] is True
        assert res_fail["retry_after_sec"] > 20.0
        assert "频控" in res_fail["error"]

        # 2) With stale cache entry -> returns stale entry immediately instead of blocking
        ckey = "page:cs:liquipedia:natus vincere:sec=:max=6000"
        rt.store.execute(
            "INSERT INTO wiki_cache(cache_key, game_id, source_id, kind, payload_json, fetched_at, expires_at, hits) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (
                ckey,
                "cs",
                "cs:liquipedia",
                "page",
                json.dumps(
                    {
                        "ok": True,
                        "source_id": "cs:liquipedia",
                        "source_label": "Liquipedia Counter-Strike (电竞)",
                        "title": "Natus Vincere",
                        "content_markdown": "## Natus Vincere\nCached roster.",
                        "truncated": False,
                    },
                    ensure_ascii=False,
                ),
                time.time() - 7200,
                time.time() - 3600,  # expired (stale)
            ),
        )
        res_stale = await rt.service.get_page("cs", "Natus Vincere", source_id="cs:liquipedia")
        assert res_stale["ok"] is True
        assert res_stale["cached"] is True
        assert res_stale["stale"] is True
        assert res_stale["rate_limited"] is True
        assert "Natus Vincere" in res_stale["content_markdown"]
        rt.stop()

    asyncio.run(_run())
