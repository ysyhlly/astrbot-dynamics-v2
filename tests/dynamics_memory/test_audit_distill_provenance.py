"""A legacy omission is distinct from explicit invalid model provenance."""

import asyncio
import json

import pytest
from test_feedback_lineage import A, B, case

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin


@pytest.fixture
def memory(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def run_output(rt, refs, scope="group_lessons"):
    async def chat(prompt, **_kwargs):
        item = dict(lesson_key="source_test", guidance="先接住对方的问题。")
        if refs != "missing":
            item["source_feedback_ids"] = refs
        return json.dumps({scope: [item]}, ensure_ascii=False)

    rt.handle.hub.llm.bind_chat(chat)
    return asyncio.run(rt.feedback_distill.distill_lessons(A, force=True))


@pytest.mark.parametrize("scope", ["group_lessons", "persona_global_lessons"])
@pytest.mark.parametrize("refs", [[999], None, [], [1, 2], [True], ["1"], [1.0], "1", {"key": 1}])
def test_wrong_source_does_not_create_or_approve_a_substitute(memory, refs, scope):
    first = case(memory, A)
    second = case(memory, B)
    assert (first.id, second.id) == (1, 2)
    result = run_output(memory, refs, scope)
    assert not memory.store.feedback.list_active_lessons(A, persona_id="p")
    assert result["distilled_cases"] == result["queued_reviews"] == 0
    assert result["error"] == "invalid_output"
    assert not memory.store.feedback.get_feedback(first.id).distilled
    assert not memory.store.feedback.get_feedback(second.id).distilled


@pytest.mark.parametrize("refs", ["missing", [1], [1, 1]])
def test_legacy_omission_and_valid_sources_preserve_derivation(memory, refs):
    case(memory, A, target_member_id='a')
    case(memory, B)
    result = run_output(memory, refs)
    [lesson] = memory.store.feedback.list_active_lessons(A, persona_id="p")
    assert result["distilled_cases"] == result["group_lessons"] == 1
    assert lesson.source_feedback_ids == [1]
