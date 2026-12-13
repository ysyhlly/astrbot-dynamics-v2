import asyncio
from types import SimpleNamespace as NS

from chat_dynamics.services import group_interaction as gi
from chat_dynamics.services.social_voice import SocialVoice, _key
from chat_dynamics.models import ParticipationDecision


def test_keep_anchor_and_skip_other_topic():
    nodes = {str(i): NS(topic_id=("A" if i % 2 else "B"), reply_to_id="1") for i in range(18)}
    history = [dict(id=str(i),user_id="a") for i in range(16)]
    route = NS(topic_id="A",topic_confidence=.91)
    result = gi.focused_history(history,NS(nodes=nodes),route,"17","a",5)
    assert result[0]["id"] == "1" and all(int(r["id"]) % 2 for r in result)
    assert result[-1]["id"] == "15" and len(result)<=5
    route.topic_confidence=.2
    assert gi.focused_history(history,NS(nodes=nodes),route,"17","a") == history


def test_shared_bit_needs_both_members_and_cooldown():
    state = {}
    for t in (10000,11000):
        gi.learn_member(state,"one","一发入魂","好",t)
    assert not gi.member_hint(state,"one","抽卡",40000)
    gi.learn_member(state,"one","一发入魂","一发入魂",40000)
    assert not gi.member_hint(state,"one","抽卡",40001)
    assert not gi.member_hint(state,"two","抽卡",63000)
    assert "一发入魂" in gi.member_hint(state,"one","抽卡",63000)
    assert "一发入魂" not in gi.member_hint(state,"one","奶茶",63000)
    gi.learn_member(state,"one","别提这个了","好",64000)
    assert "边界" in gi.member_hint(state,"one","抽卡",93000)
    assert not state["members"]["one"]["bits"]


def test_habits_bound_to_member():
    state={}
    for i in range(6):
        gi.learn_member(state,_key("a"),"笑死哈哈","嗯",1000+i)
    d=ParticipationDecision(True,"reply","casual")
    def hint(uid,multi=False):
        return SocialVoice._plan(state,uid,"刚看完",d,"minimal",multi,False,2000).hint
    assert "常玩梗" in hint("a") and "常玩梗" not in hint("b") and "常玩梗" not in hint("a",True)
    assert "常玩梗" not in gi.member_hint(state,_key("a"),"好",4000000)


def test_motivation():
    route=NS(topic_id="topic",topic_confidence=.8)
    dag=NS(get_recent_nodes=lambda n:[NS(is_bot=True,topic_id="topic",timestamp=1000)])
    assert "进展" in gi.motive("终于通过了",route,dag,1100)
    assert not gi.motive("后来呢",route,dag,1900)
    assert not gi.motive("别提了",route,dag,1100)
    assert "兴趣" in gi.motive("小说剧情真好",route,dag,2100)


def test_sampling_is_per_call():
    class Provider:
        provider_config={"custom_extra_body":{"other":True}}
        async def text_chat(self, **kw):
            await asyncio.sleep(0)
            return self.provider_config["custom_extra_body"]
    shared=Provider()
    context=NS(get_provider_by_id=lambda pid:shared)
    async def fallback(**kwargs):
        return "default"
    async def run():
        kw=dict(chat_provider_id="localhost/qwen4-35b-a3b-cyber",prompt="p",system_prompt="s")
        a,b=await asyncio.gather(*(gi.generate(context,fallback,kw,p) for p in ("recall","banter")))
        assert a["temperature"] < b["temperature"] and a["other"]
        assert shared.provider_config=={"custom_extra_body":{"other":True}}
        assert await gi.generate(context,fallback,kw,"")=="default"
        assert await gi.generate(context,fallback,dict(kw,chat_provider_id="backup"),"support")=="default"
    asyncio.run(run())


def test_sampling_roles():
    ctx=NS(group_id="g",trigger_text="上次买的",extra=dict(expression_mode="answer",tool_profile="lean"))
    assert gi.sampling_mode(ctx)=="recall"
    ctx.extra["is_private"]=True
    assert not gi.sampling_mode(ctx)
    ctx.extra.update(is_private=False,tool_profile="full")
    assert not gi.sampling_mode(ctx)



def test_only_weak_ambient_calibration_is_filtered():
    dec=NS(backend="builtin:jev:ambient_calibrated",join_probability=.18)
    assert gi.skip_unmotivated(dec,"")
    assert not gi.skip_unmotivated(dec,"兴趣")
    dec.join_probability=.25
    assert not gi.skip_unmotivated(dec,"")
    dec.backend="builtin:direct"
    dec.join_probability=.11
    assert not gi.skip_unmotivated(dec,"")


def test_no_reply_required_to_set_boundary():
    data={}
    voice=SocialVoice(NS(get_kv=data.get,set_kv=data.__setitem__))
    voice.note_boundary("g","p","a","别拿我开玩笑",100)
    state=data[voice.scope("g","p")]
    assert state["members"][_key("a")]["quiet"]
    assert not gi.STOP.search("别用旧版插件")
    assert not gi.STOP.search("别开空调")
