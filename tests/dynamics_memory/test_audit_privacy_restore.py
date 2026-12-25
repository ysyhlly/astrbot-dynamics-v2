"""M02: a member restore must have a matching, durable cause for each change."""

from __future__ import annotations

import asyncio

import pytest

from dynamics_memory.models import EvidenceTurn, ExpressionLesson, LearningTrait, MemoryRecord
from dynamics_memory.services.chronicle import ChronicleService
from dynamics_memory.services.commands import MemoryCommandSuite
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore

U = "qq:GroupMessage:42"
V = "qq:GroupMessage:43"


@pytest.fixture
def repo():
    db = UnifiedMemoryStore(":memory:")
    try:
        yield ChronicleStore(db)
    finally:
        db.close()


def memory(store, *sources, status="active", room=U):
    return store.add_memory(
        MemoryRecord(room, "secret", status=status, evidence_ids=[s.id for s in sources]), embedding=[1.0]
    )


def test_restore_without_member_hide_is_a_noop_even_from_command(repo):
    db = repo.store
    commands = MemoryCommandSuite(db, repo, None, None, ChronicleService(db, repo, None), {})
    turn = db.add_evidence(EvidenceTurn(U, "a", "secret"))
    memory(db, turn)
    other = memory(db, status="hidden")
    db.update_evidence(turn.id, hidden=True)
    rev = repo.privacy_revision(U)
    assert not db.search_memories_fts(U, "secret")
    asyncio.run(commands.cmd_privacy(U, "a", hide=False))
    assert db.get_evidence(turn.id).hidden
    assert db.get_memory(other.id).status == "hidden"
    assert not db.search_memories_fts(U, "secret") and not db.fetch_memory_vector_rows(U)
    assert repo.unhide_target(U, "member", "a") == rev == repo.privacy_revision(U)


def test_manual_hides_before_and_during_member_hide_survive_reopen(tmp_path):
    db = UnifiedMemoryStore(tmp_path / "scope.sqlite")
    try:
        repo = ChronicleStore(db)
        pre, during, released, plain = [db.add_evidence(EvidenceTurn(U, "a", str(i))) for i in range(4)]
        db.update_evidence(pre.id, hidden=True)
        db.update_evidence(released.id, hidden=True)
        records = [memory(db, ev) for ev in (pre, during, released, plain)]
        unrelated = memory(db, status="hidden")
        manual = memory(db, plain, status="hidden")
        changed = memory(db, plain)
        remote = db.add_evidence(EvidenceTurn(V, "a", "other"))
        repo.hide_target(U, "member", "a")
        repo.hide_target(U, "member", "a")
        db.update_evidence(during.id, hidden=True)
        assert db.update_evidence(released.id, hidden=False).hidden
        db.update_memory(changed.id, status="hidden")
        assert not db.list_evidence(U)["items"]
        assert not db.get_evidence(remote.id).hidden
        db.close()

        repo = ChronicleStore(db)
        rev = repo.unhide_target(U, "member", "a")
        assert [e["id"] for e in db.list_evidence(U)["items"]] == [plain.id, released.id]
        assert [db.get_memory(r.id).status for r in records] == ["hidden", "hidden", "active", "active"]
        assert {m.id for m, _ in db.search_memories_fts(U, "secret")} == {records[2].id, records[3].id}
        for item in manual, changed, unrelated:
            assert db.get_memory(item.id).status == "hidden"
        assert repo.unhide_target(U, "member", "a") == rev
        assert repo.privacy_revision(V) == 0
        db.update_evidence(during.id, hidden=False)
        assert db.get_memory(records[1].id).status == "active"
        assert db.get_memory(records[0].id).status == "hidden"
    finally:
        db.close()


@pytest.mark.parametrize("first", ["a", "b"])
def test_restore_checks_all_owners_missing_sources_and_manual_status(repo, first):
    db = repo.store
    a, b, missing = [db.add_evidence(EvidenceTurn(U, uid, "secret")) for uid in ("a", "b", "b")]
    joint = memory(db, a, b)
    partial = memory(db, a, missing)
    scoped = {ev.sender_id: memory(db, ev) for ev in (a, b)}
    for uid in ("a", "b"):
        repo.hide_target(U, "member", uid)
    db.delete_evidence(missing.id)
    last = "b" if first == "a" else "a"
    repo.unhide_target(U, "member", first)
    assert db.get_memory(scoped[first].id).status == "active"
    assert db.get_memory(scoped[last].id).status == "hidden"
    assert db.get_memory(joint.id).status == "hidden"
    assert db.get_memory(partial.id).status == "hidden"
    repo.unhide_target(U, "member", last)
    assert db.get_memory(joint.id).status == "active"
    assert db.get_memory(partial.id).status == "hidden"
    assert partial.id not in {mid for mid, _ in db.fetch_memory_vector_rows(U)}


def test_restore_does_not_activate_an_independent_trait_or_lesson_hide(repo):
    db = repo.store
    for key in ("manual", "member", "changed"):
        db.upsert_trait(LearningTrait(U, "preference", key, {"text": key}, member_id="a"))
        db.feedback.upsert_lesson(ExpressionLesson(
            scope_type="group", umo=U, member_id="a", lesson_key=key, guidance=key
        ))
    for table, column in (("learning_traits", "trait_key"), ("expression_lessons", "lesson_key")):
        db.execute(f"UPDATE {table} SET status='hidden' WHERE {column}='manual'")
    repo.hide_target(U, "member", "a")
    for table, column in (("learning_traits", "trait_key"), ("expression_lessons", "lesson_key")):
        db.execute(f"UPDATE {table} SET status='hidden',updated_at=updated_at+10 WHERE {column}='changed'")
    repo.unhide_target(U, "member", "a")
    for table, column in (("learning_traits", "trait_key"), ("expression_lessons", "lesson_key")):
        assert db.fetchall(f"SELECT {column} FROM {table} WHERE status='active'") == [{column: "member"}]


def test_legacy_unknown_hides_do_not_acquire_restore_rights(repo):
    db = repo.store
    turn = db.add_evidence(EvidenceTurn(U, "a", "legacy", hidden=True))
    old = memory(db, turn, status="hidden")
    db.execute("INSERT INTO privacy_hides(umo,target_type,target_id,created_at) VALUES(?,'member','a',1)", (U,))
    repo.unhide_target(U, "member", "a")
    assert db.get_evidence(turn.id).hidden and db.get_memory(old.id).status == "hidden"


def test_hidden_member_cannot_be_made_visible_by_single_row_update_or_late_insert(repo):
    db = repo.store
    turn = db.add_evidence(EvidenceTurn(U, "a", "old"))
    repo.hide_target(U, "member", "a")
    db.update_evidence(turn.id, text="edited", hidden=False)
    late = db.add_evidence(EvidenceTurn(U, "a", "arrived after check"))
    assert late.hidden and not db.get_evidence_by_ids(U, [turn.id, late.id])
    repo.unhide_target(U, "member", "a")
    assert len(db.get_evidence_by_ids(U, [turn.id, late.id])) == 2
