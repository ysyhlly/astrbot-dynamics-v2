"""M07. Synthetic learning submissions, cross-page ranking, and operator actions."""

import asyncio
import time

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, ReviewItem
from dynamics_memory.store import review_board

ROOM = "qq:GroupMessage:alpha:100"
OTHER = "qq:GroupMessage:beta:100"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def request(rt, route, *, post=False, **params):
    return asyncio.run(rt.handle.panel.dispatch("POST" if post else "GET", API_PREFIX + "/reviews/" + route,
                                                **{"body" if post else "params": params}))


def ev(rt, member="a", text="早上一起吃饭", **kw):
    return rt.store.add_evidence(EvidenceTurn(**dict(dict(umo=ROOM, persona_id="p", sender_id=member, text=text), **kw)))


def propose(rt, *turns, **kw):
    args = dict(umo=ROOM, persona_id="p", category="slang", trait_key="饭点",
                value={"text": "午间招呼"}, evidence_ids=[t.id for t in turns])
    return rt.learning_service.propose_trait(**{**args, **kw})


def test_real_extraction_aggregates_distinct_evidence_and_rechecks_on_approval(rt):
    def extract(turn):
        payload = {"traits": [dict(category="expression_style", trait_key="招呼",
                                   value={"guidance": "短句回应"}, evidence_ids=[turn.id])]}
        return asyncio.run(rt.extraction_service.apply_extraction_payload(ROOM, "p", [turn], payload))
    a, b = ev(rt), ev(rt, "b")
    assert extract(a)["traits_accumulating"] == 1
    assert not extract(a)["traits_queued"]
    rt.store.close()
    rt.store.init()
    assert request(rt, "signals", umo=ROOM)["waiting"] == 1
    assert extract(b)["traits_queued"] == 1
    page = request(rt, "signals", umo=ROOM)
    assert page["waiting"] == 0 and page["incoming"] == 2 and page["submitted"] == 1
    review, = rt.store.list_reviews(ROOM)["items"]
    assert review["evidence_ids"] == [a.id, b.id] and review["payload"]["value"]["statistics"]["members"] == 2
    assert not rt.store.list_traits(ROOM)
    rt.chronicle_store.hide_target(ROOM, "member", "a")
    with pytest.raises(ValueError):
        rt.extraction_service.approve_review(review["id"])
    assert rt.store.get_review(review["id"]).status == "pending"
    rt.chronicle_store.unhide_target(ROOM, "member", "a")
    rt.extraction_service.reject_review(review["id"])
    assert not extract(b)["traits_queued"] and not rt.store.list_traits(ROOM)
    assert rt.store.get_review(review["id"]).status == "rejected"


def test_scope_hidden_source_and_manual_submit(rt):
    a = ev(rt)
    with pytest.raises(ValueError):
        propose(rt, a, member_id="a")
    for refs in ([True], ["1"], [a.id, 999], [a.id, ev(rt, umo=OTHER).id], [a.id, ev(rt, persona_id="q").id]):
        with pytest.raises(ValueError):
            propose(rt, evidence_ids=refs)
    first = propose(rt, a, auto_approve=True)
    assert first["status"] == "accumulating"
    assert propose(rt, ev(rt, umo=OTHER), umo=OTHER)["status"] == "accumulating"
    assert propose(rt, ev(rt, persona_id="q"), persona_id="q")["status"] == "accumulating"
    assert not rt.store.list_traits(ROOM) and not rt.store.list_reviews(ROOM)["items"]
    page = request(rt, "signals", umo=ROOM, persona_id="p")
    assert page["waiting"] == 1 and "午间招呼" not in str(page) and "吃饭" not in str(page)
    body = dict(umo=ROOM, persona_id="p", confirm=True, signal_id=first["signal_id"])
    for patch in ({"umo": OTHER}, {"persona_id": "q"}, {"confirm": 1}, {"signal_id": True}):
        with pytest.raises(ValueError):
            request(rt, "signals/submit", post=True, **{**body, **patch})
    rt.chronicle_store.hide_target(ROOM, "member", "a")
    with pytest.raises(ValueError):
        request(rt, "signals/submit", post=True, **body)
    assert propose(rt, ev(rt, "b"))["status"] == "accumulating"
    rt.chronicle_store.unhide_target(ROOM, "member", "a")
    rid = request(rt, "signals/submit", post=True, **body)["review_id"]
    assert rt.store.get_review(rid).status == "pending"
    assert review_board.manual_only(rt.store, rt.store.get_review(rid))
    with pytest.raises(ValueError):
        request(rt, "signals/submit", post=True, **body)


