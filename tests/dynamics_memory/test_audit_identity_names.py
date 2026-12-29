"""Alias provenance and ambiguous dashboard previews on the local SQLite store."""

import asyncio
import json

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import CultureEntry, EvidenceTurn
from dynamics_memory.services.member_identity import preview_subject
from dynamics_memory.services.speaker_recall import resolve_mentioned_members, resolve_speaker_identities

ROOM = "qq:GroupMessage:42"
NAME = "月桂猫"
UID = "101"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def card(rt, *aliases):
    rt.store.relations.upsert_member(ROOM, UID, "甲名片", message_count=50)
    rt.store.add_evidence(EvidenceTurn(ROOM, UID, "我今天读了一本好书", group_id="42", persona_id="p",
                                       sender_name="甲名片"))
    return rt.impression_service.save_impression(ROOM, UID, {
        "summary": "经常读书", "member_name": "甲名片", "aliases": list(aliases),
        "highlights": ["阅读：推理小说", "兴趣：爬山", "周末：打球"],
    }, persona_id="p")


def nick(rt, name=NAME, aliases=None, status="approved"):
    return rt.chronicle_store.upsert_culture(CultureEntry(
        ROOM, name=name, kind="nickname", meaning="群昵称", aliases=aliases or [], subjects=[UID], status=status,
    ))


def refresh(rt, *, echo=False, on_prompt=None):
    async def reply(prompt, **kwargs):
        if on_prompt:
            on_prompt(prompt)
        return json.dumps({"summary": ("月桂猫" if echo else "") + "经常读书", "aliases": [],
                           "highlights": ["阅读：推理小说", "兴趣：爬山", "周末：打球"]})

    result = asyncio.run(rt.impression_service.refresh_member_impression(
        ROOM, UID, persona_id="p", force=True, llm_chat=reply,
    ))
    assert result["ok"] and result["status"] == "updated"
    return result["value"]


def render(rt, *, preview=""):
    ctx = ReplyContext(ROOM, "42", "p", "我是谁呀", "peek_admin" if preview else UID, preview or "甲名片",
                       extra={"peek_mode": bool(preview), "context_tier": "minimal"})
    assert asyncio.run(rt._before_reply_context(ctx)) is ctx
    return "\n".join(ctx.system_blocks)


def assert_name(rt, name, active):
    assert (name in render(rt)) is active
    assert bool(preview_subject(rt.store, ROOM, "p", name)) is active
    assert ("经常读书" in render(rt, preview=name)) is active
    assert bool(resolve_mentioned_members(rt.store, [ROOM], name, persona_id="p")) is active
    ids = resolve_speaker_identities(rt.store, [ROOM], sender_id=UID, persona_id="p", max_identities=20)
    assert (name in ids) is active
    assert (name in rt.impression_service.get_member_impression(ROOM, UID, persona_id="p").value["aliases"]) is active


@pytest.mark.parametrize("echo", [False, True])
def test_m06_rejection_reapproval_deletion_and_restart(rt, echo):
    card(rt, "书友甲")
    source = nick(rt, aliases=["桂花猫"], status="pending")
    refresh(rt)
    assert_name(rt, NAME, False)
    rt.chronicle_store.set_culture_status(source.id, "rejected")
    assert_name(rt, NAME, False)
    rt.chronicle_store.set_culture_status(source.id, "approved")
    value = refresh(rt, echo=echo)
    assert NAME in value["aliases"]
    assert_name(rt, "桂花猫", True)
    rt.chronicle_store.set_culture_status(source.id, "rejected")
    assert_name(rt, NAME, False)
    assert_name(rt, "桂花猫", False)
    rt.chronicle_store.set_culture_status(source.id, "approved")
    assert_name(rt, NAME, True)
    assert rt.chronicle_store.delete_culture(source.id)
    rt.store.close()
    rt.store.init()
    assert_name(rt, NAME, False)
    assert_name(rt, "书友甲", True)
    prompts = []
    refresh(rt, on_prompt=prompts.append)
    assert NAME not in prompts[0]
    assert_name(rt, NAME, False)


def test_m06_independent_manual_alias_survives_and_approval_cannot_be_copied(rt):
    card(rt, NAME)
    source = nick(rt, aliases=["桂花猫"])
    refresh(rt)
    refresh(rt)
    rt.chronicle_store.delete_culture(source.id)
    assert_name(rt, NAME, True)
    assert_name(rt, "桂花猫", False)


def test_m06_shared_alias_retarget_and_mid_refresh_revocation(rt):
    card(rt)
    a = nick(rt)
    b = nick(rt, name="花猫同学", aliases=[NAME])
    refresh(rt)
    rt.chronicle_store.delete_culture(a.id)
    assert_name(rt, NAME, True)
    rt.chronicle_store.update_culture(b.id, subjects=["102"])
    assert_name(rt, NAME, False)
    rt.chronicle_store.update_culture(b.id, subjects=[UID])
    value = refresh(rt, on_prompt=lambda _: rt.chronicle_store.delete_culture(b.id))
    assert NAME not in value["aliases"]
    assert_name(rt, NAME, False)


