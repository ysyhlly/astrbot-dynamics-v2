"""Local output checks must not move a choice between members, objects or time frames."""

from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import local_facts, local_grounding, local_voice
from chat_dynamics.services.graph import ConversationDAG
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.local_tasks import GEMMA_MODEL, QWEN
from chat_dynamics.services.topic_history import history_row

ROOM = "demo:GroupMessage:g"
DRAFT = "我还没给你的店取名呢。"
PROVIDER = NS(provider_config={"id": QWEN, "model": GEMMA_MODEL, "enable": True, "api_base": "http://127.0.0.1:8085/v1"})


def context(text, uid="a"):
    ctx = ReplyContext(ROOM, "g", "p", text, uid, "甲" if uid == "a" else "乙")
    ctx.extra.update(
        natural_group=True, routing={"bot_is_addressee": True}, expression_mode="casual",
        tool_profile="lean", _tiered_tools=True,
    )
    return ctx


def naming(uid="a"):
    dag = ConversationDAG(ROOM)
    ctx = context("你刚才给我的店取的名字叫什么？", uid)
    for mid, user, name, text, ts, parent in [
        ("hotel", "b", "乙", "给我的旅馆起个名字。", 1, ""),
        ("cafe", "a", "甲", "给我的咖啡店取个名字。", 2, ""),
        ("answer", "bot", "安安", "就叫「风铃」。", 3, "hotel"),
    ]:
        node = dag.add_message(
            msg_id=mid, user_id=user, sender_name=name, text=text, timestamp=ts,
            reply_to_id=parent, is_bot=user == "bot",
        )
        ctx.history.append(history_row(node))
    ctx.extra["_rl_rollout"] = {"user_prompt": build_reply_inputs(ctx)[1]}
    return ctx


@pytest.mark.parametrize(("uid", "expected"), [("a", DRAFT), ("b", "叫「风铃」。")])
@pytest.mark.parametrize("label", ["「风铃」", "『风铃』"])
def test_l06_local_grounding_checks_the_actual_request_even_when_interleaved(uid, expected, label):
    ctx = naming(uid)
    ctx.history[-1]["text"] = f"就叫{label}。"
    ctx.extra["_rl_rollout"]["user_prompt"] = build_reply_inputs(ctx)[1]
    assert local_grounding.before(ctx, QWEN, PROVIDER) is None
    assert ctx.extra["_grounding_active"]
    assert local_grounding.after(ctx, QWEN, PROVIDER, DRAFT) == expected
    assert (ctx.extra.get("_grounding_reason") == "own_choice") is (uid == "b")


@pytest.mark.parametrize(
    "case",
    ["missing", "mismatched_refs", "duplicate", "future", "hidden", "recalled", "nested_private",
     "conflicting_sender", "conflicting_parent", "bad_group", "stale", "mixed", "no_parent", "quote_only"],
)
def test_l06_no_nearest_member_fallback_for_unresolved_or_conflicting_parents(case):
    ctx = naming()
    hotel, cafe, bot = ctx.history
    bot.update(reply_to_id="cafe", quote_id="cafe")
    if case == "missing":
        bot.update(reply_to_id="lost", quote_id="lost")
    if case == "mismatched_refs":
        bot["quote_id"] = "hotel"
    if case == "duplicate":
        hotel["id"] = "cafe"
    if case == "future":
        cafe["timestamp"] = 4
    if case == "hidden":
        cafe["hidden"] = True
    if case == "recalled":
        cafe["recalled"] = True
    if case == "nested_private":
        cafe["metadata"] = {"is_private": True}
    if case == "conflicting_sender":
        bot["reply_to_sender_id"] = "b"
    if case == "conflicting_parent":
        cafe["metadata"] = {"sender_id": "b"}
    if case == "bad_group":
        cafe["umo"] = "demo:GroupMessage:other"
    if case == "stale":
        bot["metadata"] = {"deleted": True}
    if case == "mixed":
        cafe["multi_speaker_ambient"] = True
    if case == "no_parent":
        bot["reply_to_id"] = bot["quote_id"] = ""
    if case == "quote_only":
        bot.pop("reply_to_id")
        bot["quote_id"] = "hotel"
    assert local_facts.prior_choice(ctx) is None


