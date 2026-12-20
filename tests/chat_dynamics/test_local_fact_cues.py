from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services.local_dialogue import adapt_group_prompt
from chat_dynamics.services.local_tasks import GEMMA_MODEL, MODEL, QWEN

SOURCE = "[Recent Conversation]\n晨: 我坐第4排。\n冬: 我是第8排。\n[Current Turn] 晨: 我现在第几排？"


def cue(text, *, pid=QWEN, name=GEMMA_MODEL, images=None, tools=False, **extra):
    ctx = ReplyContext("demo:GroupMessage:g", "g", "wb_natsuume_anan", text, "u")
    ctx.extra.update(natural_group=True, tool_profile="lean", routing={"bot_is_addressee": True})
    ctx.extra.update(extra)
    return adapt_group_prompt(ctx, SOURCE, pid, NS(provider_config={"model": name}), images or [], tools)


@pytest.mark.parametrize("text", ["我家鹦鹉叫什么？", "我喜欢喝什么？", "安安我周几到？", "还记得我的车位吗？", "我坐哪排来着？"])
def test_ownership_is_evidence_not_answer(text):
    out = cue(text)
    assert out.startswith(SOURCE) and out.count("[Reply Guidance]") == 1
    assert "旁人的自述不算" in out and "逐项核对" not in out
    assert "阿拉伯数字" not in out


def test_count_and_output_constraints_are_separate():
    out = cue("我完整看完几集？只回数字。")
    assert "逐项核对" in out and "只回阿拉伯数字" in out
    assert "阿拉伯数字" not in cue("我完整交完了几份？")
    assert "逐项核对" not in cue("我现在还有几份没完成？")
    assert "逐项核对" not in cue("我那段未看完的一共几页？")
    assert "逐项核对" not in cue("我坐第几排？只回数字。")
    assert "阿拉伯数字" not in cue("我的快递编号是多少？只回编号。")


@pytest.mark.parametrize("opts", [
    dict(pid="external"), dict(name=MODEL), dict(images=["image"]), dict(tools=True),
    dict(is_private=True), dict(reply_text="我的包叫蓝莓"), dict(reply_to_id="123"),
    dict(tool_profile="full"), dict(routing={}), dict(routing=None), dict(allow_ambient_skip=True),
    dict(multi_speaker_ambient=True), dict(world_scene_requested=True), dict(comfort_kind="listen"),
    dict(natural_group=False), dict(image_attachments=["x"]), dict(_vision_bound=True),
])
def test_other_paths_keep_their_own_rules(opts):
    assert "旁人的自述不算" not in cue("我家狗叫什么？", **opts)


@pytest.mark.parametrize("question", [
    "春花家里的狗叫什么？", "你自己那本书看完几章啦？", "我现在该怎么办？", "写段台词：我养的狗叫什么？",
    "别再问我家的狗叫什么了", "我现在有点累。", "我家的狗受伤了怎么办？", "你还好嘛？",
])
def test_no_ownership_hint_for_unrelated_conversation(question):
    assert "旁人的自述不算" not in cue(question)
