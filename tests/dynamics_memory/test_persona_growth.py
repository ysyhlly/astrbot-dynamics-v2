"""M5 persona-growth tests: stances, reviewed revisions, rollback, reflections."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from dynamics_memory.services import persona_growth as pg
from dynamics_memory.services.extraction import UnifiedExtractionService
from dynamics_memory.store import UnifiedMemoryStore


def _store(tmp_path):
    store = UnifiedMemoryStore(tmp_path / "memory.db")
    store.init()
    return store


def test_stance_review_approve_and_rollback_via_existing_review_queue(tmp_path) -> None:
    store = _store(tmp_path)
    now = 100_000.0
    stance = pg.create_stance(store, "anan", topic="甜豆腐脑", position="甜的好吃", confidence=0.6,
                              evidence_refs=["e1"], now=now)
    assert stance["status"] == "active" and stance["revision"] == 1
    assert pg.create_stance(store, "anan", topic="甜豆腐脑", position="另一个", now=now)["stance_id"] == stance["stance_id"]

    review = pg.propose_stance_update(store, stance_id=stance["stance_id"], new_position="咸的也不错",
                                      confidence=0.7, reason="尝了朋友做的", evidence_refs=["e2"], now=now + 10.0)
    assert review["status"] == "pending" and review["kind"] == pg.REVIEW_KIND and review["domain"] == pg.REVIEW_DOMAIN
    # pending proposal: the stance is not changed yet
    assert pg.get_stance(store, stance["stance_id"])["position"] == "甜的好吃"

    fake_extraction = SimpleNamespace(store=store)
    result = UnifiedExtractionService.approve_review(fake_extraction, review["id"], actor="admin")
    assert result["status"] == "approved"
    current = pg.get_stance(store, stance["stance_id"])
    assert current["position"] == "咸的也不错" and current["confidence"] == 0.7 and current["revision"] == 2
    revisions = pg.list_stance_revisions(store, stance["stance_id"])
    assert len(revisions) == 2 and revisions[0]["position"] == "咸的也不错"

    rolled = UnifiedExtractionService.rollback_review(fake_extraction, review["id"], actor="admin")
    assert rolled["status"] == "rolled_back"
    restored = pg.get_stance(store, stance["stance_id"])
    assert restored["position"] == "甜的好吃" and restored["revision"] == 3
    assert store.get_review(review["id"]).status == "rolled_back"


def test_pending_proposal_dedupe_and_reflections(tmp_path) -> None:
    store = _store(tmp_path)
    stance = pg.create_stance(store, "anan", topic="周末", position="想出门", now=200_000.0)
    with pytest.raises(ValueError):
        pg.propose_stance_update(store, stance_id=stance["stance_id"], new_position="想在家",
                                 reason="没有证据", now=200_005.0)
    a = pg.propose_stance_update(store, stance_id=stance["stance_id"], new_position="想在家",
                                 reason="下雨", evidence_refs=["e1"], now=200_010.0)
    b = pg.propose_stance_update(store, stance_id=stance["stance_id"], new_position="随便",
                                 reason="另一个", evidence_refs=["e2"], now=200_020.0)
    assert a["id"] == b["id"]
    with pytest.raises(ValueError):
        pg.propose_stance_update(store, stance_id=stance["stance_id"], new_position="想出门", now=200_030.0)

    ref = pg.add_reflection(store, "anan", summary="最近总想着海边的潮汐。", evidence_refs=["e1"], now=200_040.0)
    items = pg.list_reflections(store, "anan")
    assert len(items) == 1 and items[0]["reflection_id"] == ref["reflection_id"]
    assert items[0]["summary"].startswith("最近总想着")


def test_reflection_generation_is_low_frequency_and_uses_material(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        pg.create_stance(store, "anan", topic="海", position="喜欢夜里听浪", now=300_000.0)
        prompts: list[str] = []

        async def fake_chat(prompt: str, system: str) -> str:
            prompts.append(prompt)
            return "最近总想起海边的声音，也许我只是想再去走走。"

        first = await pg.generate_reflection(store, "anan", chat=fake_chat, now=300_000.0)
        assert first["ok"] is True and first["reflection"]["summary"].startswith("最近总想起海边")
        assert "海" in prompts[0] and "夜里听浪" in prompts[0]
        too_soon = await pg.generate_reflection(store, "anan", chat=fake_chat, now=300_010.0)
        assert too_soon["ok"] is False and too_soon["reason"] == "reflection_too_soon"
        forced = await pg.generate_reflection(store, "anan", chat=fake_chat, now=300_020.0, force=True)
        assert forced["ok"] is True and len(pg.list_reflections(store, "anan")) == 2

    asyncio.run(run())
