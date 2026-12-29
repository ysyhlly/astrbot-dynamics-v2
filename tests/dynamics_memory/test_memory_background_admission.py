"""Regression coverage for service outages and redundant remote memory jobs."""

import asyncio
import json
import time

import pytest

from chat_dynamics.sdk import DynamicsHub, IdleTickEvent
from chat_dynamics.services.budget import AgentBudgetScheduler
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, LearningTrait, UtteranceFeedback
from dynamics_memory.services.runtime_bg import (
    background_paused,
    schedule_extractions,
    schedule_feedback_cycle,
    schedule_idle_impressions,
    schedule_impression_refresh,
)

ROOM = "qq:GroupMessage:121"
MEMBER = "123456789"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    rt = plugin.runtime
    rt.config.update(provider_settings_background_llm_provider_id="shared", extraction_min_turns=1,
                     impression_min_messages=1, impression_refresh_cooldown_hours=0,
                     impression_refresh_min_delta_msgs=1, enable_vectors=False, feedback_distill_min_cases=1)
    budget = AgentBudgetScheduler(circuit_threshold=1, circuit_base_cooldown=30)
    hub.llm.bind_budget(budget)
    jobs, usage = [], []
    hub.llm.set_usage_listener(usage.append)

    def submit(factory, **kwargs):
        jobs.append(factory)
        return True

    async def chat(prompt, **kwargs):
        assert "group_sampling" not in kwargs
        if not prompt.startswith("{"):
            return json.dumps({"summary": "爱喝茶", "highlights": ["爱好：绿茶", "口味：清淡", "习惯：早起"]})
        payload = json.loads(prompt)
        if "items" in payload:
            return json.dumps({"evaluations": [{"feedback_id": payload["items"][0]["feedback_id"],
                                                "verdict": "positive", "signal_type": "explicit_positive"}]})
        if "cases" in payload:
            return '{"group_lessons":[],"persona_global_lessons":[]}'
        return '{"memories":[],"traits":[],"events":[],"culture":[]}'

    monkeypatch.setattr(hub.llm, "submit_background", submit)
    hub.llm.bind_chat(chat, resolve_service=lambda _: {"id:shared"})
    rt.store.add_evidence(EvidenceTurn(ROOM, MEMBER, "我每天早上会喝绿茶", group_id="121", persona_id="p"))
    rt.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=ROOM, persona_id="p", reply_text="好啊", replied_at=time.time() - 600,
    ))
    try:
        yield rt, budget, jobs, usage
    finally:
        plugin.dispose()


def test_circuit_rechecked_after_queueing_and_original_work_resumes(runtime):
    rt, budget, jobs, usage = runtime
    event = IdleTickEvent(umo=ROOM, persona_id="p")

    async def submit():
        now = time.time()
        await schedule_extractions(rt, event, now)
        await schedule_feedback_cycle(rt, event, now)
        await schedule_idle_impressions(rt, event)

    async def drain():
        while jobs:
            await jobs.pop(0)()

    async def run():
        await submit()
        assert len(jobs) == 3
        budget._record_failure("shared", ConnectionError())
        await drain()
        await submit()
        assert not jobs and not usage and not budget._probes
        assert not rt._inflight_extractions and not rt._inflight_feedback and not rt._inflight_impressions
        assert len(rt.store.list_unextracted_evidence(ROOM)) == 1
        assert rt.store.feedback.get_feedback(1).window_status == "pending"
        assert not rt._extract_cooldown_until and not rt._feedback_cooldown_until
        budget._record_success("shared")
        await submit()
        await drain()
        assert not rt.store.list_unextracted_evidence(ROOM)
        assert rt.store.feedback.get_feedback(1).window_status == "evaluated"
        assert [r.call_type for r in usage] == ["memory_extract", "feedback_eval", "feedback_distill", "member_impression"]

    asyncio.run(run())


def test_independent_feedback_provider_and_inherited_default(runtime):
    rt, budget, jobs, usage = runtime
    rt.config.update(provider_settings_background_llm_provider_id="", learning_analysis_provider="",
                     provider_settings_llm_provider_id="", feedback_eval_provider_id="separate")
    budget._record_failure("shared", TimeoutError())
    assert background_paused(rt) and not background_paused(rt, feedback=True)
    event = IdleTickEvent(umo=ROOM, persona_id="p")
    assert asyncio.run(schedule_feedback_cycle(rt, event, time.time()))
    asyncio.run(jobs.pop()())
    assert usage and all(record.provider_id == "separate" for record in usage)
    assert not budget.snapshot()["circuit_skips"]


def test_dropped_impression_releases_reservation_without_immediate_resubmission(runtime, monkeypatch):
    rt, _, _, _ = runtime
    calls = []

    def full(factory, **kwargs):
        calls.append(factory)
        kwargs["on_drop"]()
        return False

    monkeypatch.setattr(rt.handle.hub.llm, "submit_background", full)
    for _ in range(3):
        assert not schedule_impression_refresh(rt, ROOM, MEMBER)
    assert not rt._inflight_impressions and len(calls) == 1
    rt._impression_cooldown_until[(ROOM, MEMBER)] = time.time() - 1
    assert not schedule_impression_refresh(rt, ROOM, MEMBER)
    assert len(calls) == 2


