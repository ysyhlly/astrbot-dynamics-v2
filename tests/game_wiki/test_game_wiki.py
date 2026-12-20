"""Unit tests for game_wiki plugin (built-in registry, HTML cleaner, caching, Spire Codex, SDK Schema Tab)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from game_wiki.defaults import DEFAULT_GAMES, WikiSourceSpec
from game_wiki.main import GameWikiPlugin
from game_wiki.runtime import GameWikiRuntime
from game_wiki.services.html_cleaner import html_to_markdown

from chat_dynamics.sdk import get_hub, reset_hub


class _FakeMediaWiki:
    def __init__(self) -> None:
        self.search_calls: list[tuple[str, str]] = []
        self.page_calls: list[tuple[str, str, str]] = []
        self.search_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.page_map: dict[tuple[str, str, str], dict[str, Any]] = {}

    async def search(self, source: WikiSourceSpec, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        self.search_calls.append((source.source_id, query))
        return (self.search_map.get((source.source_id, query)) or [])[:limit]

    async def get_page(
        self, source: WikiSourceSpec, title: str, *, section: str = "", max_chars: int = 6000
    ) -> dict[str, Any]:
        _ = max_chars
        self.page_calls.append((source.source_id, title, section))
        hit = self.page_map.get((source.source_id, title, section))
        if hit:
            return hit
        return {"ok": False, "error": "missingtitle", "not_found": True}

    async def aclose(self) -> None:
        return None


def test_html_to_markdown_preserves_infobox_and_tables() -> None:
    sample_html = """
    <div class="mw-parser-output">
      <div class="navbox">Ignore this navigation box</div>
      <aside class="portable-infobox">
        <h2 class="pi-title">能天使</h2>
        <div class="pi-data">
          <h3 class="pi-data-label">职业</h3>
          <div class="pi-data-value">狙击</div>
        </div>
        <div class="pi-data">
          <h3 class="pi-data-label">星级</h3>
          <div class="pi-data-value">6★</div>
        </div>
      </aside>
      <p>企鹅物流员工[1]，擅长速射。</p>
      <h2>技能数据<span class="mw-editsection">[编辑]</span></h2>
      <table class="wikitable">
        <tr><th>技能名</th><th>技力</th><th>效果</th></tr>
        <tr><td>过载模式</td><td>30</td><td>攻击变为五连射</td></tr>
      </table>
      <script>console.log('bad')</script>
    </div>
    """
    md, truncated = html_to_markdown(sample_html, max_chars=4000)
    assert truncated is False
    assert "Ignore this navigation box" not in md
    assert "console.log" not in md
    assert "[1]" not in md
    assert "| 职业 | 狙击 |" in md
    assert "| 过载模式 | 30 | 攻击变为五连射 |" in md


def test_all_games_registered_and_alias_routing(tmp_path: Path) -> None:
    rt = GameWikiRuntime(tmp_path)
    rt.start(register_sdk=False)
    cases = {
        "星引擎": "astral_party",
        "鼠鼠": "delta_force",
        "瓦": "valorant",
        "cs2": "cs",
        "mc": "minecraft",
        "方舟": "arknights",
        "终末地": "endfield",
        "尖塔1": "slay_the_spire",
        "尖塔2": "slay_the_spire_2",
        "泰拉": "terraria",
        "鸭科夫": "duckov",
    }
    assert {g.game_id for g in DEFAULT_GAMES} == set(cases.values())
    for alias, expected_id in cases.items():
        spec = rt.service.resolve_game(alias)
        assert spec is not None and spec.game_id == expected_id
    rt.stop()


def test_fallback_esports_and_sqlite_caching(tmp_path: Path) -> None:
    rt = GameWikiRuntime(tmp_path)
    rt.start(register_sdk=False)
    fake_mw = _FakeMediaWiki()
    fake_mw.search_map[("valorant:playvalorant", "Vandal")] = [
        {
            "title": "Vandal",
            "source_id": "valorant:playvalorant",
            "source_label": "PlayValorant Wiki (EN)",
            "lang": "en",
            "is_esports": False,
            "snippet": "Rifle dealing 160 headshot",
            "url": "https://wiki.playvalorant.com/wiki/Vandal",
        }
    ]
    fake_mw.search_map[("valorant:liquipedia", "EDG")] = [
        {
            "title": "EDward Gaming",
            "source_id": "valorant:liquipedia",
            "source_label": "Liquipedia VALORANT (电竞)",
            "lang": "en",
            "is_esports": True,
            "snippet": "VCT Champions winner",
            "url": "https://liquipedia.net/valorant/EDward_Gaming",
        }
    ]
    fake_mw.page_map[("valorant:playvalorant", "Vandal", "")] = {
        "ok": True,
        "source_id": "valorant:playvalorant",
        "source_label": "PlayValorant Wiki (EN)",
        "lang": "en",
        "title": "Vandal",
        "section": "",
        "url": "https://wiki.playvalorant.com/wiki/Vandal",
        "toc": [{"index": "1", "level": "1", "title": "Stats"}],
        "content_markdown": "## Vandal\n\nHigh damage rifle.",
        "truncated": False,
    }
    rt.service.mediawiki = fake_mw  # type: ignore[assignment]

    # ZH misses -> automatically falls back to EN
    res1 = asyncio.run(rt.service.search("瓦", "Vandal"))
    assert res1["ok"] is True
    assert res1["count"] == 1
    assert res1["hits"][0]["source_id"] == "valorant:playvalorant"
    assert res1["cached"] is False

    # Second identical search hits SQLite cache (no extra network call)
    calls_before = len(fake_mw.search_calls)
    res2 = asyncio.run(rt.service.search("瓦", "Vandal"))
    assert res2["cached"] is True
    assert len(fake_mw.search_calls) == calls_before

    # Esports search includes Liquipedia
    es_res = asyncio.run(rt.service.search("无畏契约", "EDG", include_esports=True))
    assert any(h["source_id"] == "valorant:liquipedia" for h in es_res["hits"])

    # Page fetch + cache hit
    p1 = asyncio.run(rt.service.get_page("瓦", "Vandal"))
    assert p1["ok"] is True and p1["cached"] is False
    p2 = asyncio.run(rt.service.get_page("瓦", "Vandal"))
    assert p2["ok"] is True and p2["cached"] is True

    stats = rt.store.stats()
    assert stats["active_entries"] >= 2
    assert rt.store.clear_all() >= 2
    rt.stop()


def test_spire_codex_bilingual_search_and_page(tmp_path: Path) -> None:
    rt = GameWikiRuntime(tmp_path)
    rt.start(register_sdk=False)
    # Seed cached Spire Codex zhs/eng catalogs directly in SQLite (no live network in unit test)
    rt.store.set_json(
        "spire_codex:zhs:cards",
        game_id="slay_the_spire_2",
        source_id="slay_the_spire_2:spire_codex",
        kind="codex:cards",
        payload=[
            {
                "id": "ONE_FOR_ALL",
                "name": "一心化万",
                "color": "defect",
                "rarity": "Rare",
                "cost": 2,
                "description": "所有人的0[energy:1]费攻击牌额外造成[gold]3[/gold]点伤害。",
            }
        ],
        ttl_seconds=3600,
    )
    rt.store.set_json(
        "spire_codex:eng:cards",
        game_id="slay_the_spire_2",
        source_id="slay_the_spire_2:spire_codex",
        kind="codex:cards",
        payload=[{"id": "ONE_FOR_ALL", "name": "One for All", "description": "0-cost attacks deal +3 damage."}],
        ttl_seconds=3600,
    )
    # Seed empty arrays for other categories so no live HTTP call happens
    for cat in ("relics", "characters", "monsters", "potions", "events", "powers", "enchantments", "keywords"):
        for lang in ("zhs", "eng"):
            rt.store.set_json(
                f"spire_codex:{lang}:{cat}",
                game_id="slay_the_spire_2",
                source_id="slay_the_spire_2:spire_codex",
                kind=f"codex:{cat}",
                payload=[],
                ttl_seconds=3600,
            )

    hits_zh = asyncio.run(rt.service.search("杀戮尖塔2", "一心化万"))
    assert hits_zh["ok"] is True
    assert hits_zh["hits"][0]["title"] == "cards:ONE_FOR_ALL"

    hits_en = asyncio.run(rt.service.search("sts2", "One for All"))
    assert hits_en["ok"] is True
    assert hits_en["hits"][0]["title"] == "cards:ONE_FOR_ALL"

    page = asyncio.run(rt.service.get_page("尖塔2", "一心化万"))
    assert page["ok"] is True
    assert "[1能量]" in page["content_markdown"]
    assert "[gold]" not in page["content_markdown"]
    rt.stop()


def test_sdk_schema_tab_and_plugin_entrypoint(tmp_path: Path) -> None:
    reset_hub()
    rt = GameWikiRuntime(tmp_path)
    handle = rt.start(register_sdk=True)
    assert handle is not None
    hub = get_hub()
    caps = hub.panel.capabilities_payload(hub.slots)
    tabs = {t["tab_id"]: t for t in caps["tabs"]}
    assert "game_wiki" in tabs
    tab = tabs["game_wiki"]
    assert tab["kind"] == "schema"
    assert tab["api_prefix"] == "/api/dynamics/wiki"
    routes = {(r.method, r.path): r for r in hub.panel.list_routes()}
    assert ("GET", "/api/dynamics/wiki/overview") in routes
    assert ("POST", "/api/dynamics/wiki/cache/clear") in routes

    overview = routes[("GET", "/api/dynamics/wiki/overview")].handler()
    assert overview["ok"] is True
    assert overview["game_count"] == len(DEFAULT_GAMES)
    assert overview["source_count"] == sum(len(g.sources) for g in DEFAULT_GAMES)

    sources = routes[("GET", "/api/dynamics/wiki/sources")].handler()
    assert len(sources["items"]) == len(DEFAULT_GAMES)
    duckov = next(row for row in sources["items"] if row["game_id"] == "duckov")
    assert "鸭科夫" in duckov["aliases_text"] and "Fandom" in duckov["sources_text"]

    rt.stop()
    after_tabs = {t["tab_id"] for t in hub.panel.capabilities_payload(hub.slots)["tabs"]}
    assert "game_wiki" not in after_tabs
    assert hasattr(GameWikiPlugin, "wiki_search")
    assert hasattr(GameWikiPlugin, "wiki_get_page")
    assert hasattr(GameWikiPlugin, "wiki_list_sources")
