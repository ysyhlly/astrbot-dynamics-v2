import pytest

from chat_dynamics.models import ParticipationDecision
from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services.group_interaction import sampling_mode
from chat_dynamics.services.host_adapter import build_reply_inputs
from chat_dynamics.services.social_voice import SocialVoice, _key


def choose(text, quiet=False, multi=False, tier="minimal", state="casual"):
    data={"members":{_key("a"):{"quiet":quiet,"time":900}}}
    d=ParticipationDecision(True,"reply",state)
    return SocialVoice._plan(data,"a",text,d,tier,multi,False,1000)


@pytest.mark.parametrize("text,expected",[
    ("刚写好的稿子找不回来了，好难过","listen"),
    ("不想听大道理，只想吐槽","listen"),
    ("好难过，怎么恢复文档","answer"), ("好难过，怎么办","support"),
    ("我只想吐槽，可我真的不想活了","support"),
    ("这个运气我真笑死了","curious"),
    ("这手气给我笑死了","curious"),
    ("我又输了一把哈哈","light"),
    ("又掉段了哈哈","light"),
    ("我又输了一把哈哈，怎么打","answer"),
    ("饱饱","reaction"),
    ("好耶","reaction"),
    ("剧情和战斗你更喜欢哪个","stance"),
    ("推理小说里怎么避免结尾硬反转？","answer"),
])
def test_vote_modes(text,expected):
    assert choose(text).mode==expected


def test_scope_and_quiet_boundary():
    assert choose("我又输了一把哈哈",quiet=True).mode=="light"
    assert choose("今天有啥好玩的",quiet=True).mode=="answer"
    assert choose("我又输了一把哈哈",multi=True).mode!="light"
    assert choose("这个运气我真笑死了",tier="full").mode=="answer"
    assert choose("我开箱出了个金色的哈哈").mode!="curious"
    assert choose("我只想吐槽，不用建议",quiet=True).mode=="listen"


def test_transient_examples_and_private_isolation():
    card="人物设定与边界\n【群聊语感示范（只学节奏与分寸，不照抄）】\n示范段落\n安安：[SKIP]"
    ctx=ReplyContext("qq:GroupMessage:g","g","p","这手气给我笑死了",
                     extra={"expression_mode":"curious","tool_profile":"lean"})
    assert sampling_mode(ctx)=="curious"
    prompt,_=build_reply_inputs(ctx,persona_prompt=card)
    assert "人物设定与边界" in prompt and "示范段落" not in prompt
    assert "其他设定" in build_reply_inputs(ctx,persona_prompt=card+"\n其他设定")[0]
    ctx.extra["is_private"]=True
    assert not sampling_mode(ctx)
    assert card in build_reply_inputs(ctx,persona_prompt=card)[0]



def test_recovery_question_without_context():
    for msg in ("稿子没了，怎么恢复？", "如何找回文件", "稿子丢了好难过，怎么恢复？"):
        choice = choose(msg)
        assert choice.mode == "answer" and "不假设软件" in choice.hint
    assert choose("稿子找不回来了好难过").mode=="listen"



def test_guard_preserves_evidence_and_quiet_turns():
    from chat_dynamics.services.group_interaction import guard_short_reply
    ctx=ReplyContext("qq:GroupMessage:g","g","p","这手气给我笑死了",sender_id="a",
                     extra={"expression_mode":"curious","tool_profile":"lean","routing":{"explicit_mention":True}})
    ctx.history=[dict(user_id="other",text="十连出金")]
    assert guard_short_reply(ctx,"抽了啥啊")=="咋回事呀"
    ctx.history.append(dict(user_id="a",text="十连出金"))
    assert guard_short_reply(ctx,"抽了啥啊")=="抽了啥啊"
    ctx.extra["expression_mode"]="light"
    assert guard_short_reply(ctx,"还打不打")=="还打不打"
    assert guard_short_reply(ctx,"吾辈笑出声")=="还继续吗"
    ctx.extra["routing"]={"explicit_mention":False}
    assert guard_short_reply(ctx,"吾辈笑出声")=="[SKIP]"
    ctx.extra["is_private"]=True
    assert guard_short_reply(ctx,"吾辈笑出声")=="吾辈笑出声"
