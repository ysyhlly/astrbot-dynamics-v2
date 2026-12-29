"""Tests for the `wiki` tool profile that keeps Game Wiki tools on ambient/casual turns."""

from __future__ import annotations

from chat_dynamics.sdk import get_hub
from chat_dynamics.sdk.games import Game, GameCatalog
from chat_dynamics.services import tool_profiles as tp


def test_custom_game_aliases_from_live_catalog_route_to_wiki(monkeypatch) -> None:
    monkeypatch.setattr(
        get_hub(),
        "game_catalog",
        GameCatalog((
            Game("stellar_forge", "星际工坊 (Stellar Forge)", ("星际工坊", "stellar forge", "sf")),
        )),
    )

    assert tp.has_wiki_intent("星际工坊攻略")
    assert tp.has_wiki_intent("Stellar Forge 怎么升级？")
    assert tp.requested_profiles("怎么升级？", "sf") == {"wiki": tp.WIKI_TOOL_NAMES}
    assert not tp.has_wiki_intent("星际工坊")
    assert "wiki" not in tp.requested_profiles("星际工坊")


def test_wiki_tool_names_are_read_only_trio() -> None:
    assert tp.WIKI_TOOL_NAMES == {"wiki_search", "wiki_get_page", "wiki_list_sources"}


def test_wiki_intent_detects_real_group_questions() -> None:
    for text in (
        "zmd啥时候更新",
        "三角洲有吗？",
        "在终末地，萌新前期拥有一把80级武器会有多舒服（）",
        "明日方舟怎么通关",
        "杀戮尖塔铁甲战士怎么玩",
    ):
        assert tp.has_wiki_intent(text), text
    assert not tp.has_wiki_intent("今天吃什么")
    assert not tp.has_wiki_intent("哈哈哈")


def test_ambient_group_turn_gets_wiki_profile_for_game_questions() -> None:
    profile = tp.select_tool_profile(
        action="reply",
        state="casual",
        length="brief",
        is_private=False,
        multi_speaker_ambient=True,
        trigger_text="在终末地，萌新前期拥有一把80级武器会有多舒服（）",
    )
    assert profile == "wiki"
    assert tp.select_tool_profile(
        action="reply", state="casual", length="brief", is_private=False,
        multi_speaker_ambient=True, trigger_text="今天吃什么",
    ) == "lean"


def test_other_tool_intent_still_routes_to_full() -> None:
    assert tp.select_tool_profile(
        action="reply", state="casual", length="normal", is_private=False,
        multi_speaker_ambient=False, trigger_text="帮我画一张猫猫图",
    ) == "full"
    assert tp.has_other_tool_intent("帮我画一张猫猫图")
    assert not tp.has_other_tool_intent("三角洲有吗？")


def test_non_ambient_casual_game_turn_uses_wiki_profile() -> None:
    assert tp.select_tool_profile(
        action="reply", state="casual", length="normal", is_private=False,
        multi_speaker_ambient=False, trigger_text="三角洲有吗？",
    ) == "wiki"
    assert tp.select_tool_profile(
        action="close", state="casual", length="brief", is_private=False,
        multi_speaker_ambient=False, trigger_text="终末地更新了吗",
    ) == "wiki"


def test_generic_game_vocabulary_does_not_force_full_context_tier() -> None:
    assert not tp.has_tool_intent("这活动真多")
    assert tp.select_context_tier(
        action="reply", state="casual", length="brief", is_private=False,
        trigger_text="这活动真多",
    ) == "minimal"
    assert tp.select_context_tier(
        action="reply", state="casual", length="brief", is_private=False,
        trigger_text="终末地这活动真多",
    ) == "minimal"
    for name in ("终末地，米哈游", "我的世界", "明日方舟在自己通关", "CS2", "鴨科夫", "Escape from Duckov"):
        assert not tp.has_wiki_intent(name)
        assert "wiki" not in tp.requested_profiles(name)

