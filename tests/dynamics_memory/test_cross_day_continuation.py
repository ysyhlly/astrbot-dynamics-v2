"""Cross-day continuations through the real Memory ingress and reply bus, without network calls."""

import asyncio
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services import continuation
from dynamics_memory.services.cue_context import event_window, inspect_cue

ROOM = "qq:GroupMessage:42"
PLAN = "我的论文还差一章，明天继续写"
UPDATE = "今天接着改论文"
FEED = "/api/dynamics/memory/autonomy/candidates"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, impression_enabled=False)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def ingest(rt, text=PLAN, *, age=24, mid="m1", room=ROOM, member="7", pid="p", **metadata):
    ev = TurnEvent(room, "42", member, "雨", text, timestamp=time.time()-age*3600, message_id=mid,
                   persona_id=pid, metadata=metadata)
    assert not asyncio.run(rt.handle.hub.bus.emit("on_turn_ingested", ev))


def rows(rt):
    return rt.store.fetchall("SELECT * FROM followup_cues ORDER BY id")


def offer(rt, query=UPDATE, *, member="7", pid="p", room=ROOM, tier="minimal", **kw):
    extra = {"routing": {"bot_is_addressee": True, "explicit_mention": True}, "context_tier": tier,
             "speculative_prefetch": True, **kw}
    ctx = ReplyContext(room, room.split(":")[-1], pid, query, member, "雨", extra=extra)
    return asyncio.run(rt.handle.hub.bus.run_middleware("before_reply_context", ctx, concurrent=True))


def test_titled_work_and_verified_mention_do_not_cross_topics(rt):
    ingest(rt, "@安安(987654) 我还差一节，明天继续写《纸上的灯塔》", mentions_bot=True, mentioned_ids=["987654"])
    cue, = rows(rt)
    assert "987654" not in cue["summary"]
    assert not offer(rt, "今天继续写《海上的灯塔》").extra.get("followup_cue_id")
    same = "@安安(987654) 今天继续写《纸上的灯塔》"
    assert not offer(rt, same, mentioned_ids=["123"]).extra.get("followup_cue_id")
    assert offer(rt, same, mentioned_ids=["987654"]).extra["followup_cue_id"] == cue["id"]


@pytest.mark.parametrize("tier", ["minimal", "standard", "full"])
@pytest.mark.parametrize("seed,query", [(PLAN, UPDATE), ("我答应明天把画稿发给你", "画稿我又改了一版"),
                                        ("我还有个视频没剪完", "剪辑有进展了")])
def test_ingress_to_next_day_is_reactive_and_rechecked(rt, tier, seed, query):
    ingest(rt, seed, mentions_bot=True)
    ingest(rt, seed, mentions_bot=True)
    cue, = rows(rt)
    assert cue["category"] == "continuation" and cue["injected_at"] == 0
    ctx = offer(rt, query, tier=tier)
    assert ctx.extra["followup_cue_id"] == cue["id"] and ctx.prefetch_valid()
    block, = [b for b in ctx.system_blocks if b.startswith("[followup_cue]")]
    assert "昨天" in block and "不催进度" in block and seed in block
    if "明天" in seed:
        assert datetime.now().date().isoformat() in block
    assert not asyncio.run(rt.handle.panel.dispatch("GET", FEED, params={"umo": ROOM, "persona_id": "p"}))["items"]
    assert rows(rt)[0]["injected_at"] == 0
    rt.store.update_evidence(1, text="修改这句")
    rt.store.update_evidence(1, text=seed)
    assert not ctx.prefetch_valid()


@pytest.mark.parametrize("text", ["我回来了", "早", "又改了一版", "今天接着写报告", "昨天我也继续看电影了", "继续聊",
                                  "论文已经提交了", "论文改完啦", "论文你帮我写吧", "别再提我论文的进度了", "我同学的论文又改了"])
def test_no_unrelated_or_closed_turns(rt, text):
    ingest(rt)
    for tier in ("minimal", "full"):
        assert not offer(rt, text, tier=tier).extra.get("followup_cue_id")


@pytest.mark.parametrize("text", ["明天再说", "我明天继续写", "他明天要接着改论文", "也许我明天继续写论文", "我论文已经写完了",
                                  "要不要明天接着聊论文？", "记得提醒我明天继续写论文", "我明天继续改简历，手机号是12345678"])
def test_no_ambiguous_capture(rt, text):
    ingest(rt, text)
    assert not rows(rt)


