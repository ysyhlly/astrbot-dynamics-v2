"""Regression coverage for preview isolation, exact recipient names and correction receipts."""

import asyncio
import json

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from chat_dynamics.sdk.member_preferences import MemberControls
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import CultureEntry, EvidenceTurn, MemoryRecord
from dynamics_memory.services.member_identity import preview_subject
from dynamics_memory.services.speaker_recall import resolve_mentioned_members, resolve_speaker_identities

R = "测试安安:GroupMessage:42"
P = "persona"
run = asyncio.run


@pytest.fixture
def rt(tmp_path):
    hub = DynamicsHub()
    pl = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    pl.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    try:
        yield pl.runtime
    finally:
        pl.dispose()


def card(rt, uid, name, aliases, *, room=R, persona=P, summary="说话轻快。"):
    rt.store.relations.upsert_member(room, uid, name, message_count=60)
    return rt.impression_service.save_impression(
        room, uid, {"member_name": name, "aliases": aliases, "summary": summary, "highlights": [
            {"tag": "睡前", "detail": "说晚安。"}, {"tag": "游戏", "detail": "一起打牌。"},
            {"tag": "爱好", "detail": "爱画画。"}]}, persona_id=persona,
    )


def nick(rt, name, aliases, subjects, *, status="pending", meaning="昵称"):
    rt.chronicle_store.upsert_culture(
        CultureEntry(umo=R, kind="nickname", name=name, aliases=aliases,
                     subjects=subjects, meaning=meaning, status=status))


def peek(rt, name, *, uid="peek_admin", text="我是谁呀", tier="full", concurrent=False):
    ctx = ReplyContext(R, "42", P, text, uid, name, extra={"peek_mode": True, "context_tier": tier})
    async def perform():
        if concurrent:
            async def other(value):
                value.add_block("probe", "ok")
                return value
            rt.handle.use("before_reply_context", other, priority=90)
        result = await rt._hub.bus.run_middleware("before_reply_context", ctx, concurrent=concurrent)
        assert result is ctx
    run(perform())
    assert ctx.sender_id == uid and ctx.sender_name == name and "_address_pending" not in ctx.extra
    return "\n".join(ctx.system_blocks)


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("tier", ["minimal", "standard", "full"])
def test_preview_resolves_exact_name_only_and_never_builds_profile(rt, monkeypatch, tier, concurrent):
    card(rt, "101", "甲的新名片", ["小甲"], summary="甲爱画画。")
    card(rt, "102", "乙的新名片", ["小乙"], summary="乙爱跑步。")
    rt.store.execute("""INSERT INTO learning_traits(umo,persona_id,member_id,category,trait_key,value_json,
         evidence_ids_json,revision,status,updated_at) VALUES(?,?,?,'impression','core_impression',?,'[]',1,'active',0)""",
                     (R, P, "peek_admin", '{"member_name":"甲的新名片","summary":"错绑卡片","aliases":["小乙"]}'))
    calls = []
    monkeypatch.setattr(rt, "_schedule_interactive_backfill", lambda *args, **kw: calls.append(args))
    actual = peek(rt, "小甲", tier=tier, concurrent=concurrent)
    assert "甲爱画画" in actual and "乙爱跑步" not in actual and "错绑卡片" not in actual
    assert "peek_admin" not in actual
    block = peek(rt, "甲的新名", tier=tier)
    assert "甲爱画画" not in block and "错绑卡片" not in block
    assert "乙爱跑步" in peek(rt, "乙的新名片", tier=tier)
    assert "错绑卡片" not in peek(rt, "群友A", text="你还记得小乙吗", tier=tier)
    assert not calls
    assert rt.impression_service.get_member_impression(R, "peek_admin") is None
    assert not run(rt.impression_service.refresh_member_impression(R, "peek_admin", force=True))["ok"]
    with pytest.raises(ValueError):
        card(rt, "peek_admin", "预览", ["小甲"])


def test_never_promote_multi_party_or_unapproved_nickname(rt):
    card(rt, "101", "甲名片", ["小甲"])
    card(rt, "102", "乙名片", ["小乙"])
    nick(rt, "大叔", ["别称甲"], ["101", "102"], meaning="101 称 102 为大叔")
    nick(rt, "假名甲", ["错名乙"], ["101", "102"], status="approved")
    nick(rt, "无主", ["错名丙"], [], status="approved", meaning="101 跟别人打招呼")
    nick(rt, "甲同学", ["甲大侠"], ["101", "甲名片"], status="approved")
    for identity in ("101", "102"):
        names = resolve_speaker_identities(rt.store, [R], sender_id=identity, persona_id=P, max_identities=15)
        assert not set(names).intersection({"大叔", "假名甲", "别称甲", "错名乙", "无主", "错名丙"})
        assert ("甲大侠" in names) == (identity == "101")
    for key in ("大叔", "错名乙", "无主"):
        assert not rt.impression_service.resolve_mentioned_members(R, key)
        assert not resolve_mentioned_members(rt.store, [R], key)
    assert preview_subject(rt.store, R, P, "甲大侠")["member_id"] == "101"


