"""Graph review is opt-in, group-scoped, local and independent of reply labels."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.models import CoreConfig, RoutingResult
from chat_dynamics.sdk import register_extension, reset_hub
from chat_dynamics.services.decision_replay import get_decision_snapshot_detail, run_turn_replay
from chat_dynamics.services.graph_review import export_reviews, overview, read_review, save_review
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore

ROOM = "qq:GroupMessage:room-secret"
ALT = "qq:GroupMessage:other-secret"
PATH = "/api/dynamics/core/graph-review/"


@pytest.fixture
def db(tmp_path):
    store = CoreSessionStore(tmp_path / "test.db", max_snapshot_rows=50)
    store.init()
    try:
        yield store
    finally:
        store.close()


def record(db, umo=ROOM, *, legacy=False):
    r = RoutingResult(
        topic_id="topic-secret",
        topic_confidence=0.86,
        addressee_ids=("member-secret",),
        addressee_confidence=0.77,
        reason="route-secret",
        ongoing_bot_thread=True,
        bot_is_addressee=True,
    )
    graph = {
        "version": 1,
        "stage": "accepted",
        "source": "rerank",
        "quote": "platform",
        "persona_id": "persona-secret",
        "candidates": ["old-secret", "topic-secret"],
        "first": 0.86,
        "second": 0.02,
        "state": {"speaker_focus": "member-secret"},
    }
    return db.record_decision_snapshot(
        umo=umo,
        msg_id="message-secret",
        user_id="member-secret",
        sender_name="name-secret",
        trigger_text="trigger-secret",
        reply_to_id="quote-secret",
        reply_to_text="said-secret",
        history_window=[{"id": "h-secret", "topic_id": "history-secret", "timestamp": 12.0, "text": "payload-secret"}],
        decision_json={"should_reply": True, **({} if legacy else {"routing": r.to_dict(), "graph": graph})},
        action="reply",
    )


def body(did, **extra):
    return {
        "decision_id": did,
        "umo": ROOM,
        "topic": "wrong",
        "recipient": "other",
        "expected_ref": "old-secret",
        "revision": 0,
        **extra,
    }


def test_legacy_migration_and_rotation_keep_human_samples(db):
    old = record(db, legacy=True)
    db.execute("DROP TABLE graph_reviews")
    db.execute("UPDATE _sdk_schema_meta SET value='5' WHERE key='schema_version'")
    db.close()
    db.init()
    assert db.fetchone("SELECT value FROM _sdk_schema_meta WHERE key='schema_version'")["value"] == "6"
    assert db.get_decision_snapshot(old)["decision_json"] == {"should_reply": True}
    with pytest.raises(ValueError):
        save_review(db, body(old))
    did = record(db)
    assert not export_reviews(db, ROOM)["items"]
    save_review(db, body(did))
    for _ in range(52):
        record(db, ALT)
    assert db.get_decision_snapshot(did) is None
    assert export_reviews(db, ROOM)["total"] == 1 and not export_reviews(db, ALT)["items"]
    with pytest.raises(ValueError):
        save_review(db, body(did, revision=1))
    db.delete_session(ROOM)
    assert not export_reviews(db, ROOM)["items"]
    assert db.fetchone("PRAGMA quick_check")["quick_check"] == "ok"


def test_undo_and_recreate_do_not_resurrect_an_old_revision(db):
    did = record(db)
    r = save_review(db, body(did))
    assert r["review"]["revision"] == 1
    clear = save_review(db, {"umo": ROOM, "decision_id": did, "revision": 1, "clear": True})
    assert clear["review"] is None and clear["revision"] == 2
    current = get_decision_snapshot_detail(SimpleNamespace(store=db), did)["snapshot"]
    assert current["graph_review"] is None and current["graph_review_revision"] == 2
    assert not overview(db, ROOM)["reviewed"] and not export_reviews(db, ROOM)["total"]
    for rev in (0, 1):
        with pytest.raises(ValueError):
            save_review(db, body(did, revision=rev))
    recreated = save_review(db, body(did, revision=2))
    assert recreated["review"]["revision"] == 3
    with pytest.raises(ValueError):
        save_review(db, body(did, revision=1))


def test_review_atomic_across_independent_connections(db):
    did = record(db)
    other = CoreSessionStore(db.db_path)
    other.init()
    start = threading.Barrier(2)

    def submit(conn):
        start.wait(timeout=5)
        try:
            return bool(save_review(conn, body(did))["ok"])
        except ValueError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(submit, (db, other))) == [False, True]
        assert overview(other, ROOM) == {"reviewed": 1, "uncertain": 0}
    finally:
        other.close()


def test_raw_content_never_exported_even_from_malformed_features(db):
    did = record(db)
    save_review(db, body(did))
    a = export_reviews(db, ROOM)
    assert a["total"] == 1 and a["source"] == "human" and "secret" not in json.dumps(a)
    f = a["items"][0]["features"]
    assert f["predicted_index"] == 1 and f["expected_index"] == 0 and not f["same_as_choice"]
    assert f["first"] == 0.86 and f["quote"] == "platform" and f["ongoing"]
    db.execute(
        "UPDATE graph_reviews SET features_json=? WHERE decision_id=?",
        (
            json.dumps(
                {
                    "version": 1,
                    "stage": "secret",
                    "action": "secret",
                    "topic_score": "secret",
                    "explicit_mention": "secret",
                    "candidate_count": 123456789,
                    "text": "secret",
                    "first": 10**330,
                    "second": float("nan"),
                }
            ),
            did,
        ),
    )
    out = export_reviews(db, ROOM)
    assert "secret" not in json.dumps(out) and "123456789" not in json.dumps(out)
    assert out["items"][0]["features"]["first"] is None


@pytest.mark.parametrize(
    "scope",
    [
        "qq:FriendMessage:mock",
        "qq:PrivateMessage:mock",
        "qq:Private:mock",
        "private:group:mock",
        "qq:FriendMessage:group:mock",
        "qq:GroupMessage:",
        "unknown",
    ],
)
def test_private_or_unprovable_scope_is_ineligible(db, scope):
    did = record(db, scope)
    with pytest.raises(ValueError):
        save_review(db, body(did, umo=scope))
    assert read_review(db, db.get_decision_snapshot(did)) is None


@pytest.mark.parametrize(
    "change",
    [
        {"umo": ALT},
        {"revision": False},
        {"decision_id": True},
        {"recipient": "unknown"},
        {"raw": "secret"},
        {"expected_ref": "not-in-window"},
        {"expected_ref": "topic-secret"},
        {"topic": "correct"},
        {"topic": "invalid"},
        {"clear": "true"},
        {"decision_id": 10**80},
    ],
)
def test_reject_invalid_review(db, change):
    did = record(db)
    with pytest.raises(ValueError):
        save_review(db, {**body(did), **change})
    assert overview(db, ROOM)["reviewed"] == 0


def test_pending_and_confident_annotated_separately(db):
    did = record(db)
    db.update_decision_snapshot_action(
        did, action="ignore", decision_json={"action": "ignore", "graph": {}, "routing": {}}
    )
    snap = db.get_decision_snapshot(did)
    assert snap["decision_json"]["routing"]["ongoing_bot_thread"]
    assert snap["decision_json"]["graph"]["version"] == 1
    save_review(db, body(did, recipient="uncertain"))
    assert overview(db, ROOM) == {"reviewed": 1, "uncertain": 1}
    assert not export_reviews(db, ROOM)["items"]
    save_review(db, body(did, revision=1, expected_ref="history-secret"))
    data = export_reviews(db, ROOM)
    assert data["total"] == 1 and data["items"][0]["features"]["gold_in_candidates"] is False
    assert not db.get_decision_snapshot(did)["label"]


def test_review_api_and_counterfactual_replay(db):
    async def run():
        hub = reset_hub()
        handle = register_extension("chat_dynamics", "2.0.0", official=True)
        s = CoreDialogueScheduler(handle=handle, config=CoreConfig(takeover_all=True), store=db)
        web = CoreWebHost(handle=handle, scheduler=s, store=db)
        did = record(db)
        try:
            status, ok = await web.dispatch_http("POST", PATH + "label", body=body(did))
            assert status == 200 and ok["review"]["topic"] == "wrong"
            assert (await web.dispatch_http("POST", PATH + "label", body=body(did)))[0] == 400
            for name in ("stats", "export"):
                assert (await web.dispatch_http("GET", PATH + name))[0] == 400
                assert (await web.dispatch_http("GET", PATH + name, query={"umo": "qq:FriendMessage:x"}))[0] == 400
                code, res = await web.dispatch_http("GET", PATH + name, query={"umo": ROOM})
                assert code == 200 and "secret" not in json.dumps(res)
            data = await run_turn_replay(s, {"decision_id": did, "override_explicit_mention": True})
            assert data["historical_routing"] and data["current"]["routing"]["topic_id"] == "topic-secret"
            assert not data["current"]["routing"]["explicit_mention"] and data["draft"]["routing"]["explicit_mention"]
            assert not data["draft"]["routing"]["ongoing_bot_thread"]
            with pytest.raises(ValueError):
                await run_turn_replay(s, {"decision_id": did, "umo": ALT})
            old = record(db, legacy=True)
            assert not (await run_turn_replay(s, {"decision_id": old}))["historical_routing"]
        finally:
            await s.close()
            handle.dispose()
            await hub.llm.shutdown()
            await hub.io.shutdown()

    asyncio.run(run())
