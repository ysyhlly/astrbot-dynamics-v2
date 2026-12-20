import asyncio
import time

import pytest
from test_autonomy_live_regressions import PID, UMO, Scene

from chat_dynamics.sdk import ReplyContext, ReplySentEvent
from chat_dynamics.sdk.expression import preferred_self, wrong_voice
from chat_dynamics.services.autonomy_decision import build_speak_prompt, clean_draft
from dynamics_memory.models import EvidenceTurn

SEED = "群友先说晚上来，最终确认「9点一样打」，把开黑时间定在21点"
CARD = {"name": "安安", "personality": "喜欢留白", "system_prompt": "保密信息。第一人称稳定自称「吾辈」"}


def test_controlled_voice_and_event_anchors():
    assert preferred_self(CARD) == "吾辈"
    assert not preferred_self({"system_prompt": "禁止自称吾辈"})
    assert wrong_voice("我猜结尾是开放式的", CARD)
    assert not wrong_voice("歌词里那句「我想回家」挺好听", CARD)
    assert not wrong_voice("有点忘我了", CARD)
    intent = {"source": "memory", "draft_text": SEED, "cue_facts": {"phase": "past"}}
    for source in ("memory", "reading", "spontaneous", "postscript"):
        system, text = build_speak_prompt(state={}, clock={}, intent={**intent, "source": source},
                                          character=CARD, thought="", recent_lines=[], group_id="123")
        assert "稳定自称「吾辈」" in text and "保密信息" not in system + text
    for text in ("九点那场我记着呢，别再临时改时间，我就守着这个点。", "吾辈也会来开黑", "时间真快",
                 "今晚还开黑吗", "开黑记得准时上线", "开黑已经结束了"):
        assert not clean_draft(text, intent=intent, prior=[])[0]
    assert clean_draft("前天那局后来打成没？", intent=intent, prior=[])[0]
    assert clean_draft("我喜欢那种小面馆", intent={"source": "reading"}, prior=[], character=CARD)[1] == "voice_mismatch"
    assert not clean_draft("吾辈每天去这家小面馆吃面", intent={"source": "reading"}, prior=[], character=CARD)[0]


@pytest.mark.parametrize("case", ["absent", "seen", "other", "cancel", "done", "stop", "old", "wrong_persona"])
def test_legacy_and_elapsed_plan_availability(tmp_path, case):
    async def run():
        scene = Scene(tmp_path)
        mem = scene.mem
        try:
            now = time.time()
            anchor = now - 43 * 3600
            owner = "u-1"

            def save(ts, text, sender=owner, persona=PID):
                return mem.store.add_evidence(EvidenceTurn(UMO, sender, text, persona_id=persona, group_id="101", timestamp=ts))

            e = save(anchor, "今晚9点一样打，来开黑吧")
            cid = mem.followup_queue.enqueue_cue(umo=UMO, member_id=owner, persona_id=PID,
                summary=SEED, source_evidence_ids=[e.id], group_id="101", now=anchor)
            assert cid
            if case == "old":
                mem.store.execute("UPDATE evidence SET timestamp=? WHERE id=?", (now - 80 * 3600, e.id))
            if case not in ("absent", "wrong_persona"):
                save(now - 1000, "天气不错", "u-2" if case == "other" else owner)
            elif case == "wrong_persona":
                save(now - 500, "天气不错", persona="other")
            if case in ("stop", "cancel", "done"):
                save(now - 800, {"stop": "别再问了", "cancel": "那局开黑取消了", "done": "开黑已经结束了"}[case])
            results = await scene.hub.panel.dispatch("GET", "/api/dynamics/memory/autonomy/candidates",
                                                     params={"umo": UMO, "persona_id": PID})
            assert bool(results["items"]) == (case == "seen")
            if case == "seen":
                facts = results["items"][0]["event"]
                assert facts["phase"] == "past" and facts["participation"] == "unconfirmed"
                assert facts["source_at"] == anchor
            assert mem.store.fetchone("SELECT status FROM followup_cues WHERE id=?", (cid,))["status"] == "pending"
        finally:
            await scene.close()
    asyncio.run(run())


def test_off_topic_prefetch_and_sent_text_do_not_claim_cue(tmp_path):
    async def run():
        scene = Scene(tmp_path)
        try:
            cid = scene.cue()
            ctx = ReplyContext(UMO, "101", PID, "今天吃面", sender_id="u-1", extra={"speculative_prefetch": True})
            await scene.mem._before_reply_context(ctx)
            assert not ctx.extra.get("followup_cue_id")
            await scene.mem._on_reply_sent(ReplySentEvent(UMO, "101", "哪种面？", persona_id=PID,
                metadata={"bot_msg_id": "f-1", "trigger_sender_id": "u-1", "followup_cue_id": cid}))
            row = scene.mem.store.fetchone("SELECT * FROM followup_cues WHERE id=?", (cid,))
            assert row["status"] == "pending" and row["injected_at"] and not row["consumed_at"]
            assert not scene.mem.followup_queue.build_reactive_followup_block(UMO, "u-1", persona_id=PID, query="电脑修回来啦")[1]
            assert scene.mem.followup_queue.build_reactive_followup_block(
                UMO, "u-1", persona_id=PID, query="电脑修回来啦", now=row["injected_at"] + 1801)[1] == cid
        finally:
            await scene.close()
    asyncio.run(run())


def test_cancel_during_dispatch_wait_blocks_followup(tmp_path):
    async def run():
        scene = Scene(tmp_path)
        try:
            cid = scene.cue()
            scene.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            scene.draft = "上次那台电脑后来修好了没"
            scene.on_draft = lambda: scene.mem.store.add_evidence(EvidenceTurn(
                UMO, "u-1", "电脑修理取消了", persona_id=PID, group_id="101", timestamp=time.time() - 1))
            result = await scene.run()
            assert result["action"] != "speak" and not scene.captured
            assert scene.mem.store.fetchone("SELECT status FROM followup_cues WHERE id=?", (cid,))["status"] == "pending"
        finally:
            await scene.close()
    asyncio.run(run())
