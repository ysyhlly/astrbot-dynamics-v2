"""Exercise impression sampling, live source checks, and shared cue deduplication."""

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services import continuation

ROOM = "qq:GroupMessage:42"
MEMBER = "77"
PLAN = "我明天去参加期末考试"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def say(rt, text=PLAN, **extra):
    row = dict(umo=ROOM, sender_id=MEMBER, sender_name="阿青", text=text, group_id="42", persona_id="p")
    return rt.store.add_evidence(EvidenceTurn(**{**row, **extra}))


def collect(rt, room=ROOM):
    return rt.impression_service.collect_member_materials(room, MEMBER, persona_id="p")


def capture(rt, materials):
    return rt.followup_queue.capture_from_impression(materials["umo"], MEMBER, "阿青", materials, persona_id="p")


@pytest.mark.parametrize("direct", [False, True])
def test_real_refresh_uses_raw_turn_not_formatted_context_or_model_text(rt, direct):
    source = say(rt, metadata={"mentions_bot": direct})

    async def generate(prompt, **kwargs):
        assert ("群友: " if direct else "群内发言：") + PLAN in prompt
        assert "cue_turns" not in prompt
        return json.dumps({"summary": "我明天要去面试", "highlights": ["爱好：绿茶", "口味：清淡", "习惯：早起"]})

    for expected in ("created", "updated"):
        result = asyncio.run(rt.impression_service.refresh_member_impression(
            ROOM, MEMBER, persona_id="p", force=True, llm_chat=generate,
        ))
        assert result["status"] == expected, result
        rows = rt.store.fetchall("SELECT * FROM followup_cues")
        assert len(rows) == 1
        row = rows[0]
        assert row["summary"] == PLAN and row["member_id"] == MEMBER and row["category"] == "exam"
        assert json.loads(row["source_evidence_ids_json"]) == [source.id]
        assert row["source_evidence_digest"] and row["due_at"] == source.timestamp + 12 * 3600


@pytest.mark.parametrize("text,meta", [
    ("我明天去参加考试，别再问了", {}), ("我明天不去考试了", {}), ("我明天的考试取消了", {}),
    ("我明天去陪朋友面试", {}), ("我同学明天考试", {}), ("小雨明天考试", {}), ("你明天考试吗？", {}),
    ("我明天要去考试，手机号是12345678", {}), ("我明天去体检", {}), (PLAN, {"quoted_author_id": "88"}),
    (PLAN, {"feedback_target": {"kind": "other"}}), (PLAN, {"forwarded": True}),
    (PLAN, {"routing": {"addressee_ids": ["88"]}}), (PLAN, {"is_private": True}),
    (PLAN, {"no_learning": True}), (PLAN, {"recalled": True}), (PLAN, {"social_learning_disabled": True}),
])
def test_third_party_opt_out_or_sensitive_samples_never_seed_a_followup(rt, text, meta):
    say(rt, text, metadata=meta)
    assert capture(rt, collect(rt)) == 0
    assert not rt.store.fetchone("SELECT 1 FROM followup_cues")


@pytest.mark.parametrize("change", ["hidden", "edit", "persona", "sender", "cancel", "stop", "old", "future", "optout"])
def test_recheck_actual_evidence_before_inserting(rt, change):
    source = say(rt, timestamp=time.time() - {"old": 75 * 3600, "future": -3600}.get(change, 60))
    materials = collect(rt)
    if change == "hidden":
        rt.store.update_evidence(source.id, hidden=True)
    elif change == "edit":
        rt.store.update_evidence(source.id, text="我明天要去参加新的面试")
    elif change == "persona":
        rt.store.execute("UPDATE evidence SET persona_id='q'")
    elif change == "sender":
        rt.store.execute("UPDATE evidence SET sender_id='88'")
    elif change == "optout":
        rt.chronicle_store.hide_target(ROOM, "member", MEMBER)
    elif change in {"stop", "cancel"}:
        say(rt, "别再问了" if change == "stop" else "考试取消了")
    assert not capture(rt, materials)
    assert not rt.store.fetchone("SELECT 1 FROM followup_cues")


