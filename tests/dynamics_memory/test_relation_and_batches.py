"""Synthetic input; no online model or account needed."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from test_local_extraction import UMO, add, result, stack  # noqa: F401

from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services.runtime_bg import find_ready_extraction_umos, schedule_extractions

CASES = [
    ("episodic", "昨天水壶落在教室了", "我今天又把水壶落在教室了", "repeat"),
    ("episodic", "周一错过了校车", "周三又错过校车了", "repeat"),
    ("episodic", "早上寄了耳机去维修", "耳机修好了，刚拿回来", "progress"),
    ("planned", "周末约了做手工", "手工做完了", "progress"),
    ("planned", "约定周六读书会", "我取消这周六的读书会", "cancel"),
    ("planned", "周五参加辩论赛", "要不要换成周四？还没决定", "uncertain"),
    ("factual", "小猫叫小黑", "说错了，小猫叫小花", "correction"),
    ("preference", "咖啡不加糖", "现在口味变了，咖啡要加糖", "correction"),
    ("episodic", "在周二演出", "我记错了，演出是在周五", "correction"),
    ("factual", "喜欢喝牛奶", "喜欢喝牛奶", "same"),
    ("preference", "喜欢乌龙茶", "我也喜欢乌龙茶，不过不爱绿茶", "other_person"),
]


@pytest.mark.parametrize("kind,old,raw,relation", CASES)
def test_supersedes_only_candidates_not_automatic_replacements(stack, kind, old, raw, relation):  # noqa: F811
    now = time.time()
    prev = stack.db.add_evidence(EvidenceTurn(UMO, "owner", old, persona_id="p", timestamp=now - 86400))
    first = stack.db.add_memory(MemoryRecord(UMO, old, atom_type=kind, persona_id="p", evidence_ids=[prev.id]))
    who = "someone" if relation == "other_person" else "owner"
    turn = stack.db.add_evidence(EvidenceTurn(UMO, who, raw, persona_id="p", timestamp=now))
    payload = {"memories": [{"content": raw, "atom_type": kind, "evidence_ids": [turn.id],
                             "supersedes": [first.id, True, 1.5, first.id]}]}
    stats = asyncio.run(stack.service.apply_extraction_payload(UMO, "p", [turn], payload))
    assert stats["relations"] == {relation: 1}
    assert stats["conflicts_queued"] == int(relation in {"correction", "cancel"})
    assert stack.db.get_memory(first.id).status == "active"
    assert stack.db.list_memories(UMO)["total"] == 2
    if relation == "repeat":
        second = stack.db.list_memories(UMO)["items"][0]
        assert second["metadata"]["related_events"] == [{"relation": "repeat", "memory_id": first.id}]


@pytest.mark.parametrize("change", ["out_of_prompt", "edited", "hidden", "other_role"])
def test_recheck_prior_and_only_allow_offered_targets(stack, change):  # noqa: F811
    prev = stack.db.add_evidence(EvidenceTurn(UMO, "owner", "蓝猫叫阿大", persona_id="p",
                                             timestamp=time.time()-86400, extracted=True))
    old = stack.db.add_memory(MemoryRecord(UMO, prev.text, persona_id="p", evidence_ids=[prev.id]))
    turn = stack.db.add_evidence(EvidenceTurn(UMO, "owner", "说错了，我家蓝猫叫小黑。", persona_id="p"))

    async def chat(prompt, **kw):
        if change == "edited":
            stack.db.update_memory(old.id, content="家里没有猫")
        elif change == "hidden":
            stack.db.update_evidence(prev.id, hidden=True)
        elif change == "other_role":
            stack.db.execute("UPDATE evidence SET persona_id='other' WHERE id=?", (prev.id,))
        elif change == "out_of_prompt":
            later = stack.db.add_memory(MemoryRecord(UMO, "不在候选里", persona_id="p", evidence_ids=[prev.id]))
            old.id = later.id
        return json.dumps({"memories": [{"content": turn.text, "evidence_ids": [turn.id], "supersedes": [old.id]}]})

    stack.hub.llm.bind_chat(chat)
    stats = asyncio.run(stack.service.extract_pending_turns(UMO))
    assert stats["conflicts_queued"] == 0
    assert not stack.db.fetchall("SELECT id FROM review_queue WHERE kind='memory_conflict'")


def test_oldest_due_does_not_pull_fresh_or_queued_new_evidence(stack):  # noqa: F811
    old = add(stack, 2, age=3650)
    old.extend(add(stack, 2, age=1100))
    fresh = add(stack, 3, age=850)
    stack.p.config.update(extraction_min_turns=12, extraction_batch_size=14)
    now = time.time()
    assert find_ready_extraction_umos(stack.rt, UMO, 12, now) == [(UMO, 1)]
    assert not find_ready_extraction_umos(stack.rt, UMO, 12, now, include_tail=False)
    calls = []

    async def chat(prompt, **kw):
        ids = [r["id"] for r in json.loads(prompt)["evidence"]]
        calls.append(ids)
        return json.dumps(result(ids))

    async def run():
        llm = stack.hub.llm
        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, SimpleNamespace(umo=UMO, persona_id="p"), now) == 1
            fresh.extend(add(stack, 1, age=1))
            await asyncio.wait_for(llm._bg_q.join(), 4)
        finally:
            await llm.shutdown()

    asyncio.run(run())
    assert calls == [[e.id for e in old]]
    assert stack.db.list_unextracted_evidence(UMO) == fresh


def test_cancelled_due_anchor_leaves_neighbours_pending(stack):  # noqa: F811
    original = add(stack, 1, age=2400)
    waiting = add(stack, 2, age=1400)
    cutoff = time.time() - 1800
    stack.db.update_evidence(original[0].id, hidden=True)
    stats = asyncio.run(stack.service.extract_pending_turns(UMO, min_turns=1, tail_before=cutoff))
    assert stats["reason"] == "tail_no_longer_due"
    assert stack.db.list_unextracted_evidence(UMO) == waiting


@pytest.mark.parametrize("size,span,batch,expected", [(14, 2, 14, 10), (14, 75, 14, 7), (14, 2, 6, 6), (28, 75, 14, 10)])
def test_adaptive_size_uses_signal_density_and_limits(stack, size, span, batch, expected):  # noqa: F811
    for i in range(size):
        stack.db.add_evidence(EvidenceTurn(UMO, "person", f"聊一聊桌游新出的故事扩展{i}", persona_id="p",
                                           timestamp=time.time()-3000+i*span))
    stack.p.config.update(extraction_min_turns=12, extraction_batch_size=batch)
    calls = []

    async def chat(prompt, **kw):
        calls.append([r["id"] for r in json.loads(prompt)["evidence"]])
        if len(calls) == 1:
            return "broken"
        return json.dumps(result(calls[-1]))

    stack.hub.llm.bind_chat(chat)
    first = asyncio.run(stack.service.extract_pending_turns(UMO))
    assert first["split"] and first["processed_turns"] == 0 and len(calls[0]) == expected
    retry = asyncio.run(stack.service.extract_pending_turns(UMO))
    assert retry["processed_turns"] == expected // 2 and calls[1] == calls[0][:expected // 2]
    stats = stack.service.batch_stats.summary()
    assert stats["totals"]["split"] == 1 and stats["totals"]["stored"] == 1
    assert UMO not in str(stats) and "桌游" not in str(stats)
