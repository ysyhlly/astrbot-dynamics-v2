import time
from types import SimpleNamespace

import pytest

from chat_dynamics.models import ParticipationDecision
from chat_dynamics.sdk import ReplyContext, ReplySentEvent
from chat_dynamics.services.comfort import TOUCH, finish
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.social_voice import SocialVoice


@pytest.fixture
def voice():
    state={}
    return SocialVoice(SimpleNamespace(get_kv=state.get,set_kv=state.__setitem__))


def plan(voice, text="刚写好的稿子找不回来了，好难过", uid="a", direct=True, multi=False, **signals):
    ctx=ReplyContext("g","g","p",text,sender_id=uid)
    d=ParticipationDecision(True,"reply","casual")
    p=voice.plan(umo="g",persona="p",uid=uid,text=text,decision=d,tier="minimal",multi=multi,ongoing=False)
    ctx.extra.update(expression_mode=p.mode,comfort_history=signals)
    ctx.add_block("dynamics_goal",p.hint)
    voice.prepare_comfort(ctx,direct=direct,ongoing=False,multi=multi)
    return ctx


def sent(voice,ctx,reply):
    voice.record(ReplySentEvent("g","g",reply,[reply],"p",time.time(),dict(trigger_sender_id=ctx.sender_id,trigger_text=ctx.trigger_text,is_direct=True)))


def test_relation(voice):
    assert plan(voice).extra["comfort_kind"]=="company"
    assert plan(voice,direct_count=6).extra["comfort_kind"]=="hug"
    close=plan(voice,direct_count=6,invites=3)
    assert close.extra["comfort_kind"]=="close"
    assert "靠一会儿" in build_reply_inputs(close)[0]
    assert plan(voice,direct_count=6,invites=3,declined=True).extra["comfort_kind"]=="company"
    assert plan(voice,direct_count=6,invites=3,distant=True).extra["comfort_kind"]=="company"
    assert plan(voice,direct_count=6,direct=False).extra["comfort_kind"]=="company"
    assert plan(voice,"我又输了一把哈哈",direct_count=6).extra["comfort_kind"]=="pat"


def test_boundary_and_scope(voice):
    voice.note_boundary("g","p","a","别抱我",time.time())
    assert not TOUCH.search(finish(plan(voice,direct_count=12), "摸摸头"))
    assert plan(voice,uid="b",direct_count=12).extra["comfort_kind"]=="hug"
    assert finish(plan(voice,"别抱我"),"手早撒了")=="好"
    assert plan(voice,"想要抱抱").extra["comfort_kind"]=="hug"
    assert plan(voice,direct_count=6).extra["comfort_kind"]=="company"


@pytest.mark.parametrize("text",["我好累，怎么办","我又输了一把哈哈，怎么打","朋友说她好难过","我已经不难过了","想死，好累","今天好累，只想吐槽","我好开心","稿子没了，怎么恢复","怎么安慰她","这手气给我笑死了"])
def test_not_comfort(voice,text):
    assert "comfort_kind" not in plan(voice,text,direct_count=10).extra


def test_no_repeat(voice):
    assert "comfort_kind" not in plan(voice,multi=True).extra
    outputs=[]
    for _ in range(8):
        ctx=plan(voice,direct_count=10)
        reply=finish(ctx,"抱抱")
        sent(voice,ctx,reply)
        outputs.append(reply)
    assert outputs[0]=="抱抱" and not TOUCH.search(outputs[1])
    assert len(set(outputs))>=6
    assert all(x!=y for x,y in zip(outputs,outputs[1:], strict=False))
    assert finish(plan(voice),"[SKIP]")=="[SKIP]"


def test_direct_request_and_tail(voice):
    assert finish(plan(voice,"摸摸头"),"摸摸，太惨了")=="摸摸"
    assert finish(plan(voice,"抱抱我"),"抱抱你，先去休息")=="抱抱你"
    assert finish(plan(voice,"我好累"),"辛苦啦，好好歇会儿")=="辛苦啦"



def test_scoped_history(tmp_path):
    from chat_dynamics.sdk import DynamicsHub
    from dynamics_memory.main import DynamicsMemoryPlugin
    from dynamics_memory.models import EvidenceTurn
    plugin=DynamicsMemoryPlugin(hub=DynamicsHub(),data_dir=tmp_path)
    try:
        for index in range(5):
            plugin.store.add_evidence(EvidenceTurn(umo="g",sender_id="a",persona_id="p",text="抱抱",
                                      timestamp=time.time()-index*86400,metadata={"mentions_bot":True}))
        ctx=ReplyContext("g","g","p","我好难过",sender_id="a")
        history=plugin.runtime._comfort_history(ctx,"p")
        assert history["direct_count"] == 5 and history["invites"] == 5
        assert not plugin.runtime._comfort_history(ctx,"another")["invites"]
        ctx.sender_id="other"
        assert not plugin.runtime._comfort_history(ctx,"p")["invites"]
        ctx.sender_id="a"
        ctx.umo="other"
        assert not plugin.runtime._comfort_history(ctx,"p")["invites"]
    finally:
        plugin.dispose()


def test_comfort_scheduler(tmp_path):
    import asyncio

    from test_rhythm_pacing_and_batch import _jev_answers, _make_scheduler

    async def run():
        sent=[]
        seen=[]
        async def generate(ctx, decision):
            seen.append(ctx.extra.get("comfort_kind"))
            return "抱抱，吾辈建议你下次早点睡"
        _, scheduler, store=_make_scheduler(tmp_path,sent_records=sent,reply_generator=generate)
        async def approve(*args):
            return _jev_answers()
        scheduler.decider.bind_jev_evaluator(approve)
        try:
            await scheduler.ingest_message(umo="qq:GroupMessage:123",group_id="123",user_id="u",
                 sender_name="小林",text="想要抱抱",msg_id="m1",bot_id="bot",mentioned_users=["bot"])
            await asyncio.sleep(.25)
            assert seen==["hug"] and sent[0][2]=="抱抱"
        finally:
            await scheduler.close()
            store.close()
    asyncio.run(run())
