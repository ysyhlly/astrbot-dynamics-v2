"""Panel API regressions using the registered routes and real SQLite transactions, entirely in memory."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.models import ChronicleEvent, ChronicleVolume, EvidenceTurn
from dynamics_memory.services.runtime import DynamicsMemoryRuntime

A, B = "one:GroupMessage:42", "two:GroupMessage:42"


@pytest.fixture
def panel():
    runtime = DynamicsMemoryRuntime(Path(":memory:"), hub=DynamicsHub())

    def request(route, **kwargs):
        method = "GET" if "query" in kwargs else "POST"
        return asyncio.run(runtime.handle.panel.dispatch(method, f"{API_PREFIX}/{route}", **kwargs))

    try:
        yield runtime, request
    finally:
        runtime.dispose()


def test_privacy_conflict_does_not_invalidate_either_room(panel):
    rt, request = panel
    repo = rt.chronicle_store
    for room in (A, B):
        rt.store.add_evidence(EvidenceTurn(room, "member", "local example"))
        repo.save_volume(ChronicleVolume(room, 1, "book", 1, 2, "official", "content"))
    event = repo.add_event(ChronicleEvent(A, "activity", "title", "detail"))
    route = "chronicle/privacy"
    target = dict(umo=B, expected_umo=B, expected_revision=0, target_type="member", target_id="member",
                  note="memo", hidden=True)
    for diff in ({"umo": A}, {"expected_umo": A}, {"umo": ""}, {"expected_umo": None}, {"current_umo": A},
                 {"expected_revision": True}, {"expected_revision": 1}, {"expected_revision": -1},
                 {"umo": "one:FriendMessage:42", "expected_umo": "one:FriendMessage:42"},
                 {"target_type": "event", "target_id": str(event.id)}, {"hidden": False}):
        with pytest.raises(ValueError):
            request(route, body=target | diff)
    for room in (A, B):
        assert request(route, query={"umo": room}) == {"umo": room, "privacy_revision": 0, "items": []}
        assert len(repo.list_volumes(room)) == 1
        assert rt.store.list_evidence(umo=room)["total"] == 1
    saved = request(route, body=target)
    assert saved["umo"] == B and saved["privacy_revision"] == 1
    assert request(route, query={"umo": B})["items"][0]["note"] == "memo"
    assert rt.store.list_evidence(umo=B)["total"] == 0 and not repo.list_volumes(B)
    assert B in request("stats", query={})["umos"]  # last visible row was hidden
    assert len(repo.list_volumes(A)) == 1 and rt.store.list_evidence(umo=A)["total"] == 1
    with pytest.raises(ValueError, match="冲突"):
        request(route, body=target | {"hidden": False})
    assert repo.is_hidden(B, "member", "member") and repo.privacy_revision(B) == 1
    reply = request(route, body=target | {"expected_revision": 1, "hidden": False})
    assert not reply["hidden"] and reply["privacy_revision"] == 2
    assert not repo.is_hidden(B, "member", "member")
    legacy = request(route, body={"umo": A, "target_type": "event", "target_id": str(event.id)})
    assert legacy["hidden"] and repo.is_hidden(A, "event", str(event.id))


def create(request, room=A):
    body = dict(umo=room, expected_umo=room, expected_revision=0, category="slang",
                trait_key="local", value={"meaning": "first"})
    return request("traits/create", body=body)["trait"]["id"]


@pytest.mark.parametrize("op", ["update", "rollback", "delete"])
def test_trait_writes_are_bound_to_current_room_and_head(panel, op):
    rt, request = panel
    tid, other = create(request), create(request, B)
    with pytest.raises(ValueError, match="冲突"):
        create(request)
    with pytest.raises(ValueError, match="冲突"):
        request("traits/revisions", query={"trait_id": tid, "umo": B})
    request("traits/update", body={"trait_id": tid, "value": {"meaning": "second"}})
    original = request("traits/revisions", query={"trait_id": tid, "umo": A})
    assert original["trait"]["revision"] == 2 and len(original["revisions"]) == 2
    route = "traits/" + op
    write = dict(trait_id=tid, umo=A, expected_umo=A, expected_revision=2, expected_status="active",
                 value={"meaning": "third"}, target_revision=1)
    for override in ({"umo": B}, {"current_umo": B}, {"expected_umo": B}, {"umo": B, "expected_umo": B},
                     {"expected_revision": 1}, {"expected_revision": 3}, {"expected_status": "hidden"},
                     {"expected_revision": None}, {"expected_umo": ""}, {"expected_revision": 2.0},
                     {"expected_revision": True}, {"trait_id": other}):
        with pytest.raises(ValueError):
            request(route, body=write | override)
    for missing in ("expected_revision", "expected_umo"):
        with pytest.raises(ValueError):
            request(route, body={k: v for k, v in write.items() if k != missing})
    assert original == request("traits/revisions", query={"trait_id": tid})
    assert rt.store.get_trait(other).revision == 1
    result = request(route, body=write)
    if op == "delete":
        assert result["deleted"] and not rt.store.get_trait(tid) and not rt.store.list_trait_revisions(tid)
    else:
        assert result["trait"]["revision"] == 3
        assert result["trait"]["value"] == {"meaning": "third" if op == "update" else "first"}
        assert len(result["revisions"]) == 3
    with pytest.raises(ValueError, match="冲突"):
        request(route, body=write)


def test_trait_guard_rechecks_after_service_read_and_status_changes(panel, monkeypatch):
    rt, request = panel
    tid = create(request)
    repo = rt.store.traits
    update = repo.update_trait

    def concurrent_update(*args, **kwargs):
        update(tid, value={"meaning": "winner"})
        return update(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "update_trait", concurrent_update)
        with pytest.raises(ValueError, match="冲突"):
            request("traits/update", body={"trait_id": tid, "expected_umo": A, "expected_revision": 1,
                                           "value": {"meaning": "loser"}})
    assert repo.get_trait(tid).value == {"meaning": "winner"}
    assert len(repo.list_trait_revisions(tid)) == 2
    update(tid, status="hidden")
    with pytest.raises(ValueError, match="冲突"):
        repo.delete_trait(tid, expected_umo=A, expected_revision=2, expected_status="active")
    assert repo.get_trait(tid).status == "hidden"


def test_only_one_writer_can_consume_a_revision(panel):
    rt, request = panel
    tid = create(request)
    gate = Barrier(2)

    def save(text):
        gate.wait(timeout=5)
        try:
            return rt.store.traits.update_trait(tid, value={"text": text}, expected_umo=A, expected_revision=1)
        except ValueError as exc:
            assert "冲突" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["first writer", "second writer"]))
    assert sum(item is not None for item in results) == 1
    assert [item["revision"] for item in rt.store.list_trait_revisions(tid)] == [2, 1]
    assert request("traits/delete", body={"trait_id": tid})["deleted"]  # legacy client


def propose(rt, room, key):
    evidence = rt.store.add_evidence(EvidenceTurn(room, "speaker", "local sample"))
    other = rt.store.add_evidence(EvidenceTurn(room, "peer", "local sample two"))
    return rt.learning_service.propose_trait(
        umo=room, persona_id="", category="slang", trait_key=key,
        value={"text": "解释"}, evidence_ids=[evidence.id, other.id],
    )["review"]["id"]


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_review_batch_checks_each_scope_audits_results_and_reloads_pending_only(panel, action):
    rt, request = panel
    logs = []

    def audit(body):
        logs.append(body)
        return {"ok": True}

    rt.handle.panel.register_api("test_core", "POST", "/api/dynamics/core/audit", audit)
    first, second = propose(rt, A, "词甲"), propose(rt, B, "词乙")
    body = {"action": action, "review_ids": [first, second], "umo": "",
            "expected_umos": {str(first): A, str(second): B}}
    with pytest.raises(ValueError, match="冲突"):
        request("reviews/batch", body=body | {"umo": B})
    with pytest.raises(ValueError, match="冲突"):
        request("reviews/batch", body=body | {"expected_umos": {str(first): A}})
    assert rt.store.get_review(first).status == rt.store.get_review(second).status == "pending"
    rt.store.set_review_status(second, "rejected")
    result = request("reviews/batch", body=body)
    assert result["succeeded_ids"] == [first] and result["audit_recorded"]
    assert result["succeeded_count"] == result["failed_count"] == 1
    assert result["failed"][0]["umo"] == B and result["failed"][0]["review_id"] == second
    assert result["failed"][0]["error"]
    assert logs[-1]["action"] == "review_batch_" + action and logs[-1]["domain"] == "memory"
    assert logs[-1]["detail"]["failed"] == result["failed"] and logs[-1]["detail"]["succeeded_ids"] == [first]
    assert "解释" not in str(logs) and "local sample" not in str(logs)
    third = propose(rt, B, "词丙")
    result = request("reviews/batch", body={"action": action, "review_ids": [third], "expected_umos": {str(third): A}})
    assert result["failed_count"] == 1 and result["succeeded_count"] == 0
    assert "冲突" in result["failed"][0]["error"] and rt.store.get_review(third).status == "pending"
    query = {"review_ids": f"{first},{second},{third}"}
    assert not request("reviews", query=query | {"umo": A})["items"]
    pending = request("reviews", query=query | {"umo": B})
    assert [row["id"] for row in pending["items"]] == [third]
    assert pending["items"][0]["manual_only"] is False


def test_legacy_batch_without_core_does_not_retry_committed_decisions(panel):
    rt, request = panel
    rid = propose(rt, A, "旧版")
    res = request("reviews/batch", body={"action": "approve", "review_ids": [rid, rid, 999]})
    assert not res["audit_recorded"] and res["succeeded_count"] == res["failed_count"] == 1
    assert rt.store.get_review(rid).status == "approved"
