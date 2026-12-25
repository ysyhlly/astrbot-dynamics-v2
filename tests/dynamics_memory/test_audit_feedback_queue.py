"""M11/M12/M15. Drive the real feedback scheduler with an in-process job queue."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, IdleTickEvent
from chat_dynamics.services.local_feedback_schema import feedback_format
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import UtteranceFeedback
from dynamics_memory.services.runtime_bg import find_ready_feedback_target, schedule_feedback_cycle

ROOM = "qq:GroupMessage:812"
PERSONA = "anan"


@pytest.fixture
def app(tmp_path, monkeypatch):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    jobs, calls = [], []

    def enqueue(factory, **kwargs):
        jobs.append(factory)
        return True

    async def respond(prompt, **kwargs):
        data = json.loads(prompt)
        calls.append(data)
        if "items" in data:
            return json.dumps({"evaluations": [
                {"feedback_id": row["feedback_id"], "verdict": "neutral", "signal_type": "natural_closure"}
                for row in data["items"]
            ]})
        return '{"group_lessons":[],"persona_global_lessons":[]}'

    async def drive(umo=ROOM, persona=PERSONA):
        now = time.time()
        submitted = await schedule_feedback_cycle(
            plugin.runtime, IdleTickEvent(umo=umo, persona_id=persona, now=now, idle_seconds=500), now,
        )
        assert len(jobs) == int(submitted)
        if submitted:
            await jobs.pop()()
        return submitted

    monkeypatch.setattr(hub.llm, "submit_background", enqueue)
    hub.llm.bind_chat(respond)
    try:
        yield SimpleNamespace(rt=plugin.runtime, hub=hub, db=plugin.store, fb=plugin.store.feedback,
                              calls=calls, drive=drive)
    finally:
        plugin.dispose()


def seed(app, **changes):
    values = dict(umo=ROOM, persona_id=PERSONA, reply_text="好", replied_at=time.time() - 600)
    return app.fb.create_pending_utterance(UtteranceFeedback(**{**values, **changes}))


def evaluated(app, **changes):
    return seed(app, **{**dict(window_status="evaluated", verdict="positive", signal_type="explicit_positive",
                              confidence=.9), **changes})


def reload_db(app):
    app.db.close()
    app.db.init()


def test_hidden_head_skipped_on_repeated_idle_cycles_and_reload(app):
    hidden = [seed(app, target_member_id="gone") for _ in range(15)]
    valid = seed(app, target_member_id="ok")
    app.rt.chronicle_store.hide_target(ROOM, "member", "gone")
    reload_db(app)
    assert asyncio.run(app.drive())
    assert [[row["feedback_id"] for row in call["items"]] for call in app.calls] == [[valid.id]]
    reload_db(app)
    assert not asyncio.run(app.drive())
    assert app.fb.get_feedback(valid.id).window_status == "evaluated"
    assert all(app.fb.get_feedback(f.id).window_status == "pending" for f in hidden)
    app.rt.chronicle_store.unhide_target(ROOM, "member", "gone")
    assert asyncio.run(app.drive())
    assert len(app.calls[-1]["items"]) == 5


def test_skip_multiple_pages_of_invalid_sources_other_personae_and_blocked_rooms(app):
    ts = time.time() - 700
    blocked = "qq:GroupMessage:900"
    app.rt.config["access_control_disabled_ids"] = [blocked]
    with app.db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for _ in range(55):
            seed(app, umo=blocked, replied_at=ts)
            seed(app, persona_id="other", replied_at=ts, evidence_ids=[87654])
            seed(app, injected_case_ids=[87654], replied_at=ts)
        seed(app, status="disabled", replied_at=ts)
        seed(app, human_verified=True, human_verdict="negative", replied_at=ts)
        good = seed(app, replied_at=ts)
    assert asyncio.run(app.drive("", ""))
    assert len(app.calls) == 1 and [r["feedback_id"] for r in app.calls[0]["items"]] == [good.id]
    assert not asyncio.run(app.drive("", ""))
    other = seed(app, persona_id="other")
    assert not asyncio.run(app.drive())
    assert asyncio.run(app.drive(ROOM, "other"))
    assert app.fb.get_feedback(other.id).window_status == "evaluated"


def test_rewrite_alone_preserves_review_and_finishes_once(app):
    case = seed(app)
    asyncio.run(app.hub.panel.dispatch("POST", f"{API_PREFIX}/feedback/cases/override",
                                       body={"feedback_id": case.id, "human_verdict": "",
                                             "human_rewrite": "一起去看看吧", "human_note": "示范已确认"}))
    reload_db(app)
    assert asyncio.run(app.drive())
    assert not asyncio.run(app.drive())
    assert len(app.calls) == 1
    saved = app.fb.get_feedback(case.id)
    assert saved.window_status == "evaluated" and saved.verdict == "neutral"
    assert saved.human_verified and not saved.human_verdict
    assert saved.effective_rewrite == "一起去看看吧" and saved.human_note == "示范已确认"


def test_rewrite_only_evaluation_failure_requires_explicit_retry(app):
    case = seed(app)
    app.fb.manual_override(case.id, human_rewrite="先把闹钟关了吧")
    app.fb.mark_eval_failed(case.id, "invalid")
    assert app.fb.get_feedback(case.id).window_status == "failed"
    assert not asyncio.run(app.drive())
    result = asyncio.run(app.rt.feedback_eval.evaluate_matured_batch(ROOM, retry_failed=True))
    assert result["evaluated"] == 1 and len(app.calls) == 1
    assert app.fb.get_feedback(case.id).human_rewrite == "先把闹钟关了吧"


@pytest.mark.parametrize("minimum", [30, 31, 100])
@pytest.mark.parametrize("provider", ["fake", "localhost/gemma-4-12b-it-qat"])
def test_threshold_admits_one_bounded_batch(app, minimum, provider):
    app.rt.config.update(feedback_distill_min_cases=minimum, feedback_eval_provider_id=provider)
    rows = [evaluated(app) for _ in range(minimum - 1)]
    assert not asyncio.run(app.drive())
    rows.append(evaluated(app))
    assert asyncio.run(app.drive())
    assert len(app.calls) == 1
    submitted = [r["id"] for r in app.calls[0]["cases"]]
    assert submitted == [c.id for c in rows[:30]]
    if provider != "fake":
        schema = feedback_format(json.dumps(app.calls[0]))["json_schema"]["schema"]
        fields = schema["properties"]["group_lessons"]["items"]["properties"]
        assert fields["source_feedback_ids"]["items"]["enum"] == submitted
    assert [c.id for c in app.fb.list_undistilled_cases(ROOM, limit=120)] == [c.id for c in rows[30:]]
    assert not asyncio.run(app.drive())


def test_count_content_per_persona_beyond_hidden_timing_and_retry_rows(app):
    app.rt.config.update(feedback_distill_min_cases=3, feedback_eval_provider_id="fake")
    with app.db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for _ in range(45):
            evaluated(app, injected_lesson_ids=[87654])
        for _ in range(5):
            evaluated(app, persona_id="other", verdict="negative", signal_type="topic_shift")
        evaluated(app, rl_excluded=True)
        evaluated(app, is_private=True)
        evaluated(app, status="disabled")
        evaluated(app, persona_id="")
        ready = [evaluated(app), evaluated(app)]
        hold = evaluated(app)
        conn.execute("INSERT INTO feedback_retry VALUES (?, 'paused', 4, 0, 'write', 0)", (hold.id,))
    assert find_ready_feedback_target(app.rt, ROOM, "", time.time()) == ("", False, False)
    assert not asyncio.run(app.drive())
    ready.append(evaluated(app))
    assert asyncio.run(app.drive("", ""))
    assert len(app.calls) == 1 and [c["id"] for c in app.calls[0]["cases"]] == [r.id for r in ready]
    assert not app.fb.get_feedback(hold.id).distilled
    assert not asyncio.run(app.drive("", ""))


def test_threshold_retry_only_touches_sent_batch_and_waits_for_backoff(app):
    app.rt.config.update(feedback_distill_min_cases=31, feedback_eval_provider_id="localhost/gemma-4-12b-it-qat")
    cases = [evaluated(app) for _ in range(32)]
    calls = []

    async def chat(prompt, **kwargs):
        calls.append(json.loads(prompt))
        if len(calls) == 1:
            return "not-json"
        return '{"group_lessons":[],"persona_global_lessons":[]}'

    app.hub.llm.bind_chat(chat)
    assert asyncio.run(app.drive())
    assert [r["case_id"] for r in app.db.fetchall("SELECT case_id FROM feedback_retry ORDER BY case_id")] == [
        c.id for c in cases[:30]
    ]
    reload_db(app)
    assert not asyncio.run(app.drive())
    assert not asyncio.run(app.rt.feedback_distill.distill_lessons(ROOM))["distilled_cases"]
    assert len(calls) == 1
    app.db.execute("UPDATE feedback_retry SET retry_at=0")
    assert asyncio.run(app.drive())
    assert len(calls) == 2 and calls[1]["output_limits"]["compact"]
    assert [r["id"] for r in calls[1]["cases"]] == [c.id for c in cases[:30]]
    assert [c.id for c in app.fb.list_undistilled_cases(ROOM)] == [c.id for c in cases[30:]]
    assert not app.db.fetchall("SELECT case_id FROM feedback_retry")
