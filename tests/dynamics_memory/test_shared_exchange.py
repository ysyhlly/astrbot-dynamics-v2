"""Offline end-to-end evidence checks for shared group conversations."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.models import GroupChatMode
from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from chat_dynamics.sdk.member_preferences import MemberControls
from chat_dynamics.services.context_budget import select_blocks
from chat_dynamics.services.prefetch import validate_continuity
from chat_dynamics.services.reply_metadata import _build_reply_sent_metadata
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import MemoryRecord
from dynamics_memory.services.shared_exchange import lookup
from dynamics_memory.services.shared_moments import attach_shared_moment, shared_moments

ROOM = "qq:GroupMessage:101_42"
QUERY = "还记得上次的钟楼设计吗？"
A = "我把钟楼的尖顶换成了蓝色"
B = "钟楼的蓝色尖顶很像小雨伞"
BOT = "钟楼设计里的蓝色尖顶好显眼呀"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    monkeypatch.setattr(plugin.runtime, "_schedule_interactive_backfill", lambda *a, **kw: None)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def context(uid="101", query=QUERY, **extra):
    return ReplyContext(ROOM, "42", "p", query, sender_id=uid, extra={
        "context_tier": "minimal", "natural_group": True, "routing": {"explicit_mention": True}, **extra,
    })


def ingest(rt, uid, text, mid, at, **meta):
    asyncio.run(rt._on_turn_ingested(TurnEvent(ROOM, "42", uid, "昵称", text, timestamp=at, message_id=mid,
                                               persona_id="p", metadata={"bot_id": "99", **meta})))
    return rt.store.get_evidence(rt.store.fetchone("SELECT id FROM evidence WHERE message_id=?", (mid,))["id"])


def setup(rt, kind="event", *, quoted=True, other=B):
    start = time.time()-3600
    a = ingest(rt, "101", A, "a", start)
    if kind == "event":
        meta = dict(reply_to_id="a", reply_to_sender_id="101", reply_text=A) if quoted else {}
        b = ingest(rt, "102", other, "b", start+20, **meta)
        event = rt.chronicle_service.submit_event(ROOM, dict(title="钟楼设计", detail="模型编的词不外传",
                                                   evidence_ids=[a.id, b.id], corroborated=True), [a, b])
        return event["event"]["id"]
    asyncio.run(rt._on_reply_sent(ReplySentEvent(ROOM, "42", BOT, [BOT], "p", start+10, dict(
        trigger_msg_id="a", trigger_sender_id="101", trigger_text=A, platform_msg_ids=["receipt"],
        bot_msg_id="internal", is_direct=True,
    ))))
    meta = dict(reply_to_id="receipt", reply_to_sender_id="99", reply_to_bot=True, reply_text=BOT,
                feedback_target={"kind": "exact", "message_id": "receipt"}) if quoted else {}
    ingest(rt, "102", other, "b", start+20, **meta)
    return 0


@pytest.mark.parametrize("mention,valid", [("101", True), ("102", False), ("999", False)])
def test_platform_mention_is_removed_only_when_structurally_verified(rt, mention, valid):
    now = time.time()
    a = ingest(rt, "101", A, "a", now - 1800)
    b = ingest(rt, "102", "@群友昵称(101) " + B, "b", now - 1790, reply_to_id="a", reply_to_sender_id="101",
               mentioned_ids=[mention], reply_text=A)
    rt.chronicle_service.submit_event(ROOM, dict(title="钟楼设计", detail="钟楼改稿", evidence_ids=[a.id, b.id],
                                                corroborated=True), [a, b])
    moment = lookup(rt, context(query="@安安(99) " + QUERY, mentioned_ids=["99"]), "p")
    assert bool(moment) is valid
    if moment:
        assert B in moment.block and "群友昵称" not in moment.block and "@" not in moment.block


def test_evaluated_feedback_keeps_exact_author_among_surrounding_evidence(rt):
    setup(rt, "receipt")
    extra = ingest(rt, "103", "别人的钟楼改成了红色", "d", time.time() - 800)
    rt.store.execute("UPDATE utterance_feedback SET window_status='evaluated',evidence_ids_json=?",
                     (rt.store.dumps_json([2, extra.id, 1, 3]),))
    moment = lookup(rt, context(), "p")
    assert moment and moment.evidence_ids == (1, 2, 3) and "红色" not in moment.block
    rt.store.execute("UPDATE utterance_feedback SET evidence_ids_json='[2,3,4]'")
    assert not lookup(rt, context(), "p")


def test_pre_migration_event_needs_exact_quote_text_and_originals(rt):
    event = setup(rt)
    rt.store.execute("UPDATE chronicle_events SET source_digest=NULL WHERE id=?", (event,))
    rt.store.execute("DELETE FROM _sdk_schema_meta WHERE key='legacy_chronicle_max_id'")
    rt.store.close()
    rt.store.init()
    assert lookup(rt, context(), "p").event_id == event
    rt.store.execute("""INSERT INTO chronicle_events(umo,kind,title,detail,event_at,created_at,source_digest)
                      VALUES('other','culture','x','x',0,0,'newer')""")
    moment = lookup(rt, context(), "p")
    assert moment and moment.event_id == event and "模型编的词" not in moment.block
    rt.store.execute("DELETE FROM chronicle_events WHERE umo='other'")
    assert lookup(rt, context(), "p") == moment
    rt.store.execute("UPDATE evidence SET metadata_json=json_remove(metadata_json,'$.reply_text') WHERE message_id='b'")
    assert not lookup(rt, context(), "p")


@pytest.mark.parametrize("kind", ["event", "receipt"])
@pytest.mark.parametrize("uid", ["101", "102"])
def test_actual_delivery_and_quoted_exchange(rt, kind, uid):
    event = setup(rt, kind)
    row = context(uid, speculative_prefetch=True)
    asyncio.run(attach_shared_moment(rt, row, "p"))
    assert row.extra["shared_moment_event_id"] == event
    assert len(row.extra["shared_moment_evidence_ids"]) == (2 if event else 3)
    assert row.extra["_memory_sources"] == ["101", "102"]
    assert row.prefetch_valid()
    assert len(row.system_blocks) == 1 and len(row.system_blocks[0]) <= 220
    assert "模型编的词" not in row.system_blocks[0] and "101" not in row.system_blocks[0]
    assert f"当前发言人当时说「{A if uid == '101' else B}」" in row.system_blocks[0]
    assert ("你在本群回过" in row.system_blocks[0]) == (kind == "receipt")
    rt.store.update_evidence(1, hidden=True)
    assert not row.prefetch_valid()
    assert not lookup(rt, context(uid), "p")


@pytest.mark.parametrize("kind", ["event", "receipt"])
@pytest.mark.parametrize("fault", ["not_quoted", "other", "scope", "persona", "optout", "hidden", "edited", "deleted",
                                   "recalled", "corrected", "stop", "off_topic", "wrong_quote", "unsafe"])
def test_suppress_uncertain_or_revoked_moments(rt, kind, fault):
    other = {"off_topic": "甜品店的奶茶太好喝啦", "unsafe": "钟楼旁的住址是秘密"}.get(fault, B)
    setup(rt, kind, quoted=fault != "not_quoted", other=other)
    row = context("103" if fault == "other" else "101")
    change = {"scope": "group_id='43'", "persona": "persona_id='q'", "hidden": "hidden=1",
              "recalled": '''metadata_json=json_set(metadata_json,'$.recalled',1)''',
              "wrong_quote": '''metadata_json=json_set(metadata_json,'$.reply_text','对不上的引用')'''}
    if fault in change:
        rt.store.execute(f"UPDATE evidence SET {change[fault]} WHERE message_id='b'")
    elif fault == "optout":
        MemberControls(rt.handle, rt.store).update(ROOM, "102", {"remember": False})
    elif fault == "edited":
        rt.store.update_evidence(1, text="钟楼的尖顶和原来一样")
    elif fault == "deleted":
        rt.store.delete_evidence(1)
    elif fault in {"corrected", "stop"}:
        text = "钟楼那个我说错了" if fault == "corrected" else "别再提钟楼了"
        ingest(rt, "102", text, "change", time.time()-120)
    assert not lookup(rt, row, "p")


@pytest.mark.parametrize("fault", ["hidden", "deleted", "negative", "uncorroborated", "missing_source", "outsider"])
def test_moderation_and_participants_are_live(rt, fault):
    event = setup(rt)
    if fault == "hidden":
        rt.chronicle_store.hide_target(ROOM, "event", str(event))
    elif fault == "deleted":
        rt.chronicle_store.delete_event(event)
    else:
        change = {"negative": "positive=0", "uncorroborated": "corroborated=0", "missing_source": "source_digest=NULL",
                  "outsider": '''participants_json='[{"uid":"101"},{"uid":"103"}]' '''}
        rt.store.execute(f"UPDATE chronicle_events SET {change[fault]} WHERE id=?", (event,))
    assert not lookup(rt, context(), "p")


@pytest.mark.parametrize("change", ["DELETE FROM feedback_quote_links", "DELETE FROM feedback_platform_msgs",
                                    "UPDATE utterance_feedback SET status='hidden'", "UPDATE evidence SET hidden=1 WHERE role='assistant'",
                                    "UPDATE utterance_feedback SET trigger_msg_id='other'", "UPDATE utterance_feedback SET is_private=1"])
def test_receipt_cannot_be_recreated_from_neighboring_messages(rt, change):
    setup(rt, "receipt")
    assert lookup(rt, context(), "p")
    rt.store.execute(change)
    assert not lookup(rt, context(), "p")


@pytest.mark.parametrize("extra", [{"routing": {}}, {"routing": {"addressee_ids": ["102"], "ongoing_bot_thread": True}},
                                    {"is_private": True}, {"multi_speaker_ambient": True}, {"no_learning": True},
                                    {"peek_mode": True}, {"reply_to_id": "other"}])
def test_no_ambient_or_unrelated_reminiscence(rt, extra):
    setup(rt)
    assert not lookup(rt, context(**extra), "p")
    assert not lookup(rt, context(query="上次的剧本杀怎么样了"), "p")
    assert not lookup(rt, context(query="别再提上次的钟楼了"), "p")
    assert not lookup(rt, context(query="钟楼"), "p")


@pytest.mark.parametrize("tier", ["minimal", "standard", "full"])
@pytest.mark.parametrize("speculative", [False, True])
def test_runtime_guard_removes_context_and_attribution_after_budget_wait(rt, tier, speculative):
    setup(rt)
    row = context(context_tier=tier, speculative_prefetch=speculative)
    asyncio.run(rt._hub.bus.run_middleware("before_reply_context", row, concurrent=True))
    assert row.prefetch_valid and row.prefetch_valid()
    row.add_block("past_exchange", "同一件旧事")
    tags = [tag for tag, _ in select_blocks(row)]
    assert tags.count("shared_moment") == 1 and "past_exchange" not in tags
    ingest(rt, "102", "上次那个蓝色尖顶我说错了", "c", time.time()-2)
    asyncio.run(validate_continuity(row, rt._hub, quiet=False))
    assert not any(block.startswith(("[shared_moment]", "[past_exchange]")) for block in row.system_blocks)
    assert not row.extra.get("shared_moment_evidence_ids") and not row.extra.get("shared_moment_event_id")


@pytest.mark.parametrize("kind", ["event", "receipt"])
def test_only_real_delivery_consumes_a_shared_exchange(rt, kind):
    setup(rt, kind)
    row = context()
    asyncio.run(rt._before_reply_context(row))
    assert lookup(rt, context(), "p")
    for delivered in (False, True):
        meta = _build_reply_sent_metadata(
            sess=SimpleNamespace(is_private=False), bot_msg_id=f"bot{delivered}", msg_id="new",
            vibe_mode=GroupChatMode.CHILL_FADE, is_direct=True, is_ongoing=False, draft_text="尖顶呀",
            sent_att_records=[], reply_ctx=row, platform_msg_ids=["real"] if delivered else [],
        )
        assert meta["shared_moment_evidence_ids"] == row.extra["shared_moment_evidence_ids"]
        asyncio.run(rt._on_reply_sent(ReplySentEvent(ROOM, "42", "尖顶呀", persona_id="p", metadata=meta)))
        assert bool(lookup(rt, context(), "p")) != delivered


def test_forgetting_and_older_guard_are_respected(rt):
    setup(rt)
    row = context()
    row.prefetch_valid = lambda: False
    asyncio.run(attach_shared_moment(rt, row, "p"))
    assert row.system_blocks and not row.prefetch_valid()
    rt.store.add_memory(MemoryRecord(ROOM, "已删除的细节", persona_id="p", status="forgotten", evidence_ids=[1]))
    assert not lookup(rt, context(), "p")


@pytest.mark.parametrize("change", ["user", "assistant", "excluded"])
def test_previous_pair_lookup_cannot_restore_revoked_material(rt, change):
    setup(rt, "receipt")

    def past():
        return shared_moments(rt.store, "p", ROOM, "42", rt._is_umo_allowed,
                              {"member_id": "101", "text": "上次钟楼的蓝色尖顶怎么样了"})["items"]

    assert past()
    if change == "excluded":
        MemberControls(rt.handle, rt.store).update(ROOM, "101", {"remember": False})
    else:
        rt.store.execute("UPDATE evidence SET metadata_json=json_set(metadata_json,'$.recalled',1) WHERE role=?", (change,))
    assert not past()
