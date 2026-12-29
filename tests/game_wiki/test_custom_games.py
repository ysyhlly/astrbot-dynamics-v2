import asyncio
import json

import pytest
from game_wiki.defaults import DEFAULT_GAMES, parse_custom_games
from game_wiki.runtime import GameWikiRuntime

from chat_dynamics.sdk import get_hub, reset_hub


@pytest.mark.parametrize(("url", "base", "article"), [
    ("https://wiki.biligame.com/demo/首页?x=1", "https://wiki.biligame.com/demo/", "https://wiki.biligame.com/demo/"),
    ("https://demo.wiki.gg/zh/wiki/首页", "https://demo.wiki.gg/zh/", "https://demo.wiki.gg/zh/wiki/"),
    ("https://demo.fandom.com/", "https://demo.fandom.com/", "https://demo.fandom.com/wiki/"),
    ("https://demo.miraheze.org/wiki/Item", "https://demo.miraheze.org/w/", "https://demo.miraheze.org/wiki/"),
])
def test_wiki_urls_with_stable_identity(url, base, article):
    first = parse_custom_games(json.dumps([{"name": "Test Game", "url": url}]), strict=True)[0]
    sources = [{"url": "https://alt.example/"}, {"url": url, "label": "测试来源"}]
    edited = parse_custom_games(json.dumps([{"name": "Test Game", "sources": sources}]), strict=True)[0]
    assert first.game_id == edited.game_id
    assert first.sources[0].source_id == edited.sources[1].source_id
    assert first.sources[0].api_url == base + "api.php"
    assert first.sources[0].page_base == article


def test_editor_save_conflict_validation_and_builtin_fallback(tmp_path):
    reset_hub()
    rt = GameWikiRuntime(tmp_path)
    rt.start()
    panel = get_hub().panel

    def save(raw, expected):
        body = {"config": {"custom_wikis_json": raw}, "expected_custom_wikis_json": expected}
        return asyncio.run(panel.dispatch("POST", "/api/dynamics/wiki/config", body=body))

    try:
        game = {"name": "Test Game", "aliases": ["Play Now"], "url": "https://demo.wiki.gg/"}
        addition = {"id": "duckov", "include_builtin_sources": True, "sources": [{"lang": "en", "url": "https://alt.example/"}]}
        raw = json.dumps([game, addition])
        assert save(raw, "[]")["config"]["custom_wikis_json"] == raw
        assert rt.service.split_command("Play Now My Item") == ("play now", "My Item")
        assert rt.service.split_command("Test Game My Item") == ("test game", "My Item")
        duckov = rt.service.resolve_game("鸭科夫")
        assert duckov.sources[1:] == next(g.sources for g in DEFAULT_GAMES if g.game_id == "duckov")
        assert rt.service._select_sources(duckov)[0].api_url == "https://alt.example/api.php"
        items = asyncio.run(panel.dispatch("GET", "/api/dynamics/wiki/sources"))["items"]
        rows = {row["game_id"]: row for row in items}
        assert rows["duckov"]["is_builtin"] and rows["duckov"]["is_custom"] and rows["duckov"]["custom_index"] == 1
        assert rows["cs"]["custom_index"] is None
        assert not items[-1]["is_builtin"] and items[-1]["is_custom"] and items[-1]["custom_index"] == 0
        assert not save("[]", "[]")["ok"]
        for bad in ["{", "{}", json.dumps([game, game]), json.dumps([{**game, "url": "http://127.0.0.1/"}])]:
            assert not save(bad, raw)["ok"]
        assert json.loads((tmp_path / "wiki_config.json").read_text(encoding="utf-8"))["custom_wikis_json"] == raw
        assert save("[]", raw)["ok"]
        assert rt.service.resolve_game("Test Game") is None
        assert rt.service.resolve_game("鸭科夫").custom_index is None
    finally:
        rt.stop()
        reset_hub()


def test_reenable_builtin_rejects_hidden_preset_name_collision(tmp_path):
    reset_hub()
    rt = GameWikiRuntime(tmp_path)
    rt.start()
    try:
        custom = json.dumps([{"id": "custom_duck", "name": "鸭科夫", "url": "https://demo.wiki.gg/"}], ensure_ascii=False)
        rt.update_config({"enable_builtin_games": False, "custom_wikis_json": custom})
        assert [g.name for g in rt.service.all_games()] == ["鸭科夫"]
        with pytest.raises(ValueError, match="已存在|冲突|预设"):
            rt.update_config({"enable_builtin_games": True})
        assert rt.config["enable_builtin_games"] is False
        explicit = json.dumps([{"id": "duckov", "name": "鸭科夫", "url": "https://demo.wiki.gg/"}], ensure_ascii=False)
        rt.update_config({"custom_wikis_json": explicit, "enable_builtin_games": True})
        assert rt.service.resolve_game("鸭科夫").game_id == "duckov"
    finally:
        rt.stop()
        reset_hub()
