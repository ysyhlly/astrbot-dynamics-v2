"""Check public portrait projection without real AstrBot, QQ, LLM or network access."""
import asyncio
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import IMPRESSION_TRAIT_KEY
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, LearningTrait

ROOM = "qq:GroupMessage:44"


@pytest.fixture
def memory(tmp_path):
    mem = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield mem
    finally:
        mem.dispose()


def evidence(mem, uid="alice", text="周末我试试新配方", room=ROOM, gid="44", persona="p", **kwargs):
    return mem.store.add_evidence(EvidenceTurn(umo=room, group_id=gid, persona_id=persona,
                                               sender_id=uid, sender_name="小雨", role="user", text=text, **kwargs))


def impression(mem, ids=(), **kwargs):
    return mem.store.upsert_trait(LearningTrait(
        umo=ROOM, persona_id=kwargs.get("persona", "p"), member_id="alice", category="impression",
        trait_key=IMPRESSION_TRAIT_KEY, evidence_ids=list(ids),
        value={"member_name":"小雨", "summary":kwargs.get("summary", "喜欢做饭"),
               "highlights":[{"tag":"烘焙","detail":"想试不同的配方"}]}))[0]


def test_display_no_second_profile_no_lookup_of_unscoped_or_hidden_data(memory):
    mem = memory
    ev = evidence(mem)
    impression(mem,[ev.id])
    impression(mem,persona="",summary="未分角色")
    impression(mem,persona="other",summary="别的角色")
    access = mem.member_portraits
    view = access.read(ROOM, "alice", "p")
    assert view["summary"] == "喜欢做饭" and view["name"] == "小雨"
    assert view["highlights"] == [("烘焙","想试不同的配方")]
    assert not view["samples"] and "周末" not in str(view)
    assert not access.read(ROOM,"alice","")
    assert not access.read("qq:FriendMessage:44","alice","p")
    assert not access.read("qq:GroupMessage:alice","alice","p")
    assert not access.read("qq:GroupMessage:44","44","p")
    assert not access.read("other:GroupMessage:44","alice","p")
    assert not access.read(ROOM,"alice","missing")
    mem.chronicle_store.hide_target(ROOM,"member","alice")
    assert not access.read(ROOM,"alice","p",samples=6)
    mem.chronicle_store.unhide_target(ROOM,"member","alice")
    restored = access.read(ROOM,"alice","p")
    assert restored["summary"] == view["summary"] and restored["revision"] != view["revision"]
    mem.store.update_evidence(ev.id,hidden=True)
    assert not access.read(ROOM,"alice","p")


def test_special_templates_only_get_visible_owned_speech(memory):
    ev = evidence(memory)
    impression(memory,[ev.id])
    evidence(memory,uid="bob",text="其他成员的消息")
    evidence(memory,text="不该显示的东西",hidden=True)
    evidence(memory,text="其他群的消息",room="qq:GroupMessage:45",gid="45")
    evidence(memory,text="不匹配的群号",gid="45")
    evidence(memory,text="其他人格的消息",persona="q")
    evidence(memory,text="这是私聊的消息",metadata={"is_private":True})
    evidence(memory,text="被污染的旧数据",metadata={"is_private":True})
    evidence(memory,text="手机号是123456789")
    evidence(memory,text="群里第二条消息")
    event = SimpleNamespace(get_group_id=lambda:"44",get_sender_id=lambda:"bob",persona_id="p",unified_msg_origin=ROOM)
    read = memory.member_portraits.for_event
    card = asyncio.run(read(event,"alice",samples=10))
    assert card["samples"] == [ev.text,"群里第二条消息"]
    assert asyncio.run(read(event,"alice",samples=1))["samples"] == ["群里第二条消息"]
    memory.config["access_control_disabled_ids"] = ["bob"]
    assert not asyncio.run(read(event,"alice"))
    memory.config["access_control_disabled_ids"] = ["alice"]
    assert not asyncio.run(read(event,"alice"))
    memory.config["access_control_disabled_ids"] = []
    event.get_group_id=lambda:"45"
    assert not asyncio.run(read(event,"alice"))


def test_private_and_disposal(memory):
    ev = evidence(memory)
    impression(memory,[ev.id])
    memory.config.update(filtering_settings_enable_group_to_private_recall=True,
                         filtering_settings_private_shared_group_instance_id="p",
                         filtering_settings_private_shared_group_sources=[ROOM])
    read = memory.member_portraits.read
    assert not read(ROOM,"alice","p",private_umo="qq:FriendMessage:bob")
    assert not read(ROOM,"alice","p",private_umo="other:FriendMessage:alice")
    assert not read(ROOM,"alice","p",private_umo="qq:GroupMessage:alice")
    card = read(ROOM,"alice","p",private_umo="qq:FriendMessage:alice",samples=30)
    assert card["summary"] == "喜欢做饭" and not card["samples"]
    memory.config["filtering_settings_enable_group_to_private_recall"]=False
    assert not read(ROOM,"alice","p",private_umo="qq:FriendMessage:alice")
    memory.dispose()
    assert not read(ROOM,"alice","p")


def test_materials_do_not_pair_nearby_answers_or_other_personas(memory):
    imp = memory.runtime.impression_service
    own = evidence(memory, text="我的蛋糕还需要烤多久呢",message_id="ask",timestamp=10)
    peer = evidence(memory, uid="bob", text="我要去剪头发了",message_id="peer",timestamp=11)
    evidence(memory, text="别的角色听到的内容",persona="other",message_id="wrong",timestamp=12)
    evidence(memory, text="打算下午出去走走",message_id="other",timestamp=13,
             metadata={"feedback_target":{"kind":"other"}})
    def reply(text, ref, target, ts):
        memory.store.add_evidence(EvidenceTurn(umo=ROOM,group_id="44",persona_id="p",sender_id="bot",
            text=text,role="assistant",timestamp=ts,metadata={"trigger_msg_id":ref,"trigger_sender_id":target}))
    reply("二十分钟","ask","alice",20)
    reply("剪得开心","peer","bob",21)
    reply("没有归属","","",22)
    reply("冒名的错误回复","ask","bob",23)
    mats=imp.collect_member_materials(ROOM,"alice",persona_id="p")
    assert len(mats["interactions"]) == 1 and "二十分钟" in mats["interactions"][0]
    assert own.id in mats["evidence_ids"] and peer.id not in mats["evidence_ids"]
    assert "别的角色" not in str(mats) and "剪得开心" not in str(mats)
    assert imp._count_member_interactions(ROOM,"alice","小雨",persona_id="p")==1


def test_hidden_foreign_evidence_cannot_surface_through_shared_card(memory):
    ev=evidence(memory,uid="bob")
    impression(memory,[ev.id])
    assert memory.member_portraits.read(ROOM,"alice","p")
    memory.chronicle_store.hide_target(ROOM,"member","bob")
    assert not memory.member_portraits.read(ROOM,"alice","p")
