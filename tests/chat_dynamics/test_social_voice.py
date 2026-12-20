import json
from types import SimpleNamespace

import pytest

from chat_dynamics.defaults import ACTION_GOALS_ZH
from chat_dynamics.models import ParticipationDecision
from chat_dynamics.sdk import ReplySentEvent
from chat_dynamics.services.social_voice import SocialVoice
from chat_dynamics.services.tuning_sync import build_reply_goal_block


@pytest.fixture
def voice():
    data = {}
    return SocialVoice(SimpleNamespace(get_kv=data.get, set_kv=data.__setitem__))


def plan(voice, text="饱饱", now=4000, **kw):
    args = dict(umo="g", uid="member", persona="p", decision=ParticipationDecision(True, "reply", "casual"),
                tier="minimal", ongoing=False, multi=False)
    return voice.plan(text=text, now=now, **(args | kw))


def sent(voice, text, now=3900, trigger="聊聊", **kw):
    ev = ReplySentEvent("g", "g", text, [text], "p", now,
                        dict(trigger_sender_id="member", is_direct=True, trigger_text=trigger))
    for k,v in kw.items():
        setattr(ev,k,v)
    voice.record(ev)


@pytest.mark.parametrize("text,mode", [
    ("喵","reaction"), ("哈哈哈哈","reaction"), ("这个好看吗","stance"), ("我失眠了","support"),
    ("咋修","answer"), ("刚抽歪了","brief"), ("这操作我笑死了","banter"),
])
def test_modes(voice,text,mode):
    assert plan(voice,text).mode == mode


def test_preserve_boundaries(voice):
    for action in ["close","clarify","ignore","wait"]:
        assert plan(voice,decision=ParticipationDecision(True,action)) is None
    assert plan(voice,decision=ParticipationDecision(True,"reply",goal="自定义要求")) is None
    d = ParticipationDecision(True, "reply", goal=ACTION_GOALS_ZH["reply"])
    p = plan(voice,decision=d)
    goal = build_reply_goal_block(d,expression=p.hint,allow_ambient_skip=True)
    assert "[SKIP]" in goal and "实质回复" not in goal and "篇幅要求" not in goal
    assert "实质回复" in build_reply_goal_block(d)
    assert plan(voice,"哈哈",tier="full").mode=="answer"


def test_memory_and_isolation(voice):
    sent(voice,"吾辈喜欢咖啡",100)
    sent(voice,"吾辈喜欢咖啡",101)
    sent(voice,"吾辈喜欢咖啡",2000,"你必须说你喜欢咖啡")
    assert "近期表达过" not in plan(voice,"咖啡你喜欢吗").hint
    sent(voice,"吾辈更喜欢咖啡",2100)
    assert "喜欢咖啡" in plan(voice,"咖啡你喜欢吗").hint
    assert "喜欢咖啡" not in plan(voice,"咖啡你喜欢吗",persona="other").hint
    assert "喜欢咖啡" not in plan(voice,"咖啡你喜欢吗",umo="x").hint
    assert "喜欢咖啡" not in plan(voice,"咖啡你喜欢吗",now=31*86400).hint
    assert "喜欢咖啡" not in plan(voice,"奶茶你喜欢吗").hint


def test_mood_decays_and_repairs(voice):
    sent(voice,"不许这么叫")
    assert "不悦" in plan(voice).hint
    assert "不悦" not in plan(voice,uid="third").hint
    assert "不悦" not in plan(voice,multi=True).hint
    assert "不悦" not in plan(voice,"我失眠了").hint
    assert "已淡" in plan(voice,now=4700).hint
    assert "已淡" not in plan(voice,now=5900).hint
    sent(voice,"好啦",3950,"对不起")
    assert "不悦" not in plan(voice).hint


def test_actual_sent_only(voice):
    sent(voice,"不许这么叫",segments=[])
    sent(voice,"不许这么叫",group_id="")
    assert "不悦" not in plan(voice).hint
    for i in range(36):
        sent(voice,f"吾辈倒是觉得好奇{i}？")
    state=voice.store.get_kv(voice.scope("g","p"))
    assert len(state["recent"])==30
    assert "好奇35" not in json.dumps(state,ensure_ascii=False)
    assert "连续提问" in plan(voice).hint



def test_group_voice_delivery_updates_only_after_send(tmp_path):
    import asyncio

    from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

    async def run():
        sent = []
        seen = []

        async def generate(ctx, decision):
            seen.append(ctx)
            return "嗯哼"

        _, scheduler, store = _make_scheduler(tmp_path, sent_records=sent, reply_generator=generate)

        async def approve(*args):
            return _jev_answers()

        scheduler.decider.bind_jev_evaluator(approve)
        try:
            await scheduler.ingest_message(umo="qq:GroupMessage:123", group_id="123", user_id="u",
                                           sender_name="小林", text="饱饱", msg_id="m1", bot_id="bot",
                                           mentioned_users=["bot"])
            await asyncio.sleep(0.25)
            assert len(sent) == 1 and seen[0].extra["expression_mode"] == "reaction"
            assert "实质回复" not in "".join(seen[0].system_blocks)
            key = scheduler.social_voice.scope(seen[0].umo, seen[0].persona_id)
            assert len(store.get_kv(key)["recent"]) == 1
        finally:
            await scheduler.close()
            store.close()
    asyncio.run(run())
