import asyncio
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplySentEvent, TurnEvent
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.graph_identity import bind_delivery
from chat_dynamics.services.group_interaction import learn_member, member_hint
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, UtteranceFeedback
from dynamics_memory.services.feedback_quality import calibrate, uncertain
from dynamics_memory.services.feedback_utils import compute_reward

ROOM = "qq:GroupMessage:101"


def test_expired_quote_has_receipt_but_not_text_or_thread():
    graph = ConversationDAG(ROOM)
    graph.threads.lifetime = 900
    router = ConversationRouter()
    bot = graph.add_message(msg_id="b", user_id="bot", sender_name="bot", text="旧事", timestamp=10, is_bot=True)
    bind_delivery(graph, bot, ["x", "y"], ["旧", "事"], [])
    reply = graph.add_message(msg_id="new", user_id="a", sender_name="a", text="后来呢", timestamp=1488,
                              reply_to_id="y", metadata={"reply_to_sender_id": "bot"})
    assert not graph.quoted(reply).text and not graph.connect_quote(reply)
    assert router.feedback_target(graph, reply, bot_id="bot", direct=True) == {"kind": "exact", "message_id": "y"}
    bot.metadata["recalled"] = True
    assert router.feedback_target(graph, reply, bot_id="bot", direct=True)["kind"] == "other"


@pytest.mark.parametrize("variant", ["user_hidden", "reply_hidden", "source_deleted", "case_deleted", "dup",
                                    "wrong_room", "wrong_persona", "bad_anchor", "private", "other", "early_close"])
def test_late_quotes_are_idempotent_private_and_do_not_regrade(tmp_path, variant):
    async def run():
        plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path, config={"learning_group_relations_enabled": False})
        db = plugin.store
        try:
            t = time.time() - 2000
            await plugin.runtime._on_reply_sent(ReplySentEvent(ROOM, "101", "送达", persona_id="p", timestamp=t,
                metadata={"bot_msg_id": "b", "platform_msg_ids": ["p1", "p2"], "trigger_sender_id": "a"}))
            fb = db.feedback.find_by_platform_msg_id(ROOM, "p2")
            db.execute("UPDATE utterance_feedback SET window_status='evaluated',human_verified=1,human_verdict='negative',"
                       "reward=-0.9,window_closed_at=? WHERE id=?", (t + 140, fb.id))
            old = db.feedback.get_feedback(fb.id)
            event = TurnEvent(ROOM if variant != "wrong_room" else "qq:GroupMessage:102",
                              "101" if variant != "wrong_room" else "102", "a", "A", "怎么回事",
                              persona_id="other" if variant == "wrong_persona" else "p", message_id="m1",
                              timestamp=t + (259 if variant == "early_close" else 1478),
                              metadata={"bot_id": "bot", "reply_to_sender_id": "bot", "reply_to_id": "p2",
                                        "is_private": variant == "private",
                                        "feedback_target": {"kind": "other" if variant == "other" else "exact",
                                                            "message_id": "p1" if variant == "bad_anchor" else "p2"}})
            await plugin.runtime._on_turn_ingested(event)
            if variant == "dup":
                await plugin.runtime._on_turn_ingested(event)
            assert db.feedback.get_feedback(fb.id).to_dict() == old.to_dict()
            if variant == "user_hidden":
                db.execute("UPDATE evidence SET hidden=1 WHERE message_id='m1'")
            if variant == "reply_hidden":
                db.execute("UPDATE evidence SET hidden=1 WHERE id=?", (fb.bot_evidence_id,))
            if variant == "source_deleted":
                db.delete_evidence(fb.bot_evidence_id)
            if variant == "case_deleted":
                db.feedback.delete_case(fb.id)
                assert not db.fetchall("SELECT * FROM feedback_quote_links")
            assert db.feedback.get_stats(ROOM, persona_id="p")["late_quotes"] == int(variant in {"dup", "early_close"})
            assert db.feedback.get_stats(ROOM, persona_id="other")["late_quotes"] == 0
        finally:
            plugin.dispose()
    asyncio.run(run())


def test_unrelated_background_never_closes_window_early(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        t = time.time() - 330
        db = plugin.store
        db.feedback.create_pending_utterance(UtteranceFeedback(umo=ROOM, persona_id="p", reply_text="好",
            replied_at=t, platform_msg_ids=["receipt"]))
        for i in range(8):
            db.add_evidence(EvidenceTurn(ROOM, "third", "其他聊天", timestamp=t + i + 2, persona_id="p",
                                        metadata={"feedback_target": {"kind": "background"}}))
        assert not db.feedback.find_matured_pending(ROOM, now=t + 180)
        db.add_evidence(EvidenceTurn(ROOM, "friend", "这句话", timestamp=t + 259, persona_id="p",
            metadata={"feedback_target": {"kind": "exact", "message_id": "receipt"}, "reply_to_id": "receipt"}))
        f = db.feedback.find_matured_pending(ROOM, now=t + 301)[0]
        assert any(r["attribution"] == "exact" for r in f["followups"])
    finally:
        plugin.dispose()


def test_uncomfortable_response_does_not_become_reward_or_permanent_stop():
    rec = SimpleNamespace(reply_text="教室是你家吗？")
    rows = [{"text": "别这么说", "attribution": "exact"}, {"text": "[图片]", "attribution": "target"}]
    result = calibrate(rec, rows, {}, "positive", "continued_engagement", False, .62, {"has_clear_positive": True})
    assert result[0] == "neutral" and result[4]["insufficient"] and result[4]["soft_boundary"]
    assert compute_reward(*result[:4])[0] == 0
    assert uncertain(UtteranceFeedback(umo=ROOM, verdict="positive", reaction_window=rows))
    assert not uncertain(UtteranceFeedback(umo=ROOM, verdict="positive", reaction_window=rows, human_verdict="positive"))
    assert calibrate(rec, rows, {}, "negative", "explicit_correction", False, .82, {})[0] == "negative"
    state = {}
    learn_member(state, "a", "哈哈别这么说啦", "", 100)
    assert member_hint(state, "a", "哈", 200) and not member_hint(state, "b", "哈", 200)
    assert not member_hint(state, "a", "哈", 1200)
    learn_member(state, "a", "别说了", "", 1300)
    assert member_hint(state, "a", "哈", 2800)