def test_impression_ignores_count_only_changes_but_refreshes_new_evidence(runtime):
    rt, _, _, usage = runtime

    def refresh(**kwargs):
        return asyncio.run(rt.impression_service.refresh_member_impression(ROOM, MEMBER, persona_id="p", **kwargs))

    assert refresh()["status"] == "created"
    rt.store.add_evidence(EvidenceTurn(ROOM, MEMBER, "[图片]", group_id="121", persona_id="p"))
    assert refresh()["reason"] == "unchanged_materials"
    assert len(usage) == 1
    assert refresh(force=True)["status"] == "updated"
    rt.store.add_evidence(EvidenceTurn(ROOM, MEMBER, "我现在更喜欢红茶了", group_id="121", persona_id="p"))
    assert refresh()["status"] == "updated"
    assert len(usage) == 3


@pytest.mark.parametrize("change", ["edit", "delete", "hide", "new_card"])
def test_concurrent_change_discards_generated_impression(runtime, change):
    rt, _, _, _ = runtime
    imp = rt.impression_service
    card = {"summary": "喜欢茶", "highlights": ["爱好：绿茶", "口味：清淡", "习惯：早起"]}

    async def change_while_generating(prompt, **kwargs):
        assert "绿茶" in prompt
        if change == "new_card":
            imp.save_impression(ROOM, MEMBER, {**card, "summary": "手工更正"}, persona_id="p")
        elif change == "delete":
            rt.store.delete_evidence(1)
        elif change == "hide":
            rt.store.update_evidence(1, hidden=True)
        else:
            rt.store.update_evidence(1, text="我只喝水")
        return json.dumps(card)

    result = asyncio.run(imp.refresh_member_impression(ROOM, MEMBER, persona_id="p", llm_chat=change_while_generating))
    assert not result["ok"]
    rows = rt.store.fetchall("SELECT value_json FROM learning_traits")
    assert [json.loads(r["value_json"])["summary"] for r in rows] == (["手工更正"] if change == "new_card" else [])


def test_no_learning_and_linked_sources_are_checked_across_refresh(runtime):
    rt, _, _, _ = runtime
    imp = rt.impression_service

    def evidence(sender, text, **kwargs):
        return rt.store.add_evidence(EvidenceTurn(ROOM, sender, text, group_id="121", persona_id="p", **kwargs))

    evidence(MEMBER, "不应看见的发言", metadata={"no_learning": True})
    evidence(MEMBER, "聊聊茶叶吧", message_id="ask")
    answer = evidence("bot", "茶山见", role="assistant", metadata={"trigger_msg_id": "ask", "trigger_sender_id": MEMBER})
    peer = evidence("222", "我们是一起爬山的搭子")
    rt.store.upsert_trait(LearningTrait(ROOM, "relationship", "朋友", {"text": "爬山搭子"}, persona_id="p",
                                       member_id=MEMBER, evidence_ids=[peer.id]))
    captured = []

    async def respond(prompt, **kwargs):
        captured.append(prompt)
        return json.dumps({"summary": "喝茶爬山", "highlights": ["爱好：绿茶", "口味：清淡", "习惯：早起"]})

    for _ in range(2):
        result = asyncio.run(imp.refresh_member_impression(ROOM, MEMBER, persona_id="p", force=True, llm_chat=respond))
        assert result["ok"] and {peer.id, answer.id} <= set(result["trait"]["evidence_ids"])
        assert "不应看见" not in captured[-1] and "爬山搭子" in captured[-1] and "茶山见" in captured[-1]
    rt.store.update_evidence(peer.id, hidden=True)
    assert imp.get_member_impression(ROOM, MEMBER, persona_id="p") is None


def test_unaddressed_placeholders_are_not_sent_or_cited_and_ack_is_atomic(runtime):
    rt, budget, _, _ = runtime
    for mid, meta in [("skipped", {}), ("mention", {"mentioned_ids": ["another"]}), ("quoted", {}),
                      ("reaction", {"reply_to_id": "quoted"}), ("recalled", {"recalled": True})]:
        rt.store.add_evidence(EvidenceTurn(ROOM, MEMBER, "[图片]" if mid != "recalled" else "撤回的内容",
                                           message_id=mid, group_id="121", metadata=meta, persona_id="p"))
    calls = []

    async def chat(prompt, **kwargs):
        calls.append([t["id"] for t in json.loads(prompt)["evidence"]])
        if len(calls) == 1:
            raise ConnectionError()
        if len(calls) == 2:
            return json.dumps({"memories": [{"content": "无依据", "evidence_ids": [2]}]})
        return json.dumps({"memories": []})

    rt.handle.hub.llm.bind_chat(chat)
    assert asyncio.run(rt.extraction_service.extract_pending_turns(ROOM))["error"]
    assert len(rt.store.list_unextracted_evidence(ROOM)) == 6
    budget._record_success("shared")
    assert asyncio.run(rt.extraction_service.extract_pending_turns(ROOM))["processed_turns"] == 0
    assert len(rt.store.list_unextracted_evidence(ROOM)) == 6
    assert calls == [[1, 3, 4, 5]] * 2
    assert asyncio.run(rt.extraction_service.extract_pending_turns(ROOM))["processed_turns"] == 3
    assert asyncio.run(rt.extraction_service.extract_pending_turns(ROOM))["processed_turns"] == 3
    assert calls[2:] == [[1, 3]]  # Remaining media-only chunk has no substantive text.
    assert not rt.store.list_unextracted_evidence(ROOM) and not rt.store.fetchall("SELECT id FROM memories")
    assert rt.store.get_evidence(2).text == "[图片]"