def test_continuation_does_not_become_an_autonomous_opener(rt):
    source = say(rt, "我明天按约定继续写论文")
    assert continuation.source_ok(source)
    assert not capture(rt, collect(rt))
    continuation.capture(rt.followup_queue, source)
    assert not capture(rt, collect(rt))
    assert rt.store.fetchall("SELECT category FROM followup_cues") == [{"category": "continuation"}]


@pytest.mark.parametrize("impression_first", [False, True])
def test_extraction_and_impression_never_duplicate_the_same_source(rt, impression_first):
    source = say(rt)
    materials = collect(rt)
    if impression_first:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: capture(rt, materials), range(2))) == [0, 1]
    mem = rt.store.add_memory(MemoryRecord(ROOM, "明天参加期末考试", atom_type="planned", persona_id="p",
                                           evidence_ids=[source.id], created_at=source.timestamp))
    rt.followup_queue.capture_from_extraction(ROOM, [source], [mem], persona_id="p")
    assert not capture(rt, materials)
    assert rt.store.fetchall("SELECT source_memory_id FROM followup_cues") == [{"source_memory_id": mem.id}]
    rt.store.execute("UPDATE followup_cues SET status='consumed'")
    assert not capture(rt, materials)
    assert rt.store.fetchall("SELECT status FROM followup_cues") == [{"status": "consumed"}]


def test_private_sample_stays_with_its_owner(rt):
    room = "qq:FriendMessage:77"
    say(rt, umo=room, group_id="", metadata={"is_private": True})
    assert capture(rt, collect(rt, room)) == 1
    assert rt.store.fetchall("SELECT umo,is_private FROM followup_cues") == [{"umo": room, "is_private": 1}]
    other = "qq:FriendMessage:88"
    say(rt, umo=other, group_id="", metadata={"is_private": True})
    assert not capture(rt, collect(rt, other))


def test_same_second_cancellation_wins_over_plan(rt):
    source = say(rt, timestamp=int(time.time()) - 1)
    say(rt, "这场考试取消了", timestamp=source.timestamp)
    assert not capture(rt, collect(rt))
    assert not rt.store.fetchone("SELECT 1 FROM followup_cues")


def test_sampling_index_does_not_change_prompt_or_existing_card_digest(rt):
    from dynamics_memory.services.impression_sources import RefreshInputs

    source = say(rt)
    service = rt.impression_service
    inputs = RefreshInputs.capture(service, ROOM, MEMBER, "p", "")
    previous = dict(inputs.materials)
    assert previous.pop("cue_turns") == {source.id: PLAN}
    assert service.build_impression_prompt(previous) == service.build_impression_prompt(inputs.materials)
    previous.pop("stats")
    assert inputs.digest == hashlib.sha256(json.dumps(previous, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def test_repeated_statement_does_not_reopen_a_consumed_event(rt):
    say(rt, message_id="a")
    assert capture(rt, collect(rt)) == 1
    rt.store.execute("UPDATE followup_cues SET status='consumed'")
    say(rt, message_id="b")
    assert not capture(rt, collect(rt))
    assert rt.store.fetchall("SELECT status FROM followup_cues") == [{"status": "consumed"}]


def test_disabled_proactive_preference_and_uncited_sample_do_not_seed(rt, monkeypatch):
    from chat_dynamics.sdk import member_preferences

    say(rt)
    materials = collect(rt)
    assert not capture(rt, {**materials, "evidence_ids": []})
    monkeypatch.setattr(member_preferences, "get_preferences", lambda *args, **kw: {"proactive": False})
    assert not capture(rt, materials)
    assert not rt.store.fetchone("SELECT 1 FROM followup_cues")
