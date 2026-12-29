"""Use real proposals and the panel routes, including their transactional recheck."""

import asyncio

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn

ROOM = "qq:GroupMessage:12345678"
AUTHOR = "123456789"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def propose(rt, target, *, text="周六开读书会", **fields):
    turn = rt.store.add_evidence(EvidenceTurn(ROOM, AUTHOR, text, persona_id="p", timestamp=1789101234.567))
    if target == "event":
        submit = rt.chronicle_service.submit_event
        raw = {"title": "读书会", "detail": "周六下午一起读书"}
    else:
        submit = rt.chronicle_service.submit_culture
        raw = {"name": "翻页日", "meaning": "周末读书会"}
    result = submit(ROOM, {**raw, **fields, "evidence_ids": [turn.id]}, [turn])
    return rt.store.get_review(result["review"]["id"])


def manual_flags(rt):
    page = asyncio.run(rt.handle.panel.dispatch("GET", API_PREFIX + "/reviews", params={"umo": ROOM}))
    return {row["id"]: row["manual_only"] for row in page["items"]}


def batch(rt, action, *items):
    body = {"umo": ROOM, "action": action, "review_ids": [item.id for item in items]}
    return asyncio.run(rt.handle.panel.dispatch("POST", API_PREFIX + "/reviews/batch", body=body))


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_batch_structured_identifiers_and_timestamps_are_not_risk_text(rt, action):
    event = propose(rt, "event")
    culture = propose(rt, "culture")
    risky = propose(rt, "event", detail="联系方式 12345678")
    assert manual_flags(rt) == {event.id: False, culture.id: False, risky.id: True}
    result = batch(rt, action, event, risky, culture)
    assert result["succeeded_ids"] == [event.id, culture.id]
    assert [row["review_id"] for row in result["failed"]] == [risky.id]
    assert rt.store.get_review(risky.id).status == "pending"
    repo = rt.chronicle_store
    assert repo.get_event(int(event.target_id)).status == ("admitted" if action == "approve" else "rejected")
    assert repo.get_culture(int(culture.target_id)).status == ("approved" if action == "approve" else "rejected")


@pytest.mark.parametrize(("kind", "fields"), [
    ("event", {"risk": True}), ("event", {"positive": False}), ("event", {"kind": "dispute"}),
    ("event", {"kind": "discipline"}), ("event", {"participants": [{"uid": "other"}]}),
    ("event", {"text": "发在私聊里了"}), ("event", {"detail": "关注 https://example.org"}),
    ("culture", {"risk": True}), ("culture", {"kind": "nickname"}), ("culture", {"origin": {}}),
    ("culture", {"subjects": [AUTHOR]}), ("culture", {"timeline": [{"note": "起源"}]}),
    ("culture", {"usage": "@群友"}), ("culture", {"aliases": ["１２３４５６７８"]}),
])
def test_risk_and_personal_attribution_need_individual_review(rt, kind, fields):
    item = propose(rt, kind, **fields)
    assert manual_flags(rt)[item.id]
    for action in ("approve", "reject"):
        assert batch(rt, action, item)["failed_count"] == 1
    assert rt.store.get_review(item.id).status == "pending"


@pytest.mark.parametrize("kind", ["event", "culture"])
@pytest.mark.parametrize("change", ["target", "hidden", "source", "withdrawn", "quoted", "excluded", "version",
                                    "persona", "missing", "digest", "scope"])
def test_recheck_current_target_and_evidence_after_listing(rt, kind, change):
    item = propose(rt, kind)
    assert not manual_flags(rt)[item.id]
    store, repo = rt.store, rt.chronicle_store
    eid = item.evidence_ids[0]
    if change == "target":
        repo.hide_target(ROOM, kind, item.target_id)
    elif change == "hidden":
        repo.hide_target(ROOM, "member", AUTHOR)
    elif change == "source":
        store.update_evidence(eid, text="时间改到周日")
    elif change == "withdrawn":
        store.execute("UPDATE evidence SET metadata_json=? WHERE id=?", ('{"recalled":true}', eid))
    elif change == "quoted":
        store.execute("UPDATE evidence SET metadata_json=? WHERE id=?", ('{"quoted_author_id":"other"}', eid))
        repo.hide_target(ROOM, "member", "other")
    elif change == "excluded":
        store.execute("INSERT INTO chronicle_exclusions VALUES(?,?)", (ROOM, AUTHOR))
    elif change == "persona":
        store.execute("UPDATE review_queue SET persona_id='other' WHERE id=?", (item.id,))
    elif change == "scope":
        store.execute("UPDATE evidence SET umo='qq:GroupMessage:98765432' WHERE id=?", (eid,))
    elif change == "missing":
        store.delete_evidence(eid)
    elif change == "digest":
        if kind == "event":
            store.execute("UPDATE chronicle_events SET source_digest=NULL WHERE id=?", (item.target_id,))
        else:
            store.execute("UPDATE review_queue SET before_json=json_remove(before_json,'$.source_digest') WHERE id=?",
                          (item.id,))
    elif kind == "event":
        repo.update_event(int(item.target_id), title="临时改动")
    else:
        repo.update_culture(int(item.target_id), meaning="临时改动")
    assert manual_flags(rt)[item.id]
    for action in ("approve", "reject"):
        assert batch(rt, action, item)["failed_count"] == 1
    assert store.get_review(item.id).status == "pending"


def test_competing_culture_versions_and_legacy_candidates_remain_individual(rt):
    first = propose(rt, "culture")
    second = propose(rt, "culture", meaning="不同释义")
    assert manual_flags(rt) == {first.id: True, second.id: True}
    assert batch(rt, "approve", first, second)["failed_count"] == 2
    rt.chronicle_service.reject_review(second)
    assert not manual_flags(rt)[first.id]
    rt.store.execute("UPDATE review_queue SET before_json='{}' WHERE id=?", (first.id,))
    assert manual_flags(rt)[first.id]
    assert batch(rt, "approve", first)["failed_count"] == 1


def test_quarantined_or_revised_entry_cannot_be_batch_published(rt):
    entry = propose(rt, "culture")
    rt.store.execute("INSERT INTO chronicle_culture_guard(culture_id,quarantined) VALUES(?,1)", (entry.target_id,))
    assert manual_flags(rt)[entry.id]
    assert batch(rt, "approve", entry)["failed_count"] == 1
    rt.store.execute("UPDATE chronicle_culture_guard SET quarantined=0 WHERE culture_id=?", (entry.target_id,))
    rt.chronicle_service.apply_review(entry)
    revision = propose(rt, "culture", meaning="增补周中读书会")
    assert manual_flags(rt)[revision.id]
    assert batch(rt, "approve", revision)["failed_count"] == 1
    assert rt.chronicle_store.get_culture(int(entry.target_id)).meaning == "周末读书会"
