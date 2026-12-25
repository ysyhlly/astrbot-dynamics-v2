"""Exercise the same project API used by both World chapter editors."""

import asyncio

import pytest

from chat_dynamics.sdk import get_hub, reset_hub
from dynamics_world.runtime import DynamicsWorldRuntime


@pytest.fixture
def project():
    reset_hub()
    runtime = DynamicsWorldRuntime(db_path=":memory:")
    try:
        work = runtime.clock.start_project("p", title="纸船", target_parts=2)
        yield runtime, work.project_id
    finally:
        runtime.dispose()
        reset_hub()


def _post(project_id, action, text):
    return asyncio.run(get_hub().panel.dispatch(
        "POST", "/api/dynamics/world/projects",
        body={"project_id": project_id, "persona_id": "p", "action": action, "section": 1, "text": text},
    ))["data"]


def test_p03_exact_limit_round_trips_without_removing_formatting(project):
    runtime, pid = project
    draft = "  " + "雨" * 996 + "🌂\n"
    revised = "🌤" * 1000
    assert len(draft) == len(revised) == 1000
    assert _post(pid, "write", draft)["parts"][0]["text"] == draft
    assert runtime.works_schedule.get_works("p")["projects"][0]["chapters"][0]["text"] == draft
    assert _post(pid, "revise", revised)["parts"][0]["text"] == revised
    part = runtime.store.get_project(pid).parts[0]
    assert (part["draft"], part["text"], part["revision"]) == (draft, revised, revised)
    assert runtime.works_schedule.get_works("p")["projects"][0]["chapters"][0]["text"] == revised


@pytest.mark.parametrize("action", ["write", "revise"])
@pytest.mark.parametrize(("text", "message"), [
    pytest.param("章" * 1001, "1000", id="one-too-many"),
    pytest.param("章" * 1500, "1000", id="large-paste"),
    pytest.param("", "不能为空", id="empty"),
    pytest.param(" \t\n　", "不能为空", id="whitespace"),
])
def test_p03_rejection_is_atomic_and_does_not_claim_success(project, action, text, message):
    runtime, pid = project
    _post(pid, "write", "未修改的原稿")
    before = runtime.store.get_project(pid)
    events = runtime.clock.list_events("p")
    with pytest.raises(ValueError, match=message):
        _post(pid, action, text)
    assert runtime.store.get_project(pid) == before
    assert runtime.clock.list_events("p") == events