@pytest.mark.parametrize("count", [199, 200, 201])
def test_m24_ambiguous_preview_cannot_depend_on_directory_size(rt, count):
    card(rt, NAME, "书友甲", "Écrivain")
    rt.store.executemany(
        "INSERT INTO social_members(umo,member_id,member_name,message_count,last_seen) VALUES(?,?,?,1,0)",
        [(ROOM, str(i + 500), f"路人{i}") for i in range(count - 1)],
    )
    for name in (NAME, "écrivain"):
        rt.store.add_evidence(EvidenceTurn(ROOM, "102", "今天读书", group_id="42", persona_id="p", sender_name=name))
        assert preview_subject(rt.store, ROOM, "p", name) is None
        assert "经常读书" not in render(rt, preview=name)
    rt.store.add_evidence(EvidenceTurn(ROOM, "103", "隔离", group_id="42", persona_id="other", sender_name="书友甲"))
    rt.store.add_evidence(EvidenceTurn(ROOM, "104", "隐藏", group_id="42", persona_id="p", sender_name="书友甲", hidden=True))
    assert "经常读书" in render(rt, preview="书友甲")
    rt.chronicle_store.hide_target(ROOM, "member", UID)
    assert not render(rt, preview="书友甲")


def test_m24_approved_nickname_also_requires_unambiguous_subject(rt):
    card(rt)
    rt.chronicle_store.upsert_culture(CultureEntry(
        ROOM, name=NAME, kind="nickname", meaning="外号", subjects=["甲名片"], status="approved",
    ))
    assert "经常读书" in render(rt, preview=NAME)
    rt.store.add_evidence(EvidenceTurn(ROOM, "102", "同名作者", group_id="42", persona_id="p", sender_name="甲名片"))
    assert preview_subject(rt.store, ROOM, "p", NAME) is None
    assert "经常读书" not in render(rt, preview=NAME)


def test_m24_visible_evidence_can_anchor_the_only_known_owner_of_a_nickname(rt):
    rt.store.add_evidence(EvidenceTurn(ROOM, "102", "我的名片", group_id="42", persona_id="p", sender_name="乙名片"))
    rt.chronicle_store.upsert_culture(CultureEntry(
        ROOM, name=NAME, kind="nickname", meaning="外号", subjects=["乙名片", "102"], status="approved",
    ))
    assert preview_subject(rt.store, ROOM, "p", NAME)["member_id"] == "102"


def test_m06_legacy_automatic_copy_is_not_independent_manual_evidence(rt):
    first = card(rt, "书友甲")
    source = nick(rt)
    # Recreate a pre-upgrade automatic revision, which mixed the two origins.
    first.value.update(aliases=["书友甲", NAME], source_msg_count=50, evidence_count=1,
                       last_msg_count_at_refresh=50, summary=NAME + "经常读书")
    with rt.store.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for _ in range(65):
            rt.store.upsert_trait(first, actor="system", reason="impression_evolve")
    assert_name(rt, NAME, True)
    rt.chronicle_store.delete_culture(source.id)
    rt.store.close()
    rt.store.init()
    assert_name(rt, NAME, False)
    assert_name(rt, "书友甲", True)
    assert NAME not in rt.decision_ctx.build_signals(ROOM, user_id=UID, persona_id="p")["summary"]
    assert len(rt.store.list_trait_revisions(first.id)) == 66
    refresh(rt)
    assert_name(rt, NAME, False)


def test_m06_reapproval_after_an_intervening_refresh_restores_live_source(rt):
    card(rt)
    source = nick(rt)
    refresh(rt)
    rt.chronicle_store.set_culture_status(source.id, "rejected")
    refresh(rt)
    assert_name(rt, NAME, False)
    rt.chronicle_store.set_culture_status(source.id, "approved")
    assert_name(rt, NAME, True)


def test_unrelated_message_skips_roster_source_checks_then_resolves_live_alias(rt):
    card(rt, "Écrivain")
    refresh(rt)
    queries = []
    with rt.store.transaction() as conn:
        conn.set_trace_callback(queries.append)
        try:
            block, _ = rt.impression_service.build_reply_impression_block(
                ROOM, persona_id="p", sender_id=UID, query="今晚几点开饭", address=None,
            )
        finally:
            conn.set_trace_callback(None)
    assert "经常读书" in block
    # Check the speaker's sources once. An unrelated message needs no other cards.
    assert sum("learning_source_visible" in sql for sql in queries) == 1
    assert resolve_mentioned_members(rt.store, [ROOM], "écrivain 在吗", persona_id="p")[0]["member_id"] == UID
    nick(rt)
    assert_name(rt, NAME, True)
