"""Memory indexes use mapped persona IDs, while Core and World keep their own IDs."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, TurnEvent
from chat_dynamics.sdk.growth import SCHEDULER_RECEIPT
from chat_dynamics.services.autonomy_delivery import check_cue
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import MemoryRecord, ReviewItem
from dynamics_memory.services import persona_growth as pg

ROOM = "qq:GroupMessage:101_42"
API = "/api/dynamics/memory/"
HOST = "host-p"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, filtering_settings_persona_aliases="host-p=p")
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def read(rt, path, pid=HOST, **extra):
    return asyncio.run(rt.handle.panel.dispatch("GET", API + path, params={"persona_id": pid, **extra}))


def source(rt):
    asyncio.run(rt._on_turn_ingested(TurnEvent(
        ROOM, "42", "101", "甲同学", "我明天要去参加考试", persona_id=HOST, message_id="original",
        timestamp=time.time() - 13 * 3600,
    )))
    ev = rt.store.list_unextracted_evidence(ROOM)[0]
    assert ev.persona_id == "p"
    mem = rt.store.add_memory(MemoryRecord(ROOM, ev.text, persona_id="p", atom_type="planned",
                                            evidence_ids=[ev.id], created_at=ev.timestamp))
    assert rt.followup_queue.capture_from_extraction(ROOM, [ev], [mem], persona_id="p")
    return mem


def test_m21_summary_and_core_cue_revalidation_use_original_host_identity(rt):
    mem = source(rt)
    summary = rt.handle.hub._member_summary[1]
    assert summary(ROOM, "101", HOST) == summary(ROOM, "101", "p")
    assert f"#{mem.id}" in summary(ROOM, "101", HOST)
    assert f"#{mem.id}" not in summary(ROOM, "101", "q")
    host, stored, other = [read(rt, "autonomy/candidates", pid, umo=ROOM)["items"] for pid in (HOST, "p", "q")]
    assert len(host) == len(stored) == 1 and not other
    assert host[0]["persona_id"] == HOST and stored[0]["persona_id"] == "p"
    assert host[0]["cue_id"] == stored[0]["cue_id"]
    intent = {"source_ref": host[0]["source_ref"], "draft_text": host[0]["summary"]}
    service = SimpleNamespace(_call=rt.handle.panel.dispatch)
    assert asyncio.run(check_cue(service, HOST, ROOM, intent)) == host[0]["cue_id"]
    rt.store.update_memory_status(mem.id, "forgotten")
    assert not asyncio.run(check_cue(service, HOST, ROOM, intent))


def test_m21_alias_validates_growth_evidence_and_keeps_world_note_owner(rt):
    source(rt)
    params = {"umo": ROOM, "group_id": "42"}
    items = read(rt, "autonomy/materials", HOST, **params)["items"]
    assert len(items) == 1
    assert items == read(rt, "autonomy/materials", "p", **params)["items"]
    assert not read(rt, "autonomy/materials", "q", **params)["items"]
    refs = [items[0]["ref"]]
    assert read(rt, "autonomy/materials", HOST, refs=refs, **params)["valid"] == refs
    assert not read(rt, "autonomy/materials", HOST, mode="recall", refs=refs, **params)["ok"]
    recall = asyncio.run(rt.handle.panel.dispatch("GET", API + "autonomy/materials", receipt=SCHEDULER_RECEIPT,
                         params={**params, "mode": "recall", "persona_id": HOST, "refs": refs}))
    assert recall["items"] == items

    checked = []

    async def world(params):
        checked.append(params["persona_id"])
        return {"ok": params["persona_id"] == HOST, "valid": params["refs"]}

    h = rt._hub.register_extension("dynamics_world", "2.0.0", official=True)
    h.register_api("GET", "/api/dynamics/world/autonomy/goals", world)
    body = {"operation": "opinion", "persona_id": HOST, "umo": ROOM, "topic": "读书",
            "position": "先从有趣的部分开始", "reason": "留些好奇心", "refs": [*refs, "note:1"]}
    proposed = asyncio.run(rt.handle.panel.dispatch("POST", API + "persona_growth/scoped", body=body,
                                                    receipt=SCHEDULER_RECEIPT))
    rid = proposed["review_id"]
    assert rt.store.get_review(rid).persona_id == "p"
    assert [r["id"] for r in read(rt, "persona_growth/overview")["pending_reviews"]] == [rid]
    asyncio.run(rt.handle.panel.dispatch("POST", API + "reviews/action", body={"review_id": rid, "action": "approve"}))
    assert checked == [HOST, HOST]
    assert read(rt, "persona_growth/scoped", HOST, umo=ROOM)["stances"][0]["persona_id"] == HOST
    assert read(rt, "persona_growth/scoped", "p", umo=ROOM)["stances"][0]["persona_id"] == "p"
    assert not read(rt, "persona_growth/scoped", "p", umo="qq:GroupMessage:42")["stances"]
    assert not read(rt, "persona_growth/scoped", "q", umo=ROOM)["stances"]
    assert [r["id"] for r in read(rt, "persona_growth/overview")["approved_reviews"]] == [rid]


def test_p12_filter_persona_before_limit_for_pending_and_approved(rt):
    def proposal(topic):
        stance = pg.create_stance(rt.store, "p", topic=topic, position="先试试看")
        return pg.propose_stance_update(rt.store, stance_id=stance["stance_id"], new_position="值得多试几次",
                                        reason="多试了几次", evidence_refs=["note:first"])["id"]

    active = proposal("画画")
    rt.extraction_service.approve_review(active)
    pending = proposal("下棋")
    with rt.store.transaction():
        for status in ("approved", "pending"):
            for i in range(55):
                rt.store.enqueue_review(ReviewItem(
                    umo="persona:q", persona_id="q", domain=pg.REVIEW_DOMAIN, kind=pg.REVIEW_KIND, title=f"其他观点{i}",
                    status=status, payload={},
                ))
    overview = read(rt, "persona_growth/overview", "p")
    assert [r["id"] for r in overview["pending_reviews"]] == [pending]
    assert [r["id"] for r in overview["approved_reviews"]] == [active]
    assert len(read(rt, "persona_growth/overview", "q")["pending_reviews"]) == 50
    page = rt.store.list_reviews(domain=pg.REVIEW_DOMAIN, persona_id="q", limit=50, offset=50)
    assert page["total"] == 55 and len(page["items"]) == 5 and all(r["persona_id"] == "q" for r in page["items"])
    result = asyncio.run(rt.handle.panel.dispatch("POST", API + "reviews/action",
                         body={"review_id": pending, "action": "approve"}))
    assert result["status"] == "approved"
    assert not read(rt, "persona_growth/overview", "p")["pending_reviews"]
