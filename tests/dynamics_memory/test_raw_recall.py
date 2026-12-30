"""Cold originals, source permission races and reply budgets on the normal memory entry points."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord, ReviewItem
from dynamics_memory.services import index_text, raw_recall
from dynamics_memory.services.memory_mode import raw_space
from dynamics_memory.services.recall import group_hits
from dynamics_memory.store import raw_index

ROOM = "安安:GroupMessage:12345"
SPEAKER = "24680"
PID = "room-persona"
YESTERDAY = (datetime.now(timezone(timedelta(hours=8))).replace(hour=12, minute=0) - timedelta(days=1)).timestamp()


@pytest.fixture
def env(tmp_path):
    hub = DynamicsHub()
    calls = []

    async def embed(texts, **kwargs):
        calls.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    hub.llm.bind_embed(embed)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={
        "enable_rerank": False, "raw_memory_groups": "12345", "learning_enabled": False,
    })
    try:
        yield SimpleNamespace(hub=hub, plugin=plugin, store=plugin.store, recall=plugin.recall_service, calls=calls)
    finally:
        plugin.dispose()


def add(env, text, *, sender=SPEAKER, name="小苗", room=ROOM, persona=PID, ts=YESTERDAY, **kw):
    turn = EvidenceTurn(umo=room, group_id=room.rsplit(":", 1)[1], persona_id=persona, sender_id=sender,
                        sender_name=name, timestamp=ts, text=text, **kw)
    return env.store.add_evidence(turn, indexed_tokens=index_text(text))


def recall(env, query, **kw):
    return asyncio.run(env.recall.recall(ROOM, query, sender_id=SPEAKER, persona_id=PID, include_raw=True, **kw))


def test_quote_request_has_no_model_calls_and_obeys_current_scope(env):
    old = add(env, "昨天在码头吹风")
    add(env, "我昨天说了什么", message_id="trig")
    add(env, "别人的话", sender="777")
    add(env, "其他群", room="安安:GroupMessage:12346")
    add(env, "其他人格", persona="other")
    earlier = add(env, "前天的话", ts=YESTERDAY-86400)
    add(env, "本机回复", role="assistant")
    add(env, "隐藏", hidden=True)
    add(env, "撤回", metadata={"recalled": True})
    add(env, "他人的引用", metadata={"reply_to_text": "他人的引用", "quoted_author_id": "777"})
    add(env, "他人的转发", metadata={"forwarded": True})
    add(env, "不可学习", metadata={"no_learning": True})
    hidden = add(env, "已遗忘关联原文")
    env.store.add_memory(MemoryRecord(umo=ROOM, persona_id=PID, content="摘要", evidence_ids=[hidden.id], status="forgotten"))
    hits = recall(env, "我昨天说了什么？", trigger_id="trig")
    assert [hit.evidence_ids for hit in hits] == [[old.id]]
    assert hits[0].memory_id == 0 and hits[0].content == old.text
    assert not env.calls
    assert not recall(env, "我2月31日说了什么")
    assert recall(env, "我前天说了什么")[0].content == earlier.text
    assert not env.calls


def test_ambiguity_and_author_attribution(env):
    add(env, "昨天吃了蛋糕")
    first = add(env, "上午去了游乐场", sender="200", name="小白")
    hits = recall(env, "小白昨天说了什么？")
    assert [h.evidence_ids for h in hits] == [[first.id]]
    add(env, "晚上去图书馆", sender="201", name="小白")
    assert recall(env, "小白昨天说了什么？") == []
    assert recall(env, "我和小白昨天说了什么？") == []
    assert recall(env, "他昨天说了什么？") == []
    assert recall(env, "昨天说了什么？") == []
    assert not env.calls


def test_bot_answer_must_be_scoped_to_its_delivered_role(env):
    own = add(env, "下午我去钓鱼了")
    delivered = add(env, "送你一个鸭子玩偶", role="assistant", sender="bot", name="Bot")
    add(env, "其他机器人的回复", role="assistant", sender="peer")
    add(env, "伪装的发言", role="user", sender="bot")
    assert [h.content for h in recall(env, "我昨天说了什么")] == [own.text]
    assert [h.content for h in recall(env, "大家昨天说了什么")] == [own.text]
    bot = recall(env, "你昨天说了什么？")
    assert [h.content for h in bot] == [delivered.text]
    assert "机器人自身发言" in env.recall.format_context_block(bot)
    assert not env.calls


def test_semantic_only_reuses_query_vector_and_keeps_ids_separate(env):
    old = add(env, "凌晨三点还在数羊", ts=time.time()-90*86400)
    other = add(env, "深夜在看书", sender="11111")
    vec = [1.0, 0.0]
    raw_index.put(env.store, [old, other], [vec, vec], raw_space(vec))
    ctx = ReplyContext(umo=ROOM, group_id="12345", persona_id=PID, sender_id=SPEAKER,
                       sender_name="小苗", trigger_text="又失眠了")
    out = asyncio.run(env.hub.bus.run_middleware("before_reply_context", ctx))
    assert env.calls == [ctx.trigger_text]
    assert out.extra["memory_injected_ids"] == []
    assert out.extra["memory_injected_evidence_ids"] == [old.id]
    assert old.text in str(out.system_blocks) and other.text not in str(out.system_blocks)
    assert not recall(env, "彻夜难眠", use_vector=False)
    env.plugin.config["raw_memory_groups"] = ""
    assert not recall(env, "又失眠了")


@pytest.mark.parametrize("tier", ["full", "minimal"])
def test_explicit_lookup_clarifies_ambiguity_without_falling_back_to_impressions(env, tier):
    add(env, "我想去吃牛肉面", name="小白", sender="70001")
    add(env, "我喜欢清汤牛肉面", name="小白", sender="70002")
    add(env, "牛肉面加辣")
    query = "小白提过牛肉面吗？"
    ctx = ReplyContext(ROOM, "12345", PID, query, SPEAKER, "小苗", extra={"context_tier": tier})
    asyncio.run(env.plugin.runtime._before_reply_context(ctx))
    assert not ctx.extra["memory_hits"] and not env.calls
    assert "哪位群友" in str(ctx.system_blocks) and "牛肉面" not in str(ctx.system_blocks)
    response = asyncio.run(env.plugin.commands.tool_recall_memory(ROOM, query, sender_id=SPEAKER, persona_id=PID))
    assert response["hits"] == response["impressions"] == [] and "哪位群友" in response["hint"]


def test_dated_yes_no_question_with_le_particle_obeys_evening_bounds(env):
    evening = add(env, "我想去吃牛肉面", ts=YESTERDAY+8*3600)
    add(env, "我想去吃牛肉面", ts=YESTERDAY)
    hits = recall(env, "我昨晚说了想去吃牛肉面吗？", use_vector=False)
    assert [h.evidence_ids for h in hits] == [[evening.id]]
    add(env, "这周末要出门", ts=YESTERDAY - 86400)
    assert not recall(env, "我昨天是不是说了这周末要出门？", use_vector=False)
    assert not raw_recall.lookup(env.store, ROOM, PID, "我原话其实是天气真好", SPEAKER).explicit


def test_repeated_evidence_not_rendered_twice_or_reinforced(env):
    old = add(env, "晚饭吃了一碗牛肉面")
    env.store.add_memory(MemoryRecord(umo=ROOM, persona_id=PID, content=old.text, evidence_ids=[old.id]),
                         indexed_tokens=index_text(old.text), embedding=[1.0, 0.0])
    hits = recall(env, "牛肉面", touch=False)
    assert len(group_hits(hits, "牛肉面", SPEAKER)) == 1
    assert all(h.memory_id > 0 for h in hits)
    for i in range(6):
        add(env, f"出游安排第{i}条" + chr(0x4E20+i)*300)
    direct = group_hits(recall(env, "我昨天说了什么"), "我昨天说了什么", SPEAKER)
    assert len(direct) == 3
    m_ids, ev_ids = [], []
    block = env.recall.format_context_block(direct, header="原话优先", max_chars=1200, rendered_ids=m_ids,
                                            rendered_evidence_ids=ev_ids)
    assert not m_ids and len(ev_ids) == 3 and len(block) <= 1200


def test_fts_outage_and_late_privacy_change(env, monkeypatch):
    old = add(env, "牛肉面加辣")
    add(env, "牛肉面加辣", ts=time.time()-3, message_id="123")
    assert [h.evidence_ids for h in recall(env, "牛肉面", use_vector=False, trigger_id="123")] == [[old.id]]
    ev = SimpleNamespace(unified_msg_origin=ROOM, get_sender_id=lambda: SPEAKER, get_sender_name=lambda: "小苗",
                         persona_id=PID, group_id="12345", message_id="123")
    result = asyncio.run(env.plugin.memory_recall(ev, "牛肉面"))
    assert result["ok"] and result["hits"][0]["evidence_ids"] == [old.id]
    original = env.recall.recall

    async def hide_after_search(*args, **kwargs):
        hits = await original(*args, **kwargs)
        assert hits
        env.store.update_evidence(old.id, hidden=True)
        return hits

    monkeypatch.setattr(env.recall, "recall", hide_after_search)
    result = asyncio.run(env.plugin.memory_recall(ev, "牛肉面"))
    assert result["hits"] == [] and result["impressions"] == []


def test_vector_search_rejects_ties_when_no_keyword_matches(env):
    turns = [add(env, "凌晨三点还在数羊"), add(env, "晚上去看电影")]
    add(env, "炒菜的时候忘了关火，锅底都焦黑了")
    assert not recall(env, "爬山的时候碰见一只小松鼠", use_vector=False)
    raw_index.put(env.store, turns, [[1.0, 0.0], [0.99, 0.1]], raw_space([1.0, 0.0]))
    for i in range(15):
        add(env, turns[0].text, ts=YESTERDAY+i)
    assert not recall(env, "又失眠了")
    assert not recall(env, "嗯嗯")


def test_common_opening_needs_independent_support(env):
    old = add(env, "我今天准备去理发")
    raw_index.put(env.store, [old], [[0.64, 0.77]], raw_space([1.0, 0.0]))
    assert not recall(env, "我今天准备去钓鱼")
    assert recall(env, "理发", use_vector=False)[0].content == old.text
    date = datetime.fromtimestamp(YESTERDAY, timezone(timedelta(hours=8))).strftime("%Y年%m月%d日")
    assert recall(env, f"我{date}说了什么？")[0].content == old.text


def test_explicit_topic_only_embeds_on_lexical_miss(env):
    old = add(env, "新买了一个咖啡机")
    add(env, "音响设备到了")
    raw_index.put(env.store, [old], [[1.0, 0.0]], raw_space([1.0, 0.0]))
    assert recall(env, "我昨天说过咖啡机吗？")[0].content == old.text
    assert not env.calls
    assert recall(env, "我昨天提过冲煮设备吗？")[0].content == old.text
    assert env.calls == ["冲煮设备"]
    assert not recall(env, "你还记得我家小猫叫什么吗？")


def test_disallowed_source_and_disabled_mode(env):
    old = add(env, "网上买了火车模型")
    env.plugin.config["access_control_disabled_ids"] = SPEAKER
    assert not recall(env, "我昨天说了什么")
    env.plugin.config["access_control_disabled_ids"] = ""
    assert not asyncio.run(env.recall.recall(ROOM, "我昨天说了什么", sender_id=SPEAKER, persona_id=PID))
    assert not asyncio.run(env.recall.recall(ROOM, "我昨天说了什么", sender_id=SPEAKER,
                                              persona_id="", raw_persona_id="", include_raw=True))
    env.plugin.config["raw_memory_groups"] = "*"
    private = "安安:FriendMessage:12345"
    add(env, old.text, room=private)
    assert not asyncio.run(env.recall.recall(private, "我昨天说了什么", sender_id=SPEAKER,
                                              persona_id=PID, include_raw=True))


def test_summary_cannot_restore_a_blocked_or_changed_source(env):
    old = add(env, "小白的咖啡馆", sender="700", name="小白")
    memory = env.store.add_memory(MemoryRecord(umo=ROOM, persona_id=PID, content=old.text, evidence_ids=[old.id]),
                                  indexed_tokens=index_text(old.text))
    manual = env.store.add_memory(MemoryRecord(umo=ROOM, persona_id=PID, content="咖啡馆营业时间"),
                                  indexed_tokens=index_text("咖啡馆营业时间"))
    assert memory.id in {h.memory_id for h in recall(env, "咖啡馆", use_vector=False)}
    env.plugin.config["access_control_disabled_ids"] = "700"
    assert [h.memory_id for h in recall(env, "咖啡馆", use_vector=False)] == [manual.id]
    env.plugin.config["access_control_disabled_ids"] = ""
    env.store.add_memory(MemoryRecord(umo=ROOM, persona_id=PID, content="咖啡馆", evidence_ids=[old.id], status="forgotten"))
    assert [h.memory_id for h in recall(env, "咖啡馆", use_vector=False)] == [manual.id]


def test_speaker_and_topic_do_not_require_dates(env):
    mine = add(env, "我昨天吃了一碗牛肉面")
    named = add(env, "我要去买牛肉面", sender="300", name="小白")
    bot = add(env, "牛肉面要配点酸菜", role="assistant", sender="bot", name="Bot")
    for query, source in (
        ("小白提过牛肉面吗？", named), ("小白有没有讲过牛肉面？", named),
        ("你还记得小白聊过牛肉面么", named), ("你昨天有提过牛肉面吗？", bot),
        ("你说过牛肉面吗？", bot), ("我之前讲过牛肉面来着？", mine), ("本人提到过牛肉面吗", mine),
    ):
        assert [hit.content for hit in recall(env, query)] == [source.text], query
    assert recall(env, "小白提过牛肉面", tool=True)[0].content == named.text
    assert not env.calls


def test_invalid_and_ambiguous_quote_requests_never_search_other_speakers(env):
    add(env, "牛肉面很好吃")
    add(env, "牛肉面", sender="300", name="小白")
    add(env, "牛肉面", sender="301", name="小白", hidden=True)
    for query, reason in (
        ("小白讲过牛肉面吗？", "ambiguous_author"), ("小蓝提过牛肉面吗？", "unknown_author"),
        ("你和小白聊过牛肉面吗？", "ambiguous_author"), ("她提过牛肉面吗？", "ambiguous_author"),
        ("昨天提过牛肉面吗？", "missing_author"), ("我昨天前天说过什么？", "ambiguous_time"),
        ("我上周二还是这周一说过啥？", "ambiguous_time"), ("我2月31日讲过什么？", "invalid_time"),
    ):
        status = {}
        assert raw_recall.lookup(env.store, ROOM, PID, query, SPEAKER, status=status) is None
        assert status == {"reason": reason, "explicit": True}, query
        assert not recall(env, query), query
    assert not env.calls


def test_recent_ten_minute_window_crosses_midnight(env, monkeypatch):
    now = datetime(2026, 1, 1, 0, 4, tzinfo=timezone(timedelta(hours=8))).timestamp()
    monkeypatch.setattr(raw_recall, "time", SimpleNamespace(time=lambda: now))
    add(env, "窗外旧消息", ts=now-601)
    edge = add(env, "十分钟前恰好在边界", ts=now-600)
    new = add(env, "新年好", ts=now-20)
    add(env, "刚刚我说了什么", ts=now-1, message_id="now")
    add(env, "未来的发言", ts=now+1)
    for query in ("我刚才说了什么来着？", "刚刚我讲了啥啊？", "刚才我都提过哪些内容呀？"):
        assert [h.content for h in recall(env, query, trigger_id="now")] == [new.text, edge.text], query
    assert [h.content for h in recall(env, "今天我说了什么来着啊", trigger_id="now")] == [new.text]
    monkeypatch.setattr(raw_recall, "time", SimpleNamespace(time=lambda: now+605))
    assert not recall(env, "我刚才说了啥？")
    assert not env.calls


def test_calendar_week_and_daily_periods_are_local_half_open_windows(env, monkeypatch):
    zone = timezone(timedelta(hours=8))
    now = datetime(2026, 1, 1, 15, tzinfo=zone).timestamp()
    monkeypatch.setattr(raw_recall, "time", SimpleNamespace(time=lambda: now))
    friday = datetime(2025, 12, 26, tzinfo=zone).timestamp()
    first = add(env, "午夜", ts=friday)
    last = add(env, "周五最晚一条", ts=friday+86399)
    add(env, "周六的消息", ts=friday+86400)
    monday = add(env, "周一午后", ts=friday+3*86400+13*3600)
    yesterday = add(env, "周三晚饭后", ts=friday+5*86400+19*3600)
    add(env, "下午五点前", ts=friday+5*86400+17*3600)
    for question in ("上周五我说了什么来着？", "我上个星期五说了些什么？", "我2025年12月26日说了啥？",
                     "12月26日，我说的是啥来着？"):
        assert [h.content for h in recall(env, question)] == [last.text, first.text], question
    assert recall(env, "我这周一下午说了什么？")[0].content == monday.text
    assert [h.content for h in recall(env, "昨晚我说了什么？")] == [yesterday.text]
    assert [h.content for h in recall(env, "本周三晚上我都讲过什么呢？")] == [yesterday.text]
    assert not recall(env, "我这周五说了什么？")
    assert not env.calls


def test_casual_statements_remain_semantic_queries(env):
    for text in ("我之前说过我想吃牛肉面", "天气预报说今天有雨", "我说过了，明天能不能晚一点？",
                 "我昨晚又失眠了", "下周二一起去露营吗？", "你还记得我家小猫叫什么吗？"):
        status = {}
        req = raw_recall.lookup(env.store, ROOM, PID, text, SPEAKER, status=status)
        assert req and not req.explicit and req.sender == SPEAKER, text
        assert status == {"reason": "natural", "explicit": False}


def test_disputed_sources_and_withdrawals_stay_hidden_on_dated_questions(env):
    valid = add(env, "今天我去买书")
    add(env, "已删除口供", metadata={"is_recalled": True})
    ids = []
    for text in ("我打算去上海", "我打算去天津"):
        source = add(env, text)
        memory = env.store.add_memory(MemoryRecord(umo=ROOM, persona_id=PID, content=text, evidence_ids=[source.id]))
        ids.append(memory.id)
    env.store.enqueue_review(ReviewItem(ROOM, "memory", "memory_conflict", "待核实", {"new_memory_id": ids[1]},
                                        persona_id=PID, target_id=str(ids[0])))
    assert [h.content for h in recall(env, "我昨天提过什么来着？")] == [valid.text]
    assert not env.calls