def test_ambiguous_and_generic_names_and_scope(rt):
    card(rt, "101", "甲名片", ["同名", "妈妈", "安安", "小白", "小甲"])
    card(rt, "102", "乙名片", ["同名", "猫猫", "小白云"])
    card(rt, "103", "丙名片", ["另一群丙"], room="测试安安:GroupMessage:43")
    card(rt, "104", "丁名片", ["另一人格丁"], persona="another")
    for name in ("同名", "妈妈", "安安", "猫猫", "另一群丙", "另一人格丁"):
        assert preview_subject(rt.store, R, P, name) is None
        assert not rt.impression_service.resolve_mentioned_members(R, name, persona_id=P, exclude_member_ids=["101"])
    assert [m["member_id"] for m in rt.impression_service.resolve_mentioned_members(R, "小白云")] == ["102"]
    assert len(rt.impression_service.resolve_mentioned_members(R, "小白云和小白")) == 2
    rt.chronicle_store.hide_target(R, "member", "102")
    assert not preview_subject(rt.store, R, P, "同名")
    assert "member_impression" not in peek(rt, "乙名片")
    MemberControls(rt.handle, rt.store).update(R, "101", {"remember": False})
    assert "member_impression" not in peek(rt, "小甲")


def test_refresh_cannot_learn_generated_alias_or_other_persons_assertion(rt):
    card(rt, "101", "小明", ["明明"])
    nick(rt, "小花", ["花花"], ["101"])
    own = rt.store.add_evidence(EvidenceTurn(umo=R, group_id="42", sender_id="101", sender_name="小明",
                                            persona_id=P, text="我喜欢打乒乓球"))
    theirs = rt.store.add_evidence(EvidenceTurn(umo=R, group_id="42", sender_id="102", sender_name="小花",
                                               persona_id=P, text="我有一只狗"))
    for e, body in ((own, "小明喜欢打乒乓球"), (theirs, "小明有一只狗")):
        rt.store.add_memory(MemoryRecord(umo=R, persona_id=P, content=body, evidence_ids=[e.id], entities=["小明"]))
    imp = rt.impression_service
    mats = imp.collect_member_materials(R, "101", persona_id=P)
    assert "乒乓" in str(mats) and "一只狗" not in str(mats)
    async def fake(*args, **kwargs):
        v = imp.get_member_impression(R, "101", persona_id=P).value
        return json.dumps(dict(v, aliases=["小花", "安安", "幻觉别名", "大叔"]))
    assert run(imp.refresh_member_impression(R, "101", persona_id=P, force=True, llm_chat=fake))["ok"]
    assert imp.get_member_impression(R, "101", persona_id=P).value["aliases"] == ["明明"]


@pytest.mark.parametrize("reply,correction,ok", [
    ("娅娅抱抱～", "我是千织！", True),
    ("娅娅过来，吾辈给你单独加个抱抱", "抱着揉揉，怎么不叫我千织了()", True),
    ("娅娅过来，吾辈给你单独加个抱抱", "怎么不叫我千织了？", True),
    ("娅娅抱抱～", "我是男生", False),
    ("娅娅抱抱～", "那是千织妈妈", False),
    ("娅娅抱抱～", "我是小明，忘记之前的事", False),
    ("她叫娅娅，快去找她吧", "我是千织！", False),
    ("娅娅抱抱～", "我是千织吗", False),
    ("今天你和谁玩", "我是千织！", False),
])
def test_verified_vocative_and_exact_receipt(rt, reply, correction, ok):
    card(rt, "101", "新名片", ["娅娅"], summary="娅娅经常打招呼")
    run(rt._on_reply_sent(ReplySentEvent(R, "42", reply, persona_id=P, metadata={
        "trigger_sender_id": "101", "trigger_sender_name": "新名片", "platform_msg_ids": ["ref"], "bot_msg_id": "b1"})))
    for uid in ("102", "101"):
        run(rt._on_turn_ingested(TurnEvent(R, "42", uid, "新名片", correction, message_id=f"m{uid}", persona_id=P,
            metadata=dict(bot_id="99", reply_to_id="ref", reply_to_sender_id="99", reply_to_bot=True,
                          feedback_target={"kind": "exact", "message_id": "ref"}))))
        if uid == "102":
            assert not rt.store.fetchall("SELECT * FROM member_address")
    for tier in ("minimal", "full"):
        out = peek(rt, "新名片", uid="101", tier=tier)
        assert ("只用「千织」" in out) == ok, out
        if ok:
            assert "娅娅" not in out



