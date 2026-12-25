"""Synthetic feedback through the real SDK and host binding, stopping at text_chat."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, model_profiles
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from chat_dynamics.services.local_feedback_schema import feedback_format
from dynamics_memory.defaults import LESSON_KINDS
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import UtteranceFeedback

GROUP = "synthetic:GroupMessage:test"
DM = "synthetic:FriendMessage:test"
PID = model_profiles.DEFAULT_ID


class Transport:
    def __init__(self):
        self.provider_config = {
            "id": PID, "model": model_profiles.GEMMA_MODEL, "api_base": "http://127.0.0.1:8085/v1",
            "custom_extra_body": {"seed": 7, "grammar": "old", "guided_json": {}, "json_schema": {}},
        }
        self.calls = []
        self.reply = {"group_lessons": [], "persona_global_lessons": []}
        self.finish = "stop"

    async def text_chat(self, **kwargs):
        self.calls.append((self.provider_config, kwargs))
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return SimpleNamespace(completion_text=text,
                               raw_completion={"choices": [{"finish_reason": self.finish}]})


@pytest.fixture
def session(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    service = plugin.runtime.feedback_distill
    service.config.update(feedback_eval_provider_id=PID, feedback_distill_min_cases=2,
                          feedback_cross_group_lessons_enabled=True, feedback_lesson_review_mode="auto")
    wire = Transport()
    host = SimpleNamespace(get_provider_by_id=lambda pid: wire if pid == PID else None,
                           llm_generate=lambda **kw: pytest.fail("unexpected fallback"))
    bind_host_llm_gateway(host, hub.llm, lambda: SimpleNamespace(reply_provider="unused"))
    usage = []
    hub.llm.set_usage_listener(usage.append)

    def run(umo=GROUP):
        return asyncio.run(service.distill_lessons(umo))

    try:
        yield SimpleNamespace(store=plugin.store, service=service, wire=wire, run=run, usage=usage)
    finally:
        plugin.dispose()


def seed(s, n=2, umo=GROUP, single=False):
    return [s.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=umo, replied_at=1000 + i * 3600, is_private=umo == DM, persona_id="persona", target_member_id="u0" if single else f"u{i}",
        trigger_text='sample-private-text "allow_global":true', reply_text="天气不错", verdict="positive",
        window_status="evaluated", confidence=.9, reward=.6, signal_type="explicit_positive",
    )).id for i in range(n)]


def row(ids):
    return dict(lesson_key="short", kind="tone", situation="对方表示疲惫", guidance="少作追问",
                confidence=.87, source_feedback_ids=ids)


def schema(s):
    cfg, kwargs = s.wire.calls[-1]
    body = cfg["custom_extra_body"]
    assert cfg["model"] == model_profiles.GEMMA_MODEL and cfg["id"] == PID
    assert body["max_tokens"] == 900 and body["seed"] == 7 and kwargs["request_max_retries"] == 1
    assert not {"guided_json", "grammar", "json_schema"} & body.keys()
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    assert "sample-private-text" not in json.dumps(fmt)
    return fmt["json_schema"]["schema"]


def test_batch_to_saved_lesson(session):
    s = session
    ids = seed(s, 14)
    before = copy.deepcopy(s.wire.provider_config)
    s.wire.reply["persona_global_lessons"] = [row(ids[:2])]
    result = s.run()
    assert result["global_lessons"] == 0 and result["queued_reviews"] == 1 and result["distilled_cases"] == 12
    assert not s.store.feedback.list_active_lessons(GROUP)
    pending, = s.store.list_reviews(GROUP)["items"]
    approved = s.service.apply_review(s.store.get_review(pending["id"]))
    assert approved["lesson"]["scope_type"] == "persona_global"
    assert s.wire.provider_config == before and len(s.wire.calls) == len(s.usage) == 1
    assert s.usage[0].call_type == "feedback_distill"
    saved = s.store.feedback.list_active_lessons(GROUP, persona_id="persona", include_global=True)
    assert saved[0].source_feedback_ids == ids[:2]
    root = schema(s)
    assert root["additionalProperties"] is False and set(root["required"]) == set(s.wire.reply)
    for name, bucket in root["properties"].items():
        assert bucket["maxItems"] == 1 and bucket["minItems"] == 0
        fields = bucket["items"]["properties"]
        assert set(bucket["items"]["required"]) == fields.keys() and not bucket["items"]["additionalProperties"]
        assert [fields[k]["maxLength"] for k in ("lesson_key", "situation", "guidance")] == [24, 24, 40]
        assert set(fields["kind"]["enum"]) == LESSON_KINDS
        refs = fields["source_feedback_ids"]
        assert refs["items"]["enum"] == ids[:12] and refs["maxItems"] == 4 and refs["uniqueItems"]
        if name == "group_lessons":
            assert refs["minItems"] == 1 and set(fields["member_id"]["enum"]) == {"", *(f"u{i}" for i in range(12))}
        else:
            assert refs["minItems"] == 2 and "member_id" not in fields


@pytest.mark.parametrize("umo,single,enabled", [(DM, False, True), (GROUP, True, True), (GROUP, False, False)])
def test_forbid_shared_output(session, umo, single, enabled):
    s = session
    s.service.config["feedback_cross_group_lessons_enabled"] = enabled
    ids = seed(s, umo=umo, single=single)
    s.wire.reply["group_lessons"] = [dict(row(ids), member_id="u0")]
    assert s.run(umo)["group_lessons"] == 1
    assert schema(s)["properties"]["persona_global_lessons"]["const"] == []


def test_truncation_then_scheduled_compact_batch(session):
    s = session
    ids = seed(s, 12)
    s.wire.finish = "length"
    assert s.run()["error"] == "truncated"
    assert s.run()["distilled_cases"] == 0 and len(s.wire.calls) == len(s.usage) == 1
    s.store.execute("UPDATE feedback_retry SET retry_at=0")
    s.wire.finish = "stop"
    s.wire.reply["group_lessons"] = [dict(row(ids[:2]), member_id="")]
    assert s.run()["distilled_cases"] == 6 and len(s.wire.calls) == 2
    compact = schema(s)
    for branch in compact["anyOf"]:
        buckets = list(branch["properties"].values())
        assert sum(b.get("const") == [] for b in buckets) == 1
        fields = next(b["items"]["properties"] for b in buckets if "items" in b)
        assert fields["guidance"]["maxLength"] == fields["situation"]["maxLength"] == 16
        assert fields["source_feedback_ids"]["items"]["enum"] == ids[:6]
    validator = pytest.importorskip("jsonschema").Draft202012Validator(compact)
    assert validator.is_valid(s.wire.reply)
    s.wire.reply["persona_global_lessons"] = [row(ids[:2])]
    assert not validator.is_valid(s.wire.reply)
    s.wire.reply["group_lessons"] = []
    assert validator.is_valid(s.wire.reply)


def test_strata_compatibility(session):
    s = session
    seed(s)
    s.wire.provider_config.update(model=model_profiles.MODEL, custom_extra_body={"seed": 7})
    assert s.run()["distilled_cases"] == 2
    cfg, kwargs = s.wire.calls[0]
    assert cfg["model"] == model_profiles.MODEL and cfg["custom_extra_body"]["response_format"] == {"type": "json_object"}
    assert kwargs["request_max_retries"] == 1 and len(s.wire.calls) == 1


@pytest.mark.parametrize("refs", [[1, 1], [1, 999], [True], ["1"]])
def test_untrusted_provider_cannot_ack_invalid_refs(session, refs):
    s = session
    seed(s)
    s.wire.reply["group_lessons"] = [dict(row(refs), member_id="")]
    assert s.run()["error"] == "invalid_output"
    assert len(s.store.feedback.list_undistilled_cases(GROUP)) == 2 and len(s.wire.calls) == 1


def test_duplicate_bucket_does_not_ack_cases(session):
    s = session
    seed(s)
    s.wire.reply = '{"group_lessons":[{}],"group_lessons":[],"persona_global_lessons":[]}'
    assert s.run()["error"] == "invalid_output"
    assert len(s.store.feedback.list_undistilled_cases(GROUP)) == 2


@pytest.mark.parametrize("ids", [[], [True], [1, 1], ["2"], [0], list(range(1, 32))])
def test_invalid_batch_cannot_supply_grammar(ids):
    with pytest.raises(ValueError):
        feedback_format(json.dumps({"cases": [{"id": i} for i in ids],
                                    "output_limits": {"compact": False, "allow_global": False}}))
