"""M05/P02/P09 exercise the actual panel routes against a local SDK and SQLite."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import BiographyResult, EvidenceTurn
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore

U = "qq:GroupMessage:42"
V = "qq:GroupMessage:43"
PAIR = {"member_a": "a", "member_b": "b"}


@pytest.fixture
def panel(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False})

    def dispatch(path, *, post=None, **params):
        method = "GET" if post is None else "POST"
        args = {"query": params} if post is None else {"body": post}
        return asyncio.run(hub.panel.dispatch(method, f"/api/dynamics/memory/{path}", **args))

    try:
        yield dispatch, plugin
    finally:
        plugin.dispose()


def test_global_edge_has_no_arbitrary_group_and_cannot_be_reposted(panel):
    call, plugin = panel
    relations = plugin.store.relations
    relations.upsert_relation(U, "a", "b", score=10, hits=2, reasons="一群")
    relations.upsert_relation(V, "b", "a", score=20, hits=3, reasons="二群")
    edge, = call("relations/graph")["edges"]
    assert edge["score"] == 30 and edge["hits"] == 5
    assert edge["read_only"] and edge["aggregated"] and not edge["umo"]
    for invalid in (dict(edge, umo=V), {"read_only": True, "umo": U}, {"aggregated": True, "umo": V}, {"umo": ""}):
        with pytest.raises(ValueError):
            call("relations/upsert", post={**PAIR, **invalid})
    assert call("relations/graph")["edges"] == [edge]
    plugin.chronicle_store.hide_target(U, "member", "a")
    remaining, = call("relations/graph")["edges"]
    assert remaining["umo"] == V and remaining["score"] == 20 and remaining["hits"] == 3
    assert not call("relations", umo=U, **PAIR)["items"]
    with pytest.raises(ValueError):
        call("relations/upsert", post={"umo": U, **PAIR, "reasons": "隐藏后修改", "update_only": True})


def test_exact_pair_read_and_repeated_note_only_save_never_change_counters(panel):
    call, plugin = panel
    db = plugin.store
    db.relations.upsert_relation(U, "a", "b", score=10, hits=2, last_ts=11)
    db.relations.upsert_relation(V, "a", "b", score=20, hits=3, friendly_score=1.234, hostile_score=0.125,
                                 active_days=2, directed_hits=2, reply_hits=1, at_hits=1, last_ts=22)
    db.relations.upsert_relation(V, "a", "c", score=40, hits=4)
    for reasons in ("已核实", "再保存", ""):
        row, = call("relations", umo=V, member_a="b", member_b="a", limit=1)["items"]
        assert (row["umo"], row["member_a"], row["member_b"], row["score"], row["hits"]) == (V, "a", "b", 20, 3)
        before = db.fetchone("SELECT * FROM social_relations WHERE umo=? AND member_b='b'", (V,))
        updated = call("relations/upsert", post={"umo": V, **PAIR, "reasons": reasons, "update_only": True})
        assert updated["relation"]["reasons"] == reasons
        after = db.fetchone("SELECT * FROM social_relations WHERE umo=? AND member_b='b'", (V,))
        assert after == dict(before, reasons=reasons)
        edge = next(e for e in call("relations/graph")["edges"] if e["target"] == "b")
        assert (edge["score"], edge["hits"]) == (30, 5)
        single, = call("relations/graph", umo=U)["edges"]
        assert (single["score"], single["hits"], single["read_only"]) == (10, 2, False)
    with pytest.raises(ValueError):
        call("relations/upsert", post={"umo": "absent", **PAIR, "update_only": True, "reasons": "stale"})
    assert not call("relations", umo="absent")["items"]


def create_bio(call, style, content, room=U, member="a"):
    call("chronicle/biographies/update", post={"umo": room, "member_id": member, "style": style, "content": content})
    return next(b for b in call("chronicle/biographies", umo=room)["items"]
                if b["member_id"] == member and b["style"] == style)


def edit_payload(row, **extra):
    return {
        "biography_id": row["id"], "original_style": row["style"], "style": row["style"],
        "privacy_revision": row["privacy_revision"], "updated_at": row["updated_at"], "umo": row["umo"],
        "member_id": row["member_id"], "content": "修订稿", **extra,
    }


def test_biography_style_conflict_preserves_both_originals_and_allows_rename(panel):
    call, _ = panel
    source = create_bio(call, "official", "正史原文")
    target = create_bio(call, "gossip", "八卦原文")
    with pytest.raises(ValueError, match="文风"):
        call("chronicle/biographies/update", post=edit_payload(source, style="gossip"))
    before = call("chronicle/biographies", umo=U)["items"]
    assert sorted(before, key=lambda b: b["id"]) == [source, target]
    saved = call("chronicle/biographies/update", post=edit_payload(source, style="classical"))["biography"]
    assert saved["id"] == source["id"] and saved["style"] == "classical"
    updated = call("chronicle/biographies", umo=U)["items"]
    assert len(updated) == 2 and target in updated
    renamed = next(b for b in updated if b["style"] == "classical")
    assert renamed["id"] == source["id"] and renamed["content"] == "修订稿"
    with pytest.raises(ValueError):
        call("chronicle/biographies/update", post=edit_payload(source))
    call("chronicle/biographies/update", post=edit_payload(renamed, content="二次修订"))
    assert target in call("chronicle/biographies", umo=U)["items"]


@pytest.mark.parametrize("change", [{"umo": V}, {"member_id": "b"}, {"original_style": "gossip"},
                                    {"biography_id": 0}, {"biography_id": 999}, {"updated_at": 1}])
def test_edit_is_bound_to_the_actual_biography(panel, change):
    call, _ = panel
    source = create_bio(call, "official", "原文")
    with pytest.raises(ValueError):
        call("chronicle/biographies/update", post=edit_payload(source, **change))
    assert call("chronicle/biographies")["items"] == [source]


def test_stale_biography_editor_cannot_republish_revoked_evidence(panel):
    call, plugin = panel
    turn = plugin.store.add_evidence(EvidenceTurn(U, "a", "旧来源"))
    source = create_bio(call, "official", "原文")
    plugin.store.update_evidence(turn.id, hidden=True)
    with pytest.raises(ValueError):
        call("chronicle/biographies/update", post=edit_payload(source))
    assert not call("chronicle/biographies")["items"]
    with pytest.raises(KeyError):
        call("chronicle/export", kind="biography", umo=U, id=str(source["id"]))


def test_corroboration_toggle_round_trip_and_omitted_value(panel):
    call, plugin = panel
    event = call("chronicle/events/create", post={
        "umo": U, "title": "聚会", "detail": "一起去公园", "corroborated": True,
    })["event"]
    for value, expected in [(False, False), (None, False), (True, True), ("false", False), ("1", True)]:
        body = {"event_id": event["id"], "title": "周末聚会"}
        if value is not None:
            body["corroborated"] = value
        saved = call("chronicle/events/update", post=body)["event"]
        assert saved["corroborated"] is expected
        assert plugin.chronicle_store.get_event(event["id"]).corroborated is expected
        assert call("chronicle/events", umo=U)["items"][0]["corroborated"] is expected


def test_legacy_biography_keys_allow_single_version_without_guessing_between_versions(panel):
    call, _ = panel
    row = create_bio(call, "official", "正史原稿")
    edited = create_bio(call, "official", "单版本修订")
    assert row["id"] == edited["id"] and edited["content"] == "单版本修订"
    other = create_bio(call, "gossip", "独立版本")
    with pytest.raises(ValueError, match="文风"):
        create_bio(call, "gossip", "旧客户端无法指定原版本")
    assert other in call("chronicle/biographies")["items"]
    with pytest.raises(ValueError):
        call("chronicle/biographies/update", post=edit_payload(row))


@pytest.mark.parametrize(("kind", "fields"), [
    ("events", {"title": "活动", "detail": "详情"}),
    ("culture", {"name": "群梗", "meaning": "释义"}),
])
def test_invalid_sources_are_not_silently_downgraded_to_manual_entries(panel, kind, fields):
    call, plugin = panel
    ev = plugin.store.add_evidence(EvidenceTurn(U, "a", "本群发言"))
    for ids in ("1", [True], [0], [ev.id, "x"], [99999], [ev.id + 0.1]):
        with pytest.raises(ValueError):
            call(f"chronicle/{kind}/create", post={"umo": U, **fields, "evidence_ids": ids})
    assert not call(f"chronicle/{kind}", umo=U)["items"]
    call(f"chronicle/{kind}/create", post={"umo": U, **fields, "evidence_ids": [str(ev.id)]})
    assert call(f"chronicle/{kind}", umo=U)["items"][0]["evidence_ids"] == [ev.id]


@pytest.mark.parametrize("same_target", [False, True])
def test_concurrent_biography_edits_only_commit_one_snapshot(tmp_path, same_target):
    dbs = [UnifiedMemoryStore(tmp_path / "bios.sqlite") for _ in range(2)]
    try:
        repos = [ChronicleStore(db) for db in dbs]
        for style in ("official", "gossip"):
            repos[0].save_biography(BiographyResult(U, "a", "甲", "小记", 0, 0, 0, style, "原文"))
        snapshots = repos[0].list_biographies(U)
        if not same_target:
            snapshots[1] = snapshots[0]
        start = Barrier(2)

        def save(idx):
            source = snapshots[idx]
            style = "classical" if same_target else source["style"]
            updated = BiographyResult(U, "a", "甲", "小记", 0, 0, 0, style, f"正文{idx}")
            start.wait(timeout=5)
            try:
                return repos[idx].edit_biography(
                    updated, biography_id=source["id"], original_style=source["style"], updated_at=source["updated_at"],
                )
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, = [r for r in pool.map(save, (0, 1)) if r]
        items = repos[0].list_biographies(U)
        assert winner in items and len(items) == 2
        assert [item["content"] for item in items if item["id"] != winner["id"]] == ["原文"]
    finally:
        for db in dbs:
            db.close()
