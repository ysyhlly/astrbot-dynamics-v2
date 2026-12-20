"""User replies, acknowledgement of sticker delivery, and evidence share one recipient."""
import asyncio
import time
from types import SimpleNamespace

from chat_dynamics.models import CoreConfig, GroupChatMode, PacedPlan, PacedSegment, RoutingResult
from chat_dynamics.sdk import DynamicsHub, ReplySentEvent, TurnEvent
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.services import delivery_control as dc
from chat_dynamics.store import CoreSessionStore
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, UtteranceFeedback
from visual_media.services.llm_tools import VisualToolSuite
from visual_media.store import StickerFeedbackStore, VisualStore

UMO = "qq:GroupMessage:44"


def test_receipt_bound_to_bubble_and_original_speaker(tmp_path):
    async def run():
        hub = DynamicsHub()
        core = CoreSessionStore(tmp_path / "core.db")
        media = VisualStore(tmp_path / "visual.db")
        core.init()
        media.init()
        feedback = StickerFeedbackStore(media)
        feedback.ensure_tables()
        mem = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path / "memory")
        handle = hub.register_extension("visual_media", "2")
        visual = VisualToolSuite(handle, SimpleNamespace(data_dir=tmp_path / "media"), None, feedback_store=feedback)
        handle.on("after_reply_sent", visual.after_reply_sent)
        handle.on("on_turn_ingested", visual.on_turn_ingested)
        turns = []
        handle.on("on_turn_ingested", turns.append)

        async def send(_umo, _gid, text, meta):
            if text:
                return ["text"]
            sid = meta["attachments"][0]["sticker_id"]
            return False if sid == "failed" else {"message_id": sid + "-receipt"}

        scheduler = CoreDialogueScheduler(
            handle=hub.register_extension("chat_dynamics", "2"), config=CoreConfig(enable=True, takeover_all=True),
            store=core, segment_sender=send, sleep_fn=lambda _: asyncio.sleep(0))
        ts = time.time() - 40
        sess = scheduler._get_or_create_session(UMO, group_id="44", persona_id="anan", bot_id="bot")
        sess.dag.add_message(msg_id="q", user_id="alice", text="来张图", sender_name="A", timestamp=ts - 1)

        async def deliver(sids, text, stamp):
            sent = []
            segments, _ = await dc.deliver_paced_segments(
                scheduler, umo=UMO, group_id="44", plan=PacedPlan([PacedSegment(text)]),
                attachments=[{"type": "sticker", "sticker_id": sid} for sid in sids],
                base_meta={"trigger_msg_id": "q"}, sent_attachments_out=sent)
            return await dc.finalize_sent_reply(
                scheduler, sess=sess, umo=UMO, group_id="44", msg_id="q", persona_id="anan",
                vibe_mode=GroupChatMode.CHILL_FADE, routing=RoutingResult(), is_direct=True, is_ongoing=False,
                draft_text=text, sent_segments=segments, sent_att_records=sent, first_sent_ts=stamp,
                reply_ctx=SimpleNamespace(sender_id="alice", extra={"staged_sticker_ids": sids}))

        async def react(who, quote="", mentions=(), persona="anan", text="哈哈"):
            await scheduler.ingest_message(
                umo=UMO, group_id="44", user_id=who, sender_name=who, text=text,
                msg_id=f"m{len(turns)}", reply_to_id=quote, mentioned_users=list(mentions), bot_id="bot",
                persona_id=persona, timestamp=ts+1+len(turns))
            return turns[-1].metadata["feedback_target"]["kind"]

        score = feedback.get_sticker_effectiveness
        try:
            first = await deliver(["a", "b", "failed"], "送你", ts)
            assert first.metadata["platform_msg_ids"] == ["text", "a-receipt", "b-receipt"]
            assert score("failed")["confirmed_count"] == 0
            assert score("a")["last_platform_msg_ids"] == ["a-receipt"]
            assert await react("stranger") == "background"
            assert await react("alice", mentions=["peer"]) == "other"
            assert await react("alice", "q", ["bot"]) == "other"
            assert await react("alice", "text") == "exact"
            assert await react("alice", "a-receipt", ["peer"]) == "other"
            assert not score("a")["positive_count"] and not score("b")["positive_count"]
            assert await react("bob", "b-receipt") == "exact"
            assert score("b")["avg_score"] == 1
            await visual.on_turn_ingested(turns[-1])
            assert score("b")["avg_score"] == 1
            assert score("a")["avg_score"] == 0
            assert await react("alice", "a-receipt", persona="other") == "other"
            assert score("a")["avg_score"] == 0
            assert "q" not in sess.dag.nodes
            assert await react("alice", text="请再发张图") == "background"
            assert "q" not in sess.dag.nodes
            sess.dag.add_message(msg_id="q", user_id="alice", text="发张图", sender_name="A", timestamp=ts+8)
            await deliver(["single"], "", ts+8.5)
            assert await react("peer", mentions=["bot"]) == "direct"
            assert not score("single")["positive_count"]
            assert await react("alice") == "target"
            assert score("single")["positive_count"] == 1
            assert await react("alice", mentions=["peer"]) == "other"
            assert await react("alice", text="别发图") == "background"
            assert score("single")["avg_score"] == 1
        finally:
            await scheduler.close()
            mem.dispose()
            handle.dispose()
            core.close()
            media.close()
    asyncio.run(run())


