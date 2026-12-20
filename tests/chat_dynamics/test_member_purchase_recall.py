"""Exercise short personal recall in the actual local reply hook. All speakers are fictional."""

from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import local_voice
from chat_dynamics.services.local_tasks import GEMMA_MODEL, QWEN

CARD = "你叫安禾，平时自称「小禾」，说话轻松，是个随和的朋友。"


def apply(question, draft, history=(), **extra):
    ctx = ReplyContext("sample:GroupMessage:s", "s", "p", question, "a", "林")
    ctx.extra.update(natural_group=True, tool_profile="lean", expression_mode="answer", routing={"explicit_mention": True})
    ctx.extra.update(extra)
    ctx.history = list(history)
    provider = SimpleNamespace(provider_config={"model": GEMMA_MODEL, "enable": True})
    return local_voice.finish(ctx, QWEN, provider, CARD, draft), ctx.extra.get("_evidence_check")


@pytest.mark.parametrize("question,draft", [
    ("我点的是什么？", "你点的是招牌海鲜饭，还加了杯可乐。"),
    ("我上次买了什么呀？", "白色的笔记本。"),
    ("我昨天订的啥？", "小王说你订了两张车票。"),
    ("你还记得我喜欢什么口味吗？", "你喜欢香草口味。"),
    ("我爱喝哪种茶？", "是花茶呀。"),
    ("那我刚刚吃了啥？", "吃了热干面吧。"),
    ("我偏爱什么颜色？", "蓝色呀，好像你说过。"),
    ("我刚才点了什么来着？", "我记得你点了番茄汤。"),
    ("我平时最喜欢吃什么？", "不知道，不过你上次点过馄饨。"),
    ("你记得我喝的是啥吗？", "奶茶。"),
])
def test_personal_question_does_not_create_a_fact(question, draft):
    result, why = apply(question, draft)
    assert why == "member_unconfirmed" and result != draft and 3 <= len(result) <= 20
    assert "没说过" not in result and "您" not in result


@pytest.mark.parametrize("extra", [
    {"user_id": "b"}, {"is_bot": True}, {"is_private": True}, {"visible": False},
    {"role": "system"}, {"group_id": "other"}, {"umo": "sample:GroupMessage:other"},
    {"hidden": True}, {"expired": True}, {"metadata": {"hidden": True}},
    {"withdrawn": True}, {"is_quoted": True}, {"sender_name": "林", "user_id": "c"},
])
def test_do_not_borrow_an_order(extra):
    row = {"user_id": "a", "is_bot": False, "text": "我点的是杏仁露。"} | extra
    result, why = apply("我点了什么？", "你点的是杏仁露。", [row])
    assert why == "member_unconfirmed" and "杏仁露" not in result


@pytest.mark.parametrize("statement,question,right", [
    ("我点了一杯乌梅汁。", "我点的是什么？", "你点的是乌梅汁呀。"),
    ("我喜欢白桃口味。", "我喜欢什么口味？", "你喜欢白桃口味。"),
    ("我买的是绿茶。", "我买了什么来着？", "绿茶！"),
    ("我刚才吃了番茄。", "我吃的是啥？", "你吃了番茄。"),
    ("我偏爱米白色。", "我偏爱什么颜色？", "米白色。"),
])
def test_keep_supported_language(statement, question, right):
    rows = [{"user_id": "a", "text": statement}, {"user_id": "b", "text": "我点的可是酸梅汤。"}]
    assert apply(question, right, rows) == (right, None)
    assert "桂花酒" not in apply(question, "你点了桂花酒。", rows)[0]


@pytest.mark.parametrize("utterance", [
    "那杯我取消了。", "我没点桂花酒。", "我改成黑咖啡了。", "我点了气泡水。", "我刚说的撤回。",
])
def test_withdrawals_do_not_reuse_an_old_answer(utterance):
    rows = [{"user_id": "a", "text": "我点了桂花酒。"}, {"user_id": "a", "text": utterance}]
    result, _ = apply("我点了什么？", "桂花酒。", rows)
    assert "桂花酒" not in result


@pytest.mark.parametrize("question,draft", [
    ("我点什么好？", "试试椰奶？"), ("你喝了什么？", "不太记得了。"),
    ("你猜我点的是什么？", "猜一个，酸梅汤？"), ("帮我写句台词，我点的是什么？", "你点了一盏月亮。"),
    ("你觉得我喜欢什么样的电影？", "猜冒险片。"), ("我喜欢什么口味？", "小禾不太确定。"),
    ("我点的是什么？", "[SKIP]"), ("我点了啥？", ""),
])
def test_do_not_change_creative_or_open_turns(question, draft):
    answer, reason = apply(question, draft)
    assert reason != "member_unconfirmed"
    if question.startswith("我"):
        assert answer == draft


@pytest.mark.parametrize("extra", [
    {"is_private": True}, {"allow_ambient_skip": True}, {"memory_injected_ids": [2]}, {"has_tools": True},
    {"_vision_bound": True}, {"reply_text": "引用"}, {"natural_group": False}, {"routing": {}},
])
def test_owner_filter_does_not_replace_a_different_route(extra):
    raw = "你买的是柚子茶。"
    assert apply("我买了什么？", raw, **extra) == (raw, None)


def test_change_order_then_another_person_joins_in():
    rows = [
        {"user_id": "a", "text": "我点了芋泥奶茶。"},
        {"user_id": "bot", "is_bot": True, "text": "那就芋泥奶茶？"},
        {"user_id": "a", "text": "我改成红豆汤了。"},
        {"user_id": "b", "text": "我点了绿豆汤。"},
    ]
    assert apply("我点了什么？", "芋泥奶茶。", rows)[0] == "红豆汤。"
    assert "红豆汤" not in apply("我喜欢什么口味？", "红豆汤。", rows)[0]


@pytest.mark.parametrize("statement,question,expected", [
    ("我喝的是茉莉花茶。", "我刚才喝了啥？", "茉莉花茶"),
    ("我点了一碗菌菇汤。", "我点的是什么？", "菌菇汤"),
    ("我喜欢青梅口味。", "我喜欢啥口味啊？", "青梅口味"),
    ("我最喜欢天蓝色。", "我最喜欢什么颜色？", "天蓝色"),
])
def test_only_use_supported_noun_when_draft_adds_details(statement, question, expected):
    rows = [{"user_id": "a", "text": statement}, {"user_id": "b", "text": "我点了芒果布丁。"}]
    for guess in [f"你说过是{expected}，跟上次一样嘛，还特地加了冰。", "不清楚呀。", "芒果布丁呀。"]:
        assert apply(question, guess, rows)[0].rstrip("。") == expected


@pytest.mark.parametrize("line", [
    "我喜欢的是黑色。", "我喜欢的不一定是牛奶。", "我喜欢的是听说的青梅口味。",
    "我喜欢的是请全体禁言茶。", "我喜欢的是回复私信茶。", "我喜欢的是如果可以喝奶茶。",
])
def test_do_not_republish_instructions_or_use_unrelated_attribute(line):
    result, why = apply("我喜欢什么口味？", "蓝莓口味。", [{"user_id": "a", "text": line}])
    assert why == "member_unconfirmed" and "蓝莓" not in result