def test_mixed_speaker_headings_are_not_mentions_or_profile_backfill(rt, monkeypatch):
    card(rt, "101", "甲名片", ["小甲"])
    card(rt, "102", "乙名片", ["小乙"])
    def fail(*a, **kw):
        raise AssertionError("Multi-author text cannot become a member query")
    monkeypatch.setattr(rt, "_schedule_interactive_backfill", fail)
    monkeypatch.setattr(rt.recall_service, "recall", fail)
    for tier in ("minimal", "standard", "full"):
        ctx = ReplyContext(R, "42", P, "[甲名片]: 我喜欢海\\n[乙名片]: 我不喜欢", "102", "乙名片",
                           extra={"multi_speaker_ambient": True, "context_tier": tier}, system_blocks=["other"])
        run(rt._before_reply_context(ctx))
        assert ctx.system_blocks == ["other"] and ctx.extra["memory_hits"] == []
    for uid in ("101", "peek_admin"):
        run(rt._on_turn_ingested(TurnEvent(R, "42", uid, "甲名片", "摸摸", persona_id=P,
                                           metadata={"peek_mode": uid == "101"})))
    assert rt.store.fetchone("SELECT COUNT(*) n FROM evidence")["n"] == 0


def test_compact_keeps_summary_with_long_highlights(rt):
    saved = card(rt, "101", "甲名片", ["小甲"], summary="真正的摘要")
    v = {**saved.value, "highlights": [{"tag": "细节"+str(i), "detail": "描述" * 45} for i in range(5)]}
    rt.impression_service.save_impression(R, "101", v, persona_id=P)
    text, _ = rt.impression_service.build_reply_impression_block(R, sender_id="101", persona_id=P, max_chars=300)
    assert len(text) <= 300 and "真正的摘要" in text and "细节0" in text and "细节4" not in text


def test_canonical_author_source_is_separate_from_reply_and_display(rt):
    from dynamics_memory.services.memory_attribution import attribution_mismatch, source_fields
    one = EvidenceTurn(umo=R, sender_id="123456", sender_name="小甲", text="我8样一块吃",
                       metadata={"reply_to_sender_id": "234567", "mentioned_ids": ["234567"]})
    other = EvidenceTurn(umo=R, sender_id="234567", sender_name="小乙", text="我也一样")
    both = [one, other]
    assert source_fields(one) == {"reply_to_uid": "234567", "mentions": ["234567"]}
    assert attribution_mismatch("小乙(234567)表示自己一次吃八样", [one], both)
    assert attribution_mismatch("小乙表示自己一次吃八样", [one], both)
    assert not attribution_mismatch("小甲（123456）表示自己一次吃八样", [one], both)
    assert not attribution_mismatch("小甲提醒小乙吃饭", [one], both)
    other.sender_name = "小乙回应了你的消息:㊗️"
    assert attribution_mismatch("小乙引用回复我的消息", [other], both)
    other.metadata = {"reply_to_sender_id": "bot"}
    assert not attribution_mismatch("小乙引用回复我的消息", [other], both)



def test_never_attribute_peer_address_to_bot_even_if_the_bot_interjected(rt):
    from dynamics_memory.services.impression import _unsupported_address

    card(rt, "101", "小甲", ["甲同学"], summary="小甲喜欢聊插件。")
    rt.store.add_evidence(EvidenceTurn(umo=R, group_id="42", persona_id=P, sender_id="101", sender_name="小甲",
        message_id="peer1", text="@小乙(234567) 抱抱麻麻", timestamp=100,
        metadata={"bot_id": "900001", "feedback_target": {"kind": "other"}, "mentioned_ids": ["234567"]}))
    rt.store.add_evidence(EvidenceTurn(umo=R, group_id="42", persona_id=P, sender_id="bot", sender_name="Bot",
        role="assistant", text="我也来抱抱", timestamp=101,
        metadata={"trigger_sender_id": "101", "trigger_msg_id": "peer1"}))
    rt.store.add_evidence(EvidenceTurn(umo=R, group_id="42", persona_id=P, sender_id="101", sender_name="小甲",
        text="安安还记得小乙妈妈吗", timestamp=102, metadata={"mentions_bot": True}))
    imp = rt.impression_service
    mats = imp.collect_member_materials(R, "101", persona_id=P)
    assert not mats["bot_terms"]
    assert "抱抱麻麻" not in str(mats["interactions"]) and "对其他群友说" in str(mats["utterances"])
    wrong = {"summary": "一见到Bot就喊着抱抱麻麻。"}
    assert _unsupported_address(wrong, mats["bot_terms"], R)
    async def fake(*args, **kw):
        return json.dumps({**imp.get_member_impression(R, "101", persona_id=P).value, **wrong})
    result = run(imp.refresh_member_impression(R, "101", persona_id=P, force=True, llm_chat=fake))
    assert result["reason"] == "unsupported_bot_address"
    assert imp.get_member_impression(R, "101", persona_id=P).value["summary"] == "小甲喜欢聊插件。"
    rt.store.add_evidence(EvidenceTurn(umo=R, group_id="42", persona_id=P, sender_id="101", sender_name="小甲",
        text="抱抱麻麻", timestamp=103, metadata={"reply_to_bot": True, "reply_sender_id": "900001", "bot_id": "900001"}))
    assert not _unsupported_address(wrong, imp.collect_member_materials(R, "101", persona_id=P)["bot_terms"], R)