@pytest.mark.parametrize("key", ["reply_to_id", "quote_id"])
def test_l06_accept_one_consistent_parent_alias_and_require_visible_output(key):
    ctx = naming("b")
    ctx.history[-1].pop(key)
    assert local_facts.prior_choice(ctx) == "叫「风铃」。"
    ctx.extra["_rl_rollout"]["user_prompt"] = "[Recent Conversation]\n[Current Turn] 乙: 哪个名字？"
    assert local_facts.prior_choice(ctx) is None


@pytest.mark.parametrize(("card", "query", "answer"), [
    ("讨厌草莓。", "你喜欢草莓还是蓝莓？", "喜欢蓝莓呀！"),
    ("喜欢草莓。", "你更喜欢草莓还是蓝莓？", "我不喜欢蓝莓。"),
    ("讨厌草莓。", "你喜欢草莓吗？", "我喜欢蓝莓。"),
    ("讨厌草莓。", "你喜欢草莓吗？", "我喜欢草莓蛋糕。"),
    ("喜欢咖啡。", "你要不要喝咖啡？", "不了，今天不喝咖啡。"),
    ("喜欢喝咖啡。", "你喜欢喝咖啡吗？", "我今天不喝咖啡。"),
    ("喜欢咖啡。", "你喜欢咖啡吗？", "现在不喜欢咖啡，最近睡不好。"),
    ("喜欢咖啡。", "你喜欢咖啡吗？", "我不喜欢咖啡因。"),
    ("喜欢咖啡。", "你喜欢咖啡吗？", "她讨厌咖啡。"),
    ("喜欢喝咖啡。", "你喜欢咖啡吗？", "我讨厌吃咖啡。"),
    ("本来喜欢咖啡。", "你喜欢咖啡吗？", "我讨厌咖啡。"),
    ("讨厌草莓。", "你喜欢草莓吗？", "我喜欢草莓，但只吃蛋糕上的。"),
    ("喜欢咖啡。讨厌咖啡。", "你喜欢咖啡吗？", "我喜欢咖啡。"),
    ("朋友讨厌草莓。", "你喜欢草莓吗？", "我喜欢草莓。"),
    ("以前喜欢咖啡。", "你喜欢咖啡吗？", "我讨厌咖啡。"),
    ("你是夜猫子。", "今天选早上还是夜里出发？", "选早上，今天有事。"),
    ("讨厌草莓。", "你喜欢草莓吗？", "我讨厌草莓。"),
    ("喜欢咖啡。", "你喜欢咖啡吗？", "我也喜欢咖啡。"),
])
def test_l09_keep_choice_intention_and_noncontradictory_local_drafts(card, query, answer):
    ctx = context(query)
    assert local_voice.finish(ctx, QWEN, PROVIDER, card, answer) == answer
    assert ctx.extra.get("_evidence_check") != "card_choice"


@pytest.mark.parametrize(("card", "question", "draft", "expected"), [
    ("你讨厌草莓。", "你喜欢草莓吗？", "我喜欢草莓呀！", "我就算啦，还是不太喜欢草莓。"),
    ("你讨厌草莓。", "你喜欢草莓？", "我喜欢草莓！", "我就算啦，还是不太喜欢草莓。"),
    ("喜欢咖啡。", "咖啡你喜欢吗？", "不喜欢。", "我挺喜欢咖啡的呀。"),
    ("喜欢喝咖啡。", "你喜欢喝咖啡吗？", "我讨厌咖啡。", "我挺喜欢咖啡的呀。"),
    ("喜欢蓝莓。", "你平时喜欢蓝莓吗？", "不喜欢蓝莓。", "我挺喜欢蓝莓的呀。"),
    ("固定自称「在下」。讨厌草莓。", "你喜欢草莓吗？", "喜欢呀！", "在下就算啦，还是不太喜欢草莓。"),
])
def test_l09_only_correct_a_clear_same_subject_preference(card, question, draft, expected):
    ctx = context(question)
    assert local_voice.finish(ctx, QWEN, PROVIDER, card, draft) == expected
    assert ctx.extra["_evidence_check"] == "card_choice"
    ctx.extra["is_private"] = True
    assert local_voice.finish(ctx, QWEN, PROVIDER, card, draft) == draft