def test_duckov_uses_only_wiki_tools_on_ambient_game_turns() -> None:
    from types import SimpleNamespace

    from chat_dynamics.services.reply_tools import _subset

    for trigger, quote in (("鸭科夫劳登在哪", ""), ("Escape from Duckov 攻略", ""), ("鴨科夫装备怎么拿", ""), ("那怎么去", "鸭科夫仓库区")):
        profile = tp.select_tool_profile(action="reply", state="casual", length="brief", is_private=False,
                                         multi_speaker_ambient=True, trigger_text=trigger, reply_text=quote)
        ctx = SimpleNamespace(extra={"tool_profile": profile, "multi_speaker_ambient": True})
        assert _subset(ctx, False) == ("wiki", set(tp.WIKI_TOOL_NAMES))
    for text in ("逃离塔科夫", "鸭子", "Duckovich", "Escape from Tarkov"):
        assert not tp.has_wiki_intent(text)
    assert not tp.has_wiki_intent("哈哈哈", "鸭科夫")


def test_ordinary_questions_do_not_open_wiki_even_with_unrelated_game_quote():
    for text in ("申请材料有哪些？", "毕业照什么时候拍？", "表格更新了吗？", "申请材料怎么打印",
                 "这个版本什么时候更新？", "密码怎么改？", "活动什么时候结束？", "任务怎么分工？"):
        assert not tp.has_wiki_intent(text)
        assert "wiki" not in tp.requested_profiles(text)
    for text in ("申请材料还缺什么？", "毕业照呢？", "表格怎么更新？"):
        assert "wiki" not in tp.requested_profiles(text, "明日方舟")


def test_wiki_game_specific_terms_and_followups():
    for text, quote in (("今日密码是多少？", ""), ("伤害怎么算", ""), ("怎么合成？", ""),
                        ("这个材料去哪刷？", ""), ("怎么合成这个道具", ""), ("毕业装备怎么配", ""),
                        ("哪个干员值得练", ""), ("材料呢？", "终末地"), ("什么时候更新？", "鸭科夫"),
                        ("毕业了吗？", "这套配装"), ("活动什么时候结束？", "明日方舟")):
        assert "wiki" in tp.requested_profiles(text, quote)


def test_generic_game_chat_and_unrelated_homonyms_do_not_select_wiki():
    for text in (
        "今晚玩什么游戏？", "你什么时候打游戏", "你最喜欢什么游戏", "游戏有多少款？",
        "我的游戏启动怎么又崩了？", "是什么游戏？", "你在游戏群干什么", "这游戏好玩吗？",
        "我的世界里只有音乐", "你是我的世界", "我的世界只剩下加班了",
        "CS2026 年的课表怎么找", "求一份旅游攻略", "我的世界观是什么？",
        "日常技能怎么学习？", "口岸怎么通关？", "游戏时长在哪里看？",
        "如何学习办公技能", "周末去哪玩？", "写论文要什么技能", "这游戏怎么设置画质？",
    ):
        assert "wiki" not in tp.requested_profiles(text), text
    assert set(tp.requested_profiles("我的 Steam 游戏库有多少款？")) == {"steam"}
    assert set(tp.requested_profiles("最近玩什么游戏？")) == {"steam"}
    assert "wiki" not in tp.requested_profiles("毕业照怎么拍？", "我的世界")
    assert "wiki" not in tp.requested_profiles("有什么好玩的？", "晚上玩游戏吗")


def test_game_rules_and_specific_followups_still_reach_read_only_tools():
    for text, quote in (
        ("这个游戏的机制是什么", ""), ("这游戏怎么玩", ""), ("游戏中如何加点", ""),
        ("游戏里怎么获得皮肤", ""), ("游戏角色怎么加点", ""), ("怎么通关？", ""),
        ("我的世界里村民怎么繁殖", ""), ("我的世界红石电路", ""), ("我的世界怎么去下界", ""),
        ("我的世界怎么玩", ""), ("我的世界里有什么好玩的？", "Minecraft 的新版本"),
        ("我的世界里只有僵尸是什么情况", ""), ("我说的是我的世界红石电路", ""),
        ("这个游戏怎么升级", ""), ("游戏里的生活技能怎么升级", ""), ("游戏里有哪些任务", ""),
        ("这游戏有什么活动？", "明日方舟夏活"), ("有什么技能", "鸭科夫"),
        ("CS2 道具怎么丢", ""), ("CS2 配装", ""), ("通关后怎么解锁困难模式", ""),
        ("游戏副本掉什么", ""), ("怎么拿到这个装备", ""), ("这游戏有哪些职业", ""),
        ("那个角色呢？", "终末地"), ("三角洲活动攻略", ""),
    ):
        assert tp.requested_profiles(text, quote) == {"wiki": tp.WIKI_TOOL_NAMES}, text