def test_memory_obeys_graph_even_for_the_target_member(tmp_path):
    mem = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        db = mem.store
        t = time.time() - 100
        for i in (1, 2):
            db.feedback.create_pending_utterance(UtteranceFeedback(
                umo=UMO, target_member_id="u", reply_text="嗯", bot_msg_id=f"b{i}", replied_at=t+i,
                platform_msg_ids=[f"p{i}"]))
        for i, (kind, anchor) in enumerate([("other",""), ("background",""), ("direct","b2"), ("target","b2"),
                                             ("exact","p1"), ("target","unknown")]):
            db.add_evidence(EvidenceTurn(
                umo=UMO, sender_id="u", message_id=f"i{i}", role="user", text=str(i), timestamp=t+5+i,
                metadata={"feedback_target":{"kind":kind, "message_id":anchor}, "mentions_bot":True,
                          "reply_to_id":anchor if kind == "exact" else ""}))
        result = db.feedback.find_matured_pending(UMO, force_all=True)
        assert [[(v["text"],v["attribution"]) for v in w["followups"]] for w in result] == [
            [("4","exact")], [("1","background"),("2","direct"),("3","target")]]
    finally:
        mem.dispose()


def test_no_time_only_sticker_matching_or_cross_scope_reuse(tmp_path):
    db = VisualStore(tmp_path / "visual.db")
    db.init()
    store = StickerFeedbackStore(db)
    store.ensure_tables()
    suite = VisualToolSuite(None, SimpleNamespace(data_dir=tmp_path / "media"), None, feedback_store=store)
    try:
        asyncio.run(suite.after_reply_sent(ReplySentEvent(UMO, "44", "x", persona_id="p",
                    metadata={"staged_sticker_ids":["s"],"platform_msg_ids":["id"]})))
        for umo, persona, meta in [
            (UMO,"p",{}), (UMO,"p",{"reply_to_id":"other"}),
            ("qq2:GroupMessage:44","p",{"reply_to_id":"id"}), (UMO,"alt",{"reply_to_id":"id"}),
            (UMO,"p",{"reply_to_id":"id","sticker_reaction":{"sticker_id":"other","score":1}}),
            (UMO,"p",{"sticker_reaction":{"sticker_id":"s","reply_to_id":"wrong","score":1}}),
        ]:
            suite._track_turn_sticker_reaction(TurnEvent(umo, "44", "peer","Peer","哈哈",
                                                         persona_id=persona,metadata=meta), "44")
        assert store.get_sticker_effectiveness("s")["avg_score"] == 0
    finally:
        db.close()



def test_conflicting_or_hidden_graph_receipts_do_not_receive_feedback():
    from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
    from chat_dynamics.services.graph_identity import bind_delivery

    graph = ConversationDAG(UMO)
    router = ConversationRouter()
    def target(mid, ref, author="bot"):
        node = graph.add_message(msg_id=mid, user_id="alice", sender_name="alice", text="哈哈",
                                 timestamp=40,reply_to_id=ref,metadata={"reply_sender_id":author})
        return router.feedback_target(graph,node,bot_id="bot",direct=True)["kind"]

    for i in (1,2):
        node=graph.add_message(msg_id=f"b{i}",user_id="bot", sender_name="bot",text="hi",timestamp=30+i,is_bot=True)
        bind_delivery(graph,node,["ambiguous",f"p{i}"],["x","y"],[])
    assert target("m1","ambiguous")=="other"
    assert target("m2","p2")=="exact"
    assert target("m3","p1","peer")=="other"
    graph.nodes["b1"].metadata["recalled"]=True
    assert target("m4","p1")=="other"
    assert target("m5","unseen","")=="other"
    assert target("m6","unseen","bot")=="exact"


def test_unconfirmed_delivery_is_never_reaction_eligible(tmp_path):
    db = VisualStore(tmp_path / "visual.db")
    db.init()
    store = StickerFeedbackStore(db)
    store.ensure_tables()
    suite = VisualToolSuite(None, SimpleNamespace(data_dir=tmp_path / "media"), None, feedback_store=store)
    try:
        asyncio.run(suite.after_reply_sent(ReplySentEvent(UMO, "44", "text", persona_id="p",
            metadata={"staged_sticker_ids":["s"],"platform_msg_ids":["text"],
                      "attachments":[{"sticker_id":"s","platform_msg_ids":[]}]})))
        assert store.get_sticker_effectiveness("s")["confirmed_count"] == 0
        assert not store.record_reaction_feedback("44",reply_to_msg_id="text",reaction_score=1)
    finally:
        db.close()
