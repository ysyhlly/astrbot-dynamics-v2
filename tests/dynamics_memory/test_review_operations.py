"""Exercise the actual SQLite, background scheduler and panel router."""

import asyncio
import json
import time

import pytest

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, ReviewItem, UtteranceFeedback
from dynamics_memory.services.runtime_bg import find_ready_feedback_target
from dynamics_memory.store import review_board

U = "qq:GroupMessage:510"
V = "qq:GroupMessage:511"


@pytest.fixture
def plugin(tmp_path):
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    p = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    p.config.update(feedback_distill_min_cases=2, feedback_eval_provider_id="localhost/gemma-4-12b-it-qat")
    def request(path, **args):
        method = "POST" if "body" in args else "GET"
        return asyncio.run(core.web_host.dispatch_http(method, "/api/dynamics/memory/" + path, **args))
    try:
        yield p, request
    finally:
        p.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def seed(p, n):
    return [p.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=U, persona_id="p", target_member_id="u", trigger_text="secret", reply_text="可以",
        window_status="evaluated", signal_type="explicit_positive", verdict="positive",
        confidence=.9, reward=.6)) for _ in range(n)]


def distill(p):
    return asyncio.run(p.runtime.feedback_distill.distill_lessons(U))


def test_provider_unavailable_is_not_bad_model_output(plugin, caplog):
    p, _ = plugin
    seed(p, 2)

    async def chat(*args, **kwargs):
        raise ValueError("Missing local provider or unexpected proxy: secret")

    p.handle.hub.llm.bind_chat(chat)
    result = distill(p)
    assert result["error"] == "provider" and result["distilled_cases"] == 0
    assert p.store.fetchone("SELECT count(*) AS n FROM feedback_retry WHERE code='provider'")["n"] == 2
    assert "secret" not in str(result) and "secret" not in caplog.text


def test_quarantine_restart_fresh_evidence_and_release(plugin):
    p, request = plugin
    old = seed(p, 2)
    calls = []

    async def chat(prompt, **kwargs):
        calls.append(json.loads(prompt)["cases"])
        if len(calls) <= 4:
            raise ValueError("Local JSON output truncated: secret")
        return '{"group_lessons":[],"persona_global_lessons":[]}'

    p.handle.hub.llm.bind_chat(chat)
    for count, wait in enumerate([300, 600, 1200, 0], 1):
        result = distill(p)
        assert result["attempts"] == count and result["error"] == "truncated"
        assert result["distilled_cases"] == 0 and "secret" not in str(result)
        p.store.close()
        p.store.init()
        code, data = request("feedback/retries", query={"umo": U})
        assert code == 200 and "secret" not in str(data)
        row = data["items"][0]
        assert row["size"] == 2 and row["attempts"] == count
        assert (row["retry_at"] - row["failed_at"] if wait else row["retry_at"]) == wait
        assert not find_ready_feedback_target(p.runtime, U, "", time.time())[0]
        assert not distill(p)["distilled_cases"] and len(calls) == count
        p.store.execute("UPDATE feedback_retry SET retry_at=0")
    assert result["quarantined"]
    fresh = seed(p, 1)
    assert not distill(p)["distilled_cases"] and len(calls) == 4
    fresh += seed(p, 1)
    assert find_ready_feedback_target(p.runtime, U, "", time.time())[0] == U
    assert distill(p)["distilled_cases"] == 2
    assert {c["id"] for c in calls[-1]} == {c.id for c in fresh}
    assert all(not p.store.feedback.get_feedback(c.id).distilled for c in old)
    body = {"umo": V, "batch": row["batch"], "confirm": True}
    assert request("feedback/resume", body=body)[0] == 400
    assert request("feedback/resume", body=dict(body, umo=U))[1]["released"] == 2
    assert distill(p)["distilled_cases"] == 2


@pytest.mark.parametrize("minimum,expected", [(2, 6), (10, 10), (12, 12)])
def test_shrink_respects_minimum(plugin, minimum, expected):
    p, _ = plugin
    p.config["feedback_distill_min_cases"] = minimum
    seed(p, 12)
    calls = []

    async def chat(prompt, **kwargs):
        calls.append(len(json.loads(prompt)["cases"]))
        if len(calls) == 1:
            return '{"group_lessons":['
        assert "两数组合计最多一条" in kwargs["system"]
        return '{"group_lessons":[],"persona_global_lessons":[]}'

    p.handle.hub.llm.bind_chat(chat)
    assert distill(p)["skipped_reason"] == "llm_error"
    p.store.execute("UPDATE feedback_retry SET retry_at=0")
    assert distill(p)["distilled_cases"] == expected
    assert calls == [12, expected]
    assert len(p.store.feedback.list_undistilled_cases(U)) == 12 - expected


def evidence(s, umo=U):
    return s.add_evidence(EvidenceTurn(umo=umo, sender_id="member", sender_name="Alice", text="raw-secret")).id


def propose(s, ids, key="Alpha Beta", persona="p", umo=U, value="一", age=32, **extra):
    return s.enqueue_review(ReviewItem(
        umo=umo, persona_id=persona, domain="learning", kind="learning_trait", title="原始标题",
        payload=dict(category="slang", trait_key=key, value={"text": value}, **extra),
        evidence_ids=ids, created_at=time.time() - age * 86400)).id


