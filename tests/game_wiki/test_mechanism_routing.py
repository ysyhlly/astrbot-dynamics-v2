from chat_dynamics.services.tool_profiles import WIKI_TOOL_NAMES, has_wiki_intent, requested_profiles


def test_mechanism_requires_game_context():
    for text in ("缓存机制是什么", "权限管理机制", "消息撤回机制？"):
        assert not has_wiki_intent(text)
        assert "wiki" not in requested_profiles(text)
    assert "wiki" not in requested_profiles("文件上传机制是什么", "鸭科夫")
    for text, quote in (("暴击机制", ""), ("机制呢", "鸭科夫"), ("抽卡机制是什么", "")):
        assert requested_profiles(text, quote) == {"wiki": WIKI_TOOL_NAMES}
