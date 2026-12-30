"""Exercise both extraction modes through the plugin's normal entry point and an offline gateway."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import PERSONA_REDLINE_POLICY, UNIFIED_EXTRACTION_SYSTEM_PROMPT
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services.extraction_commit import local_profile
from dynamics_memory.services.text_utils import index_text

ROOM = "qq:GroupMessage:12345"
PERSONA = "p"


@pytest.fixture
def plugin(tmp_path):
    instance = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    instance.config.update(raw_memory_groups="12345", lean_extraction_groups=ROOM, enable_vectors=False)
    try:
        yield instance
    finally:
        instance.dispose()


def add(plugin, text, uid="u1", **kw):
    return plugin.store.add_evidence(EvidenceTurn(ROOM, uid, text, persona_id=PERSONA, **kw))


def remember(plugin, text, uid="u1", kind="factual", **kw):
    previous = add(plugin, text, uid, timestamp=time.time()-60, extracted=True, **kw)
    return plugin.store.add_memory(MemoryRecord(
        ROOM, text, persona_id=PERSONA, evidence_ids=[previous.id], atom_type=kind,
    ), indexed_tokens=index_text(text))


def extract(plugin, chat):
    plugin.runtime._hub.llm.bind_chat(chat)
    return asyncio.run(plugin.extraction_service.extract_pending_turns(ROOM, min_turns=1))


def test_lean_drops_reported_chat_before_embedding_but_keeps_evidence_and_commitment(plugin):
    plugin.config["enable_vectors"] = True
    embed = AsyncMock(return_value=[[0.2, 0.8]])
    plugin.runtime._hub.llm.bind_embed(embed)
    target = {"mentioned_ids": ["123456"], "reply_to_sender_id": "123456", "reply_to_id": "yesterday"}
    denial = add(plugin, "@小雨(123456) 不是", metadata=target)
    joke = add(plugin, "@小雨(123456) 你以为打麻将呢", metadata=target)
    reply = add(plugin, "@小雨(123456) 病娇姐姐回来了", metadata=target)
    chant = "大家快醒醒！我们今年只能活两天了！" * 4
    original = add(plugin, chant)
    repeat = add(plugin, chant, uid="u2")
    emoji = add(plugin, "🥒")
    reaction = add(plugin, "我太喜欢🥒了")
    plan = add(plugin, "@小雨(123456) 周五晚上八点一起打麻将", metadata=target)
    candidates = [
        ("episodic", "小蓝回复小雨「不是」。", [denial.id]),
        ("episodic", "小蓝回复小雨时打趣道「你以为打麻将呢」。", [joke.id]),
        ("episodic", "小蓝回复小雨时说「病娇姐姐回来了」。", [reply.id]),
        ("episodic", "小蓝在群内发送年末倒计时玩笑，小绿随后复读了相同内容。", [original.id, repeat.id]),
        ("preference", "小蓝表示自己非常喜欢黄瓜。", [emoji.id, reaction.id]),
        ("planned", "小蓝和小雨约好周五晚上八点打麻将。", [plan.id]),
    ]
    chat = AsyncMock(return_value=json.dumps({"memories": [
        {"atom_type": kind, "content": text, "evidence_ids": ids, "confidence": 0.99, "importance": 0.98}
        for kind, text, ids in candidates
    ]}))
    result = extract(plugin, chat)
    assert (result["items_skipped"], result["memories_added"], result["processed_turns"]) == (5, 1, 8)
    assert [m["content"] for m in plugin.store.list_memories(ROOM)["items"]] == [candidates[-1][1]]
    embed.assert_awaited_once()
    assert embed.await_args.args[0] == [candidates[-1][1]]
    payload = json.loads(chat.await_args.args[0])["evidence"]
    assert payload[3]["text"] == chant and payload[4]["same_text_as"] == original.id
    assert payload[4]["uid"] == "u2" and payload[4]["id"] == repeat.id and "text" not in payload[4]
    assert plugin.store.get_evidence(repeat.id).text == chant
    assert plugin.store.get_evidence(denial.id).text == denial.text
    assert not plugin.store.list_unextracted_evidence(ROOM)


def test_only_transient_reactions_need_no_model_or_summary_embedding(plugin):
    for text in ("🥒", "我太喜欢🥒了", "笑死我了！", "不是", "好喜欢这个！"):
        add(plugin, text)
    plugin.config["enable_vectors"] = True
    embed = AsyncMock()
    plugin.runtime._hub.llm.bind_embed(embed)
    chat = AsyncMock()
    assert extract(plugin, chat)["reason"] == "no_substantive_signal"
    chat.assert_not_awaited()
    embed.assert_not_awaited()
    assert plugin.store.fetchone("SELECT count(*) n FROM evidence WHERE extracted=1")["n"] == 5


@pytest.mark.parametrize("kind,text", [
    ("preference", "我喜欢吃黄瓜"), ("preference", "我从小就很喜欢🥒"),
    ("factual", "我对黄瓜过敏"), ("episodic", "我今天毕业了"), ("relational", "以后叫我小蓝"),
    ("factual", "我在杭州做工程师"), ("preference", "我不喜欢开玩笑"), ("relational", "不要这样叫我"),
    ("planned", "不是周五，改到周六"), ("planned", "约好的麻将局取消了"),
])
def test_lean_keeps_substantive_answers_even_if_the_model_quotes_them(plugin, kind, text):
    turn = add(plugin, text, metadata={"reply_to_sender_id": "u2"})
    chat = AsyncMock(return_value=json.dumps({"memories": [{
        "atom_type": kind, "content": f"小蓝回复小雨时说「{text}」。", "evidence_ids": [turn.id], "importance": 0.1,
    }]}))
    assert extract(plugin, chat)["memories_added"] == 1


def test_cited_acceptance_keeps_the_verified_plan_and_skips_the_chat_log(plugin):
    invitation = add(plugin, "明晚一起去攀岩吗？", "u2", extracted=True, message_id="invite")
    answer = add(plugin, "好", metadata={"reply_to_id": "invite", "reply_to_sender_id": "u2"})
    chat = AsyncMock(return_value=json.dumps({"memories": [
        {"atom_type": "episodic", "content": "小蓝回复了好", "evidence_ids": [answer.id]},
        {"atom_type": "planned", "content": "小蓝确认明晚去攀岩", "evidence_ids": [answer.id]},
    ]}))
    result = extract(plugin, chat)
    assert result["memories_added"] == result["items_skipped"] == 1
    plan = plugin.store.list_memories(ROOM)["items"][0]
    assert plan["atom_type"] == "planned" and plan["evidence_ids"] == [answer.id, invitation.id]


def test_lean_reply_log_still_allows_other_domains_and_legacy_mode(plugin):
    for lean in (True, False):
        plugin.config["lean_extraction_groups"] = ROOM if lean else ""
        turn = add(plugin, "这时候就该开香槟", metadata={"reply_to_sender_id": "u2"})
        chat = AsyncMock(return_value=json.dumps({
            "memories": [{"atom_type": "episodic", "content": "小蓝回复「这时候就该开香槟」。", "evidence_ids": [turn.id]}],
            "events": [{"kind": "activity", "title": "庆祝", "detail": "一起开香槟", "evidence_ids": [turn.id]}],
        }))
        result = extract(plugin, chat)
        assert result["memories_added"] == int(not lean)
        assert result["events_queued"] == 1


def test_greeting_batch_atomic_retry_and_scope_switch(plugin, monkeypatch):
    turns = [add(plugin, text) for text in ("大家早上好！", "你们好", "[图片]", "晚上好呀", "😆")]
    chat = AsyncMock(return_value='{"memories":[]}')
    ack = plugin.store.mark_evidence_extracted

    def interrupted(ids):
        ack(ids)
        raise sqlite3.OperationalError("retry")

    monkeypatch.setattr(plugin.store, "mark_evidence_extracted", interrupted)
    assert extract(plugin, chat)["processed_turns"] == 0
    assert plugin.store.list_unextracted_evidence(ROOM) == turns
    monkeypatch.setattr(plugin.store, "mark_evidence_extracted", ack)
    assert extract(plugin, chat)["reason"] == "no_substantive_signal"
    assert not plugin.store.list_unextracted_evidence(ROOM)
    chat.assert_not_awaited()
    assert len(plugin.store.get_evidence_by_ids(ROOM, [t.id for t in turns])) == len(turns)
    plugin.config["raw_memory_groups"] = "other"
    add(plugin, "大家早上好！")
    assert extract(plugin, chat)["processed_turns"] == 1
    chat.assert_awaited_once()
    assert chat.await_args.kwargs["system"] == UNIFIED_EXTRACTION_SYSTEM_PROMPT


@pytest.mark.parametrize("text,metadata", [
    ("好", {"reply_to_sender_id": "u2", "reply_to_id": "123"}),
    ("好，就明天", {}), ("改到周五", {}), ("不了", {}), ("好的", {"mentioned_ids": ["u2"]}),
    ("早上好是我们的通关暗号", {}), ("我承诺", {}), ("明天取消", {}), ("鸽", {}),
])
def test_short_meaningful_turns_reach_extractor(plugin, text, metadata):
    turn = add(plugin, text, metadata=metadata)
    chat = AsyncMock(return_value='{"memories":[]}')
    assert extract(plugin, chat)["processed_turns"] == 1
    chat.assert_awaited_once()
    row = json.loads(chat.await_args.args[0])["evidence"][0]
    assert row["id"] == turn.id and row["text"] == text and row["uid"] == turn.sender_id


def test_empty_memories_still_admit_other_domains_and_keep_attribution(plugin):
    turns = [
        add(plugin, "我和小雨一起完成了项目发布", sender_name="小蓝"),
        add(plugin, "我和小蓝通宵发布了项目", "u2", sender_name="小雨"),
        add(plugin, "开香槟就是庆祝项目成功", sender_name="小蓝", metadata={"reply_to_sender_id": "u2"}),
        add(plugin, "开香槟专门用来庆祝达成里程碑", "u2", sender_name="小雨同学"),
        add(plugin, "恭喜大家", "bot", role="assistant"),
    ]
    ids = [t.id for t in turns]
    data = {
        "memories": [],
        "traits": [{"category": "slang", "member_id": "", "trait_key": "开香槟",
                    "value": {"text": "庆祝项目发布"}, "reason": "多次使用", "evidence_ids": ids[2:4]}],
        "events": [{"kind": "achievement", "title": "新项目发布", "detail": "小蓝和小雨合作发布了项目。",
                    "importance": 2, "positive": True, "risk": False, "corroborated": True,
                    "participants": [{"uid": "u1", "role": 3}, {"uid": "u2", "role": 2}], "evidence_ids": ids[:2]}],
        "culture": [{"name": "开香槟", "kind": "slang", "meaning": "庆祝项目或里程碑达成",
                     "usage": "群内达成重要成果时使用", "risk": False,
                     "sources": [{"evidence_id": t.id, "quote": t.text, "support": "independent"}
                                 for t in turns[2:4]]}],
    }
    chat = AsyncMock(return_value=json.dumps(data))
    stats = extract(plugin, chat)
    assert stats["memories_added"] == 0 and stats["processed_turns"] == len(turns)
    assert stats["traits_queued"] == stats["events_admitted"] == stats["culture_approved"] == 1
    chat.assert_awaited_once()
    rows = json.loads(chat.await_args.args[0])["evidence"]
    assert [row["id"] for row in rows] == ids
    assert rows[2]["reply_to_uid"] == "u2" and rows[2]["uid"] == "u1" and "name" not in rows[2]
    assert rows[3]["name"] == "小雨同学" and rows[4]["role"] == "assistant"
    assert PERSONA_REDLINE_POLICY in chat.await_args.kwargs["system"]


@pytest.mark.parametrize("text,relation", [("改到周五", "correction"), ("不去了", "cancel")])
def test_find_speakers_older_plan_without_shared_words(plugin, text, relation):
    plan = remember(plugin, "明天参加读书会", kind="planned")
    for i in range(12):
        remember(plugin, f"常用桌面壁纸编号{i}", uid="other")
    remember(plugin, "改到周五的团建", uid="blocked", kind="planned")
    remember(plugin, "改到周五的展览", kind="planned", metadata={"recalled": True})
    plugin.config["access_control_disabled_ids"] = "blocked"
    turn = add(plugin, text)
    chat = AsyncMock(return_value=json.dumps({"memories": [{
        "content": text, "atom_type": "planned", "evidence_ids": [turn.id], "supersedes": [plan.id],
    }]}))
    stats = extract(plugin, chat)
    assert [m["id"] for m in json.loads(chat.await_args.args[0])["existing_memories"]] == [plan.id]
    assert stats["conflicts_queued"] == 1 and stats["relations"] == {relation: 1}
    assert plugin.store.get_memory(plan.id).status == "active"


def test_offered_topic_only_and_unseen_target_cannot_be_replaced(plugin):
    irrelevant = remember(plugin, "我喜欢数学")
    relevant = remember(plugin, "我家蓝猫叫布丁")
    for i in range(6):
        remember(plugin, f"其他成员的蓝猫叫团子{i}", uid="other")
    turn = add(plugin, "我家蓝猫喜欢吃鱼")
    chat = AsyncMock(return_value=json.dumps({"memories": [{
        "content": "蓝猫喜欢吃鱼", "evidence_ids": [turn.id], "supersedes": [irrelevant.id],
    }]}))
    stats = extract(plugin, chat)
    offered = json.loads(chat.await_args.args[0])["existing_memories"]
    assert offered[0]["id"] == relevant.id and len(offered) <= 3
    assert irrelevant.id not in {m["id"] for m in offered}
    assert stats["memories_added"] == 1 and stats["relations"] == {}


def test_local_profile_keeps_cache_prefix_and_evidence_layout(plugin):
    plugin.config["provider_settings_background_llm_provider_id"] = "localhost/gemma-4-12b-it-qat"
    add(plugin, "我今天搬家了")
    chat = AsyncMock(return_value='{"memories":[]}')
    assert extract(plugin, chat)["processed_turns"] == 1
    assert chat.await_args.kwargs["system"] == UNIFIED_EXTRACTION_SYSTEM_PROMPT + local_profile(True)[0]
    assert chat.await_args.kwargs["group_sampling"] == "memory_extract"
    assert json.loads(chat.await_args.args[0])["evidence"][0]["role"] == "user"


def test_cross_batch_commitment_rechecks_quote_and_owner(plugin):
    first = add(plugin, "要一起参加读书会吗？", "u2", message_id="m1", extracted=True)
    second = add(plugin, "好，就明天", metadata={"reply_to_sender_id": "u2", "reply_to_id": "m1",
                                            "reply_to_text": "不可信的引用副本"})
    chat = AsyncMock(return_value=json.dumps({"memories": [{
        "atom_type": "planned", "content": "明天参加读书会", "evidence_ids": [second.id],
    }]}))
    assert extract(plugin, chat)["memories_added"] == 1
    rows = json.loads(chat.await_args.args[0])["evidence"]
    assert len(rows) == 1 and rows[0]["id"] == second.id
    assert rows[0]["reply_context"]["text"] == first.text and rows[0]["reply_context"]["uid"] == "u2"
    plan = plugin.store.list_memories(ROOM)["items"][0]
    assert plan["evidence_ids"] == [second.id, first.id]
    for uid, expected in [("u2", 0), ("u1", 1)]:
        change = add(plugin, "改到周五", uid)
        chat = AsyncMock(return_value=json.dumps({"memories": [{
            "atom_type": "planned", "content": "周五参加读书会", "evidence_ids": [change.id],
            "supersedes": [plan["id"]],
        }]}))
        assert extract(plugin, chat)["conflicts_queued"] == expected
    plugin.store.update_evidence(first.id, hidden=True)
    assert plan["id"] not in {m["id"] for m in plugin.store.list_memories(ROOM)["items"]}


def test_forgotten_quote_never_enters_model_request(plugin):
    parent = add(plugin, "明天在车站见", "u2", message_id="invite", extracted=True)
    memory = plugin.store.add_memory(MemoryRecord(ROOM, parent.text, persona_id=PERSONA, evidence_ids=[parent.id]))
    plugin.store.delete_memory(memory.id)
    add(plugin, "就这么定了", metadata={"reply_to_id": "invite", "reply_to_sender_id": "u2"})
    chat = AsyncMock(return_value='{"memories":[]}')
    assert extract(plugin, chat)["processed_turns"] == 1
    assert parent.text not in chat.await_args.args[0]


def test_retracted_quote_during_generation_forces_clean_retry(plugin):
    parent = add(plugin, "一起去看演出？", "u2", message_id="m1", extracted=True)
    response = add(plugin, "好，就明天", metadata={"reply_to_sender_id": "u2", "reply_to_id": "m1"})

    async def withdraw(prompt, **kw):
        assert "reply_context" in json.loads(prompt)["evidence"][0]
        plugin.store.update_evidence(parent.id, hidden=True)
        return json.dumps({"memories": [{"content": "明天看演出", "evidence_ids": [response.id]}]})

    assert extract(plugin, withdraw)["processed_turns"] == 0
    assert plugin.store.list_unextracted_evidence(ROOM) == [response]
    assert not plugin.store.list_memories(ROOM)["items"]
    chat = AsyncMock(return_value='{"memories":[]}')
    assert extract(plugin, chat)["processed_turns"] == 1
    assert "reply_context" not in json.loads(chat.await_args.args[0])["evidence"][0]


def test_mode_rollback_during_inflight_analysis_leaves_pending_for_original_extractor(plugin):
    turn = add(plugin, "聊了很久的项目发布了")

    async def rollback(prompt, **kw):
        plugin.config["lean_extraction_groups"] = ""
        return '{"memories":[]}'

    assert extract(plugin, rollback)["processed_turns"] == 0
    assert plugin.store.list_unextracted_evidence(ROOM) == [turn]
    chat = AsyncMock(return_value='{"memories":[]}')
    assert extract(plugin, chat)["processed_turns"] == 1
    assert chat.await_args.kwargs["system"] == UNIFIED_EXTRACTION_SYSTEM_PROMPT