def test_corrections_conflicts_and_profiles_remain_individual(rt):
    original = ev(rt)
    correction = ev(rt, "b", "不对，那个意思是更早的招呼")
    assert propose(rt, original)["status"] == "accumulating"
    assert propose(rt, correction, value={"text": "清晨招呼"})["queued"] == 2
    assert propose(rt, correction, trait_key="新词")["status"] == "pending_review"
    for _ in range(2):
        propose(rt, original, member_id="a", category="preference")
    page = request(rt, "board", umo=ROOM, order="priority")
    assert page["individual"] == page["total"] == len(page["groups"]) == 5
    assert not page["daily"] and all(g["manual"] and not g["eligible"] for g in page["groups"])
    ids = [g["ids"][0] for g in page["groups"]]
    assert request(rt, "batch", post=True, action="approve", review_ids=ids)["failed_count"] == 5
    assert not rt.store.list_traits(ROOM)


def test_global_daily_and_priority_window_boundaries(rt):
    a, b, c = ev(rt), ev(rt, "b"), ev(rt, "c")

    def queue(key, value="普通", ids=None, persona="p"):
        return rt.store.enqueue_review(ReviewItem(
            umo=ROOM, domain="learning", kind="learning_trait", persona_id=persona,
            title="内部标题", payload=dict(trait_key=key, value={"text": value}, category="slang"),
            evidence_ids=ids or [a.id], created_at=time.time()-6*86400,
        )).id
    strong = queue("很多证据", ids=[a.id, b.id, c.id])
    left = queue("同名")
    for n in range(246):
        queue(f"弱项{n}")
    right = queue("同名", "相反含义")
    queue("其他人设", ids=[a.id], persona="q")
    seen = set()
    cursor = 0
    while True:
        page = request(rt, "board", umo=ROOM, order="priority", cursor=cursor, persona_id="p")
        assert page["total"] == 249 and page["oldest_days"] == 6
        assert page["daily"][0] == strong and page["individual"] == 2
        assert "内部标题" not in str(page) and "普通" not in str(page)
        ids = [i for g in page["groups"] for i in g["ids"]]
        if not cursor:
            assert set(ids[:2]) == {left, right} and ids[2] == strong
        assert len(ids) <= 120 and not seen.intersection(ids)
        seen.update(ids)
        cursor = page["cursor"]
        if not cursor:
            break
    assert len(seen) == 249
    assert request(rt, "board", umo=ROOM)["daily"][0] == strong
    assert not request(rt, "board", umo=OTHER, order="priority")["daily"]
    rt.chronicle_store.hide_target(ROOM, "member", "c")
    assert strong not in request(rt, "board", umo=ROOM, order="priority")["daily"]


def test_eleven_room_week_replay(rt):
    # Ground truth consists of two matching utterances, one singleton and one
    # explicit correction per day. No attribution to real moderation time.
    for group in range(11):
        room = f"test:GroupMessage:week:{group}"
        expected = set()
        for day in range(7):
            a, b, once, correction = [ev(rt, member, text, umo=room, timestamp=time.time()-(6-day)*86400)
                for member, text in [("a", "回家吃饭"), ("b", "下班吃饭"), ("b", "吃饭啦"), ("b", "纠正一下")]]
            for turn, key in [(a, "共同"), (b, "共同"), (once, "一次"), (correction, "订正")]:
                propose(rt, turn, umo=room, trait_key=key+str(day))
            expected.update({(a.id, b.id), (correction.id,)})
        page = request(rt, "signals", umo=room)
        assert (page["incoming"], page["submitted"], page["waiting"]) == (28, 14, 7)
        assert {tuple(r["evidence_ids"]) for r in rt.store.list_reviews(room)["items"]} == expected
        assert not rt.store.list_traits(room)
