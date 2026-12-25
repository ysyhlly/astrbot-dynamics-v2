"""M17. Preserve member, conversation and persona when rolling back expression lessons."""

import asyncio

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import ExpressionLesson

ROOM = "qq:GroupMessage:811"
PERSONA = "anan"


@pytest.fixture
def rt(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def create(rt, *, member="a"):
    return rt.store.feedback.upsert_lesson(ExpressionLesson(
        umo=ROOM, member_id=member, persona_id=PERSONA, lesson_key="short", guidance="先说重点",
    ))[0]


def reload(rt):
    rt.store.close()
    rt.store.init()


def injected(rt, member, *, umo=ROOM, persona=PERSONA):
    return rt.feedback_eval.build_reply_feedback_block(
        umo, persona_id=persona, sender_id=member, consume=False,
    )[2]


def emulate_legacy_schema(rt):
    with rt.store.transaction() as conn:
        conn.execute("""CREATE TABLE old_revisions AS SELECT
            id,lesson_id,revision,scope_type,umo,kind,situation,guidance,examples_json,
            source_feedback_ids_json,confidence,reason,actor,created_at FROM expression_lesson_revisions""")
        conn.execute("DROP TABLE expression_lesson_revisions")
        conn.execute("ALTER TABLE old_revisions RENAME TO expression_lesson_revisions")
    reload(rt)


def test_member_promotion_rollback_round_trip_through_api_and_reload(rt):
    lesson = create(rt)

    def patch(action, **data):
        return asyncio.run(rt.handle.hub.panel.dispatch(
            "POST", f"{API_PREFIX}/feedback/lessons/{action}", body={"lesson_id": lesson.id, **data},
        ))

    assert injected(rt, "a") == [lesson.id] and not injected(rt, "b")
    patch("update", scope_type="persona_global", guidance="说重点")
    assert injected(rt, "b") == [lesson.id]
    reload(rt)
    result = patch("rollback", target_revision=1)
    reload(rt)
    assert injected(rt, "a") == [lesson.id] and not injected(rt, "b") and not injected(rt, "")
    assert not injected(rt, "a", umo="qq:GroupMessage:812")
    assert not injected(rt, "a", persona="other")
    assert [(r["umo"], r["member_id"], r["persona_id"]) for r in result["revisions"]] == [
        (ROOM, "a", PERSONA), ("", "", PERSONA), (ROOM, "a", PERSONA),
    ]
    assert result["revisions"][0]["diff"]["member_id"] == {"before": "", "after": "a"}
    assert patch("rollback", target_revision=2)["lesson"]["member_id"] == ""
    assert patch("rollback")["lesson"]["member_id"] == "a"
    rt.chronicle_store.hide_target(ROOM, "member", "a")
    assert not injected(rt, "a") and not injected(rt, "b")


@pytest.mark.parametrize("member", ["a", ""])
def test_upgrade_keeps_known_group_revisions_and_does_not_duplicate_them(rt, member):
    lesson = create(rt, member=member)
    fb = rt.store.feedback
    fb.update_lesson(lesson.id, guidance="说具体些")
    emulate_legacy_schema(rt)
    reload(rt)
    assert [row["member_id"] for row in fb.list_lesson_revisions(lesson.id)] == [member, member]
    fb.update_lesson(lesson.id, scope_type="persona_global")
    rolled = fb.rollback_lesson(lesson.id, target_revision=1)
    assert (rolled.umo, rolled.member_id, rolled.persona_id, rolled.guidance) == (ROOM, member, PERSONA, "先说重点")
    assert bool(injected(rt, "b")) == (not member)
    assert injected(rt, "a") == [lesson.id]


def test_upgrade_never_guesses_lost_member_binding_for_old_promotion(rt):
    lesson = create(rt)
    fb = rt.store.feedback
    fb.update_lesson(lesson.id, scope_type="persona_global", guidance="通用")
    emulate_legacy_schema(rt)
    before = fb.get_lesson(lesson.id)
    with pytest.raises(ValueError, match="成员"):
        fb.rollback_lesson(lesson.id, target_revision=1)
    assert fb.get_lesson(lesson.id) == before
    assert len(fb.list_lesson_revisions(lesson.id)) == 2
    assert fb.list_lesson_revisions(lesson.id)[-1]["member_id"] is None


def test_rollback_conflict_is_atomic_and_does_not_overwrite_replacement(rt):
    lesson = create(rt)
    fb = rt.store.feedback
    promoted = fb.update_lesson(lesson.id, scope_type="persona_global")
    replacement = create(rt)
    with pytest.raises(ValueError):
        fb.rollback_lesson(lesson.id, target_revision=1)
    assert fb.get_lesson(lesson.id) == promoted
    assert fb.get_lesson(replacement.id) == replacement
    assert len(fb.list_lesson_revisions(lesson.id)) == 2


def test_v8_archives_are_not_assumed_to_be_automatic_on_upgrade(rt):
    fb = rt.store.feedback
    strategy = create(rt)
    for _ in range(3):
        fb.record_injection([], [strategy.id])
        fb.apply_closed_loop_outcome([], [strategy.id], verdict="negative", is_cold_room=False)
    assert fb.get_lesson(strategy.id).status == "archived"
    # Recreate the pre-extension table in a disposable v8 database.
    rt.store.execute("ALTER TABLE expression_lessons DROP COLUMN outcome_archived")
    emulate_legacy_schema(rt)
    reload(rt)
    assert rt.store.fetchone("SELECT value FROM _sdk_schema_meta WHERE key='schema_version'")["value"] == "8"
    row = rt.store.fetchone("SELECT outcome_archived, status FROM expression_lessons WHERE id=?", (strategy.id,))
    assert row == {"outcome_archived": 0, "status": "archived"}
    fb.apply_closed_loop_delta([], [strategy.id], old_verdict="negative", old_cold=False,
                               new_verdict="", new_cold=False)
    assert fb.get_lesson(strategy.id).outcome_neg == 2
    assert fb.get_lesson(strategy.id).status == "archived"
    assert not injected(rt, "a")


def test_noncurrent_member_privacy_also_suppresses_promoted_lesson(rt):
    strategy = create(rt)
    fb = rt.store.feedback
    fb.update_lesson(strategy.id, scope_type="persona_global")
    assert injected(rt, "b") == [strategy.id]
    rt.chronicle_store.hide_target(ROOM, "member", "a")
    assert not injected(rt, "b")
    fb.rollback_lesson(strategy.id, target_revision=1)
    assert not injected(rt, "a") and not injected(rt, "b")
    rt.chronicle_store.unhide_target(ROOM, "member", "a")
    assert injected(rt, "a") == [strategy.id] and not injected(rt, "b")
