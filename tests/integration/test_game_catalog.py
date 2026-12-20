"""One game registry for Wiki queries, Steam AppID resolution and reply hints."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from game_wiki.defaults import DEFAULT_GAMES
from game_wiki.runtime import GameWikiRuntime
from steam_monitor.runtime import SteamMonitorRuntime, match_wiki_games

from chat_dynamics.sdk import ReplyContext, reset_hub


@pytest.fixture
def plugins(tmp_path):
    reset_hub()
    steam = SteamMonitorRuntime(tmp_path / "steam")
    steam.start()
    steam.library.search_store = AsyncMock(return_value={"ok": True,"items":[]})
    wiki = GameWikiRuntime(tmp_path / "wiki")
    wiki.start()
    try:
        yield steam, wiki
    finally:
        steam.stop()
        wiki.stop()
        reset_hub()


def test_builtin_sources_share_all_aliases_and_appids(plugins):
    steam, wiki = plugins
    for spec in DEFAULT_GAMES:
        for alias in (spec.game_id, spec.name, *spec.aliases):
            assert wiki.service.resolve_game(alias) == spec
            assert match_wiki_games([{"game_name":alias}])[0][0] == spec.game_id
            if spec.steam_appid:
                assert asyncio.run(steam.library.resolve_appid(alias)) == (spec.steam_appid, "")
                assert wiki.service.resolve_game(spec.steam_appid) == spec
    assert sum(bool(g.steam_appid) for g in DEFAULT_GAMES) == 7
    assert not steam.library.search_store.called


def test_one_match_per_player_and_no_short_alias_substring_confusion(plugins):
    assert not match_wiki_games([{"game_id":"999999","game_name":"Terraria"}])
    assert match_wiki_games([{"game_id":"730","game_name":"Terraria"}]) == [("cs","CS / CS2")]
    assert match_wiki_games([{"game_name":"Slay the Spire 2"}]*2) == [("slay_the_spire_2","杀戮尖塔 2")]
    assert match_wiki_games([{"game_name":"明日方舟：终末地"}]*2) == [("endfield","明日方舟：终末地")]
    for unrelated in ("Duckovich","Escape from Tarkov","VALHEIM","Mechanics","Wallpaper Engine",
                      "APEX Legends","方舟：生存进化","Minecraft Dungeons","Slay the Spire 3"):
        assert not match_wiki_games([{"game_name":unrelated}])
    assert match_wiki_games([{"game_name":"Counter-Strike® 2"}]) == [("cs","CS / CS2")]


def custom(**patch):
    return {"id":"demo_game","name":"Example Game","aliases":["测试游戏","demo99"],"steam_appid":123456789,
            "sources":[{"api_url":"https://example.org/api.php"}], **patch}


def test_custom_game_hot_change_reset_and_unload(plugins):
    steam, wiki = plugins
    def update(*entries):
        wiki.update_config({"custom_wikis_json":json.dumps(entries,ensure_ascii=False)})
    update(custom())
    assert wiki.service.resolve_game("123456789").game_id == "demo_game"
    assert asyncio.run(steam.library.resolve_appid("测试游戏")) == ("123456789","")
    assert not steam.library.search_store.called
    assert match_wiki_games([{"game_id":"123456789"}]) == [("demo_game","Example Game")]
    assert wiki.service.list_sources()["games"][-1]["steam_appid"] == "123456789"
    steam._active_players_for_group=lambda *_:[{"game_name":"Demo99","game_id":"123456789",
                                               "player_name":"A","duration_text":"1h"}]
    ctx=ReplyContext(umo="qq:GroupMessage:1",group_id="1",persona_id="p",trigger_text="A 在玩啥")
    assert asyncio.run(steam.before_reply_context(ctx)).extra["steam_wiki_games"] == ["demo_game"]
    update(custom(steam_appid="4433",aliases=["新名字"]))
    assert asyncio.run(steam.library.resolve_appid("新名字")) == ("4433","")
    assert not match_wiki_games([{"game_id":"123456789"},{"game_name":"测试游戏"}])
    wiki.reset_config()
    assert not match_wiki_games([{"game_id":"4433"}])
    update(custom())
    wiki.stop()
    assert not match_wiki_games([{"game_id":"123456789"}])
    assert asyncio.run(steam.library.resolve_appid("cs2")) == ("730","")
    assert not steam.library.search_store.called


def test_collision_and_invalid_ids_do_not_steal_builtin_games(plugins):
    steam, wiki = plugins
    def update(**patch):
        wiki.update_config({"custom_wikis_json":json.dumps([custom(**patch)])})
    update(steam_appid="730",aliases=["cs2"])
    assert match_wiki_games([{"game_id":"730"}]) == [("cs","CS / CS2")]
    assert asyncio.run(steam.library.resolve_appid("cs2")) == ("730","")
    assert wiki.service.resolve_game("cs2").game_id == "cs"
    update(id="cs2", steam_appid="99999")
    assert asyncio.run(steam.library.resolve_appid("cs2")) == ("730","")
    assert wiki.service.resolve_game("cs2").game_id == "cs"
    for invalid in [True,-1,0,"12e4","0034","431234567890123456789", "abc"]:
        update(steam_appid=invalid)
        assert wiki.service.resolve_game("demo99").steam_appid == ""
    update(id="duckov",aliases=["新鸭"])
    assert asyncio.run(steam.library.resolve_appid("新鸭")) == ("3167020","")
    assert wiki.service.resolve_game("鸭科夫").game_id=="duckov"
    assert not steam.library.search_store.called