@pytest.mark.parametrize("kw", [{"is_private": True}, {"mentioned_ids": ["other"]}, {"reply_to_id": "x"},
                              {"no_learning": True}, {"forwarded": True}, {"at_all": True}, {"pid": ""},
                              {"room": "qq:GroupMessage:99"}, {"room": "qq:FriendMessage:7"}, {"recalled": True}])
def test_capture_excludes_unsafe_metadata(rt, kw):
    ingest(rt, **kw)
    assert not rows(rt)


@pytest.mark.parametrize("kw", [{"member": "8"}, {"pid": "q"}, {"room": "qq:GroupMessage:99"},
                              {"routing": {}}, {"routing": {"addressee_ids": ["8"]}}, {"multi_speaker_ambient": True},
                              {"reply_to_id": "x"}, {"mentioned_ids": ["8", "bot"]}, {"no_learning": True},
                              {"decision": {"action": "close"}}, {"peek_mode": True}])
def test_resumption_is_scoped_and_directed(rt, kw):
    ingest(rt)
    assert not offer(rt, **kw).extra.get("followup_cue_id")


@pytest.mark.parametrize("stop", ["论文交了", "论文取消了", "论文改完啦", "完成了", "不写了", "说错了，不是我", "别再问了"])
def test_intervening_end_invalidates_prefetch_and_receipt(rt, stop):
    ingest(rt)
    ctx = offer(rt)
    assert ctx.prefetch_valid()
    ingest(rt, stop, age=1, mid="m2")
    assert not ctx.prefetch_valid() and not offer(rt).extra.get("followup_cue_id")
    assert not rt.followup_queue.mark_consumed(1, umo=ROOM, persona_id="p", member_id="7",
                                               trigger_text=UPDATE, reply_text="论文进度不错呀")


@pytest.mark.parametrize("flag", ["learning_enabled", "followup_queue_enabled"])
def test_switch_disables_capture_and_revalidation(rt, flag):
    rt.config[flag] = False
    ingest(rt)
    assert not rows(rt)
    rt.config[flag] = True
    ingest(rt, mid="m2")
    ctx = offer(rt)
    assert ctx.prefetch_valid()
    rt.config[flag] = False
    assert not ctx.prefetch_valid()


@pytest.mark.parametrize("change", ["hide", "disable", "opt_out", "delete", "recalled", "expired"])
def test_revalidation_checks_current_visibility(rt, change):
    ingest(rt)
    ctx = offer(rt)
    if change == "hide":
        rt.chronicle_store.hide_target(ROOM, "member", "7")
    elif change == "disable":
        rt.config["access_control_disabled_ids"] = "7"
    elif change == "opt_out":
        rt.handle.hub._member_controls = (rt.handle, SimpleNamespace(read=lambda *a: {"remember": False}))
    elif change == "delete":
        rt.store.delete_evidence(1)
    elif change == "recalled":
        rt.store.execute("UPDATE evidence SET metadata_json=? WHERE id=1", ('{"recalled":true}',))
    else:
        rt.store.execute("UPDATE followup_cues SET expires_at=1 WHERE id=1")
    assert not ctx.prefetch_valid()


def test_consumes_only_after_member_specific_delivery(rt):
    ingest(rt)
    ctx = offer(rt)
    metadata = {"trigger_sender_id": "7", "trigger_text": UPDATE, "followup_cue_id": ctx.extra["followup_cue_id"],
                "bot_msg_id": "a", "platform_msg_ids": ["receipt"]}
    event = ReplySentEvent(ROOM, "42", "论文就剩最后一章了呀", persona_id="p", metadata=metadata)
    asyncio.run(rt.handle.hub.bus.emit("after_reply_sent", event))
    assert rows(rt)[0]["status"] == "consumed"
    assert not offer(rt).extra.get("followup_cue_id")


def test_derived_memory_reuses_passive_cue_then_forgetting_revokes_it(rt):
    ingest(rt)
    ev = rt.store.get_evidence_by_ids(ROOM, [1])[0]
    mem = rt.store.add_memory(MemoryRecord(ROOM, "雨明天继续写论文", atom_type="planned", persona_id="p",
                                           evidence_ids=[ev.id], created_at=ev.timestamp))
    rt.followup_queue.capture_from_extraction(ROOM, [ev], [mem], persona_id="p")
    row, = rows(rt)
    assert row["source_memory_id"] == mem.id and row["category"] == "continuation"
    assert continuation.existing_cue(rt.store, ROOM, "7", "p", [1, 2])["id"] == row["id"]
    assert offer(rt).extra["followup_cue_id"] == row["id"]
    rt.store.update_memory_status(mem.id, "forgotten")
    assert not offer(rt).extra.get("followup_cue_id")


