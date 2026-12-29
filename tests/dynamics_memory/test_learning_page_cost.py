"""Keep exact learning pagination, current visibility and bounded member-page queries."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.defaults import API_PREFIX
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import ChronicleEvent, EvidenceTurn, LearningTrait, ReviewItem
from dynamics_memory.services import source_verification
from dynamics_memory.services.chronicle import ChronicleService
from dynamics_memory.store import ChronicleStore, UnifiedMemoryStore, trait_sources

ROOM = "qq:GroupMessage:21"
OTHER = "qq:GroupMessage:22"


@pytest.fixture
def service():
    store = UnifiedMemoryStore(":memory:")
    try:
        yield ChronicleService(store, ChronicleStore(store), None)
    finally:
        store.close()


def seed(store, room, member, count):
    turn = store.add_evidence(EvidenceTurn(room, member, "我爱喝茶", persona_id="p"))
    for i in range(count):
        store.upsert_trait(LearningTrait(room, "preference", f"茶{i}", {"text": "喝茶"}, member_id=member,
                                         persona_id="p", evidence_ids=[turn.id]))
    return turn


def test_global_review_page_reuses_rows_and_checks_conflicts_across_pages(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        store = plugin.store
        turn = store.add_evidence(EvidenceTurn(ROOM, "a", "我爱喝茶", persona_id="p"))
        for i in range(51):
            key = "茶_杯" if i == 0 else "茶杯" if i == 50 else f"茶{i}"
            store.enqueue_review(ReviewItem(ROOM, "learning", "learning_trait", key, persona_id="p",
                evidence_ids=[turn.id], created_at=100, payload={"category": "slang", "trait_key": key,
                                                             "value": {"text": str(i)}}))
        reads = []
        store._ensure().set_trace_callback(reads.append)
        result = asyncio.run(hub.panel.dispatch("GET", f"{API_PREFIX}/reviews", query={"limit": 50}))
        rows = result["items"]
        assert result["total"] == 51 and [r["id"] for r in rows] == list(range(51, 1, -1))
        assert [r["id"] for r in rows if r["manual_only"]] == [51]
        assert sum("WITH requested" in sql for sql in reads) == 1
        assert not any("SELECT * FROM review_queue WHERE id =" in sql for sql in reads)
    finally:
        plugin.dispose()


def test_count_window_and_profile_share_one_visibility_pass(service):
    store = service.store
    seed(store, ROOM, "a", 9)
    seed(store, ROOM, "b", 1)
    seed(store, OTHER, "a", 7)
    store.execute("UPDATE learning_traits SET updated_at=123")
    calls = []

    def checked(*args):
        calls.append(args[1])
        return trait_sources._visible(*args)

    store._ensure().create_function("learning_source_visible", 10, checked, deterministic=True)
    traits = store.traits
    page = traits.paginate_traits(ROOM, offset=1, limit=2, persona_id="p", query="茶", member_id="a")
    assert page["total"] == len(calls) == 9
    assert [item["trait_key"] for item in page["items"]] == ["茶7", "茶6"]
    calls.clear()
    slim = traits.list_member_profiles(ROOM, limit=1, include_traits=False)
    assert len(calls) == 10 and slim["total"] == 2
    item, = slim["items"]
    assert item["trait_count"] == 9 and [t["trait_key"] for t in item["preferences"]] == [f"茶{i}" for i in range(8, 2, -1)]
    assert "traits" not in item
    full = traits.list_member_profiles()
    assert [(item["umo"], len(item["traits"])) for item in full["items"]] == [(ROOM, 9), (OTHER, 7), (ROOM, 1)]
    for method, total in ((traits.paginate_traits, 10), (traits.list_member_profiles, 2)):
        assert method(ROOM, offset=20) == {"total": total, "items": [], "offset": 20, "limit": 50}
        assert method("missing")["total"] == 0


def test_member_page_batches_queries_and_preserves_per_member_event_windows(service):
    store = service.store
    ids = [str(i) for i in range(50)]
    turns = [seed(store, ROOM, uid, 0) for uid in ids]
    parts = [{"uid": uid, "role": 1} for uid in ids] + [{"uid": "0", "role": 3}]
    for i in range(260):
        service.cstore.add_event(ChronicleEvent(
            ROOM, "dispute" if i == 259 else "activity", "测试", "测试", participants=parts,
            event_at=1+i, positive=i != 258, evidence_ids=[turns[i % 50].id],
        ))
    statements = []
    db = store._ensure()
    db.set_trace_callback(statements.append)
    profiles = store.traits.list_member_profiles(ROOM)["items"]
    service.grade_member_page(profiles)
    db.set_trace_callback(None)
    assert len(profiles) == 50
    assert sum("FROM chronicle_events" in sql for sql in statements) == 1
    assert sum("SELECT * FROM evidence WHERE" in sql for sql in statements) == 1
    assert all(p["event_count"] == 198 for p in profiles)
    assert [p["points"] for p in profiles] == [198 * 6] + [198 * 2] * 49


@pytest.mark.parametrize("change", ["hide", "exclude", "revoke", "move", "edit", "digest", "hide_event"])
def test_batch_grades_match_individual_live_sources_and_rooms(service, change):
    store, repo = service.store, service.cstore
    for room in (OTHER, ROOM):
        turn = seed(store, room, "a", 0)
        seed(store, room, "b", 0)
        event = repo.add_event(ChronicleEvent(
            room, "activity", "测试", "测试", evidence_ids=[turn.id, turn.id], importance=3,
            participants=[{"uid": "a", "role": 1}, {"uid": "b", "role": 3}],
        ))
    if change == "hide":
        repo.hide_target(ROOM, "member", "b")
    elif change == "exclude":
        store.execute("INSERT INTO chronicle_exclusions VALUES(?,?)", (ROOM, "b"))
    elif change == "revoke":
        store.execute("UPDATE evidence SET metadata_json=? WHERE id=?", ('{"recalled":true}', turn.id))
    elif change == "move":
        store.execute("UPDATE evidence SET umo=? WHERE id=?", (OTHER, turn.id))
    elif change == "edit":
        store.execute("UPDATE evidence SET text='新内容' WHERE id=?", (turn.id,))
    elif change == "digest":
        store.execute("UPDATE chronicle_events SET source_digest='bad' WHERE id=?", (event.id,))
    else:
        repo.hide_target(ROOM, "event", str(event.id))
    profiles = store.traits.list_member_profiles()["items"]
    service.grade_member_page(profiles)
    for profile in profiles:
        grade = service.evaluate_member_tier(profile["umo"], profile["member_id"])
        assert profile["points"] == grade["points"]
        assert profile["event_count"] == grade["event_count"]
        assert profile["biography_tier"] == grade["tier"]
        if profile["umo"] == OTHER:
            assert profile["points"] > 0


@pytest.mark.parametrize("path", ["traits", "members"])
def test_readers_allow_concurrent_hide_and_discard_stale_snapshot(tmp_path, monkeypatch, path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    entered, resume = Event(), Event()
    try:
        seed(plugin.store, ROOM, "a", 1)
        original = trait_sources._visible

        def slow(*args):
            entered.set()
            assert resume.wait(5)
            return original(*args)

        monkeypatch.setattr(trait_sources, "_visible", slow)
        with ThreadPoolExecutor(2) as pool:
            page = pool.submit(asyncio.run, hub.panel.dispatch("GET", f"{API_PREFIX}/{path}", query={"umo": ROOM}))
            try:
                assert entered.wait(5)
                writer = pool.submit(plugin.runtime.chronicle_store.hide_target, ROOM, "member", "a")
                assert writer.result(3) > 0
            finally:
                resume.set()
            refreshed = page.result(5)
        if path == "traits":
            assert refreshed["total"] == 0 and not refreshed["items"]
        else:
            item, = refreshed["items"]
            assert item["hidden"] and not item["trait_count"] and not item["preferences"]
    finally:
        plugin.dispose()


@pytest.mark.parametrize("scope", [ROOM, ""])
def test_hide_between_profile_and_grade_invalidates_whole_page(tmp_path, monkeypatch, scope):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        seed(plugin.store, ROOM, "a", 1)
        chronicle = plugin.runtime.chronicle_service
        grade = chronicle.grade_member_page

        def hide_once(items):
            if not items[0]["hidden"]:
                chronicle.cstore.hide_target(ROOM, "member", "a")
            grade(items)

        monkeypatch.setattr(chronicle, "grade_member_page", hide_once)
        page = asyncio.run(hub.panel.dispatch("GET", f"{API_PREFIX}/members", query={"umo": scope}))
        item, = page["items"]
        assert item["hidden"] and not item["trait_count"] and not item["preferences"]
    finally:
        plugin.dispose()


def test_standard_reply_final_privacy_check_runs_off_the_event_loop(tmp_path, monkeypatch):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    calls = []

    def capture(*args):
        def check():
            calls.append(get_ident())
            return True
        return check

    monkeypatch.setattr(source_verification, "capture", capture)
    try:
        ctx = ReplyContext(umo=ROOM, group_id="21", sender_id="a", trigger_text="喝茶吗", persona_id="p")
        asyncio.run(plugin.runtime._before_reply_context(ctx))
        assert calls and get_ident() not in calls
    finally:
        plugin.dispose()