def test_board_scoped_dedup_rank_and_page(plugin):
    p, request = plugin
    s = p.store
    a, b = evidence(s), evidence(s)
    first = propose(s, [a])
    second = propose(s, [a, b], key="alpha_beta")
    other = propose(s, [b], persona="other")
    propose(s, [evidence(s, V)], umo=V)
    code, data = request("reviews/board", query={"umo": U})
    assert code == 200 and len(data["groups"]) == 2
    assert data["groups"][0]["ids"] == [second, first] and data["groups"][0]["evidence"] == 2
    assert data["daily"] == [second, other]
    assert all(x not in str(data) for x in ("Alice", "raw-secret", "原始标题", "alpha", "other", "payload"))
    assert request("reviews/board", query={})[0] == 400
    for i in range(120):
        propose(s, [a], key=str(i))
    page = review_board.board(s, {"umo": U})
    assert sum(len(g["ids"]) for g in page["groups"]) == 120
    assert page["groups"][0] == data["groups"][0] and page["daily"][0] == second
    rest = review_board.board(s, {"umo": U, "cursor": page["cursor"]})
    assert sum(len(g["ids"]) for g in rest["groups"]) == 3
    assert not set(i for g in page["groups"] for i in g["ids"]) & {i for g in rest["groups"] for i in g["ids"]}
    newest = review_board.board(s, {"umo": U, "order": "newest"})
    assert review_board.board(s, {"umo": U, "cursor": newest["cursor"], "order": "newest"})["groups"] == data["groups"]


def test_archive_confirmation_scope_staleness_restore_and_manual(plugin):
    p, request = plugin
    s = p.store
    a = evidence(s)
    good = propose(s, [a])
    bad = [propose(s, [a], key="private", member_id="person"), propose(s, [a], key="x", value="隐私"),
           propose(s, [a], key="same"), propose(s, [a], key="same", value="二"),
           propose(s, [evidence(s, V)], key="foreign")]
    body = {"action": "archive", "umo": U, "ids": [good]}

    def post(**kw):
        return request("reviews/change", body={**body, **kw})

    assert request("reviews/batch", body={"review_ids": bad, "action": "reject"})[1]["failed_count"] == len(bad)
    for rid in [*bad, propose(s, [a], key="young", age=1)]:
        assert post(ids=[rid])[0] == 400
    assert post(confirm=True)[0] == 400 and post(umo=V)[0] == 400
    token = post()[1]["token"]
    assert s.get_review(good).status == "pending"
    s.execute("UPDATE evidence SET hidden=1 WHERE id=?", (a,))
    assert post(token=token, confirm=True)[0] == 400
    s.execute("UPDATE evidence SET hidden=0 WHERE id=?", (a,))
    s.execute("UPDATE review_queue SET title='changed' WHERE id=?", (good,))
    assert post(token=token, confirm=True)[0] == 400
    token = post()[1]["token"]
    assert post(token=token, confirm=True)[1]["changed"] == 1
    assert s.get_review(good).status == "archived" and post(token=token, confirm=True)[0] == 400
    token = post(action="restore")[1]["token"]
    assert s.get_review(good).status == "archived"
    assert post(action="restore", token=token, confirm=True)[1]["changed"] == 1
    assert s.get_review(good).status == "pending" and s.get_review(good).title == "changed"

def test_backlog_window_and_duplicate_conflict(plugin, monkeypatch):
    p, request = plugin
    s = p.store
    a = evidence(s)
    first = propose(s, [a])
    s.execute("""WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<9925)
        INSERT INTO review_queue(umo,persona_id,domain,kind,title,payload_json,evidence_ids_json,created_at,updated_at)
        SELECT umo,persona_id,domain,kind,title,payload_json,evidence_ids_json,created_at,updated_at
        FROM review_queue,n WHERE id=?""", (first,))
    decoded = []
    orig = s._row_to_review

    def decode(r):
        decoded.append(r["id"])
        return orig(r)

    monkeypatch.setattr(s, "_row_to_review", decode)
    code, page = request("reviews/board", query={"umo": U})
    assert code == 200 and len(decoded) == 120 and page["cursor"] > 0
    assert len(page["groups"]) == 1 and len(page["groups"][0]["eligible"]) == 120
    assert page["groups"][0]["evidence"] == 1
    propose(s, [a], value="另一种解释")
    assert review_board.manual_only(s, s.get_review(first))
    assert request("reviews", query={"umo": V, "review_id": first})[1]["total"] == 0
    s.execute("UPDATE evidence SET hidden=1 WHERE id=?", (a,))
    assert request("reviews", query={"umo": U, "review_id": first})[0] == 400


def test_compact_reply_and_invalid_tail_never_acknowledged(plugin):
    p, _ = plugin
    cases = seed(p, 2)
    result = {"group_lessons": [{"lesson_key": "test", "kind": "do", "situation": "困倦",
               "guidance": "字" * 17, "source_feedback_ids": [cases[0].id]}], "persona_global_lessons": []}
    replies = iter([json.dumps(result) + '{"oops":', json.dumps(result)])

    async def chat(*args, **kwargs):
        return next(replies)

    p.handle.hub.llm.bind_chat(chat)
    assert distill(p)["attempts"] == 1
    p.store.execute("UPDATE feedback_retry SET retry_at=0")
    assert distill(p)["attempts"] == 2
    assert len(p.store.feedback.list_undistilled_cases(U)) == 2