def test_relative_day_is_from_original_statement_not_next_day_ack(rt):
    at = datetime(2026, 12, 31, 22, 30)
    now = (at + timedelta(hours=15)).timestamp()
    source = rt.store.add_evidence(EvidenceTurn(ROOM, "7", "我明天有考试", persona_id="p", timestamp=at.timestamp()))
    ack = rt.store.add_evidence(EvidenceTurn(ROOM, "7", "嗯，说的就是考试", persona_id="p", timestamp=now-120))
    cid = rt.followup_queue.enqueue_cue(umo=ROOM, group_id="42", member_id="7", persona_id="p", summary=source.text,
                                        source_evidence_ids=[source.id, ack.id], now=now)
    assert cid
    row, = rows(rt)
    assert row["due_at"] == at.timestamp() + 12*3600
    facts = inspect_cue(rt.store, row, now, proactive=True, persona_id="p")
    assert facts["source_day"] == "2026-12-31" and facts["event_day"] == "2027-01-01"
    assert facts["source_at"] == source.timestamp
    assert event_window("下周一上午九点", at.timestamp(), now) == ("unconfirmed", "2027-01-04")
    assert event_window("明早九点半", at.timestamp(), now) == ("past", "2027-01-01")


@pytest.mark.parametrize("age", [2, 10, 75])
def test_prior_day_delay_and_expiry(rt, age):
    ingest(rt, age=age)
    assert not offer(rt).extra.get("followup_cue_id")


def test_repeated_update_keeps_original_id_and_does_not_restart_delay(rt):
    ingest(rt)
    ingest(rt, "我论文还差两段，今天继续改", age=0.01, mid="2")
    cue, = rows(rt)
    assert offer(rt, "我论文还差两段，今天继续改").extra["followup_cue_id"] == cue["id"]


def test_verified_reply_to_bot_and_not_peer_is_directed(rt):
    ingest(rt)
    assert offer(rt, routing={"explicit_reply_to_bot": True}, reply_to_id="previous").extra["followup_cue_id"]
    assert not offer(rt, routing={"addressee_ids": ["peer"]}, reply_to_id="previous").extra.get("followup_cue_id")


@pytest.mark.parametrize("case", ["third_person", "third_party_at", "mixed", "withdrawn", "hidden", "wrong_group"])
def test_autonomy_rejects_non_owner_or_revoked_source(rt, case):
    text = "我室友明天去考试" if case == "third_person" else "我明天考试"
    metadata = {"third_party_at": {"mentioned_ids": ["8"]}, "withdrawn": {"withdrawn": True}}.get(case, {})
    source = rt.store.add_evidence(EvidenceTurn(ROOM, "7", text, persona_id="p", metadata=metadata,
                                              group_id="99" if case == "wrong_group" else "42", timestamp=time.time()-13*3600))
    ids = [source.id]
    if case == "mixed":
        ids.append(rt.store.add_evidence(EvidenceTurn(ROOM, "8", "好啊", persona_id="p", group_id="42")).id)
    assert rt.followup_queue.enqueue_cue(umo=ROOM, member_id="7", persona_id="p", summary="明天考试", source_evidence_ids=ids)
    if case == "hidden":
        rt.store.update_evidence(source.id, hidden=True)
    assert not asyncio.run(rt.handle.panel.dispatch("GET", FEED, params={"umo": ROOM, "persona_id": "p"}))["items"]


def test_source_clock_cannot_shift_on_next_day_when_message_mentions_today(rt):
    source = datetime(2026, 12, 31, 21)
    now = (source + timedelta(hours=16)).timestamp()
    ids = [rt.store.add_evidence(EvidenceTurn(ROOM, "7", text, persona_id="p", timestamp=stamp)).id
           for text, stamp in [("明天去考试", source.timestamp()), ("今天是考试的日子", now-20)]]
    rt.followup_queue.enqueue_cue(umo=ROOM, member_id="7", persona_id="p", summary="明天去考试", source_evidence_ids=ids, now=now)
    facts = inspect_cue(rt.store, rows(rt)[0], now, proactive=True, persona_id="p")
    assert facts["source_day"] == "2026-12-31" and facts["event_day"] == "2027-01-01"
