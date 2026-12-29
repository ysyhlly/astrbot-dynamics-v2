"""Offline reproductions for World 2.6 with real SDK and SQLite bindings."""
import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from chat_dynamics.sdk import ReplyContext, get_hub, register_extension, reset_hub
from chat_dynamics.services.platform_send import DeliveryUncertain
from dynamics_world.models import HorizonCandidate, ReadingNote
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.life_options import inspect_world

ROOM = "q:GroupMessage:42"
PM = "q:FriendMessage:7"
PID = "alice"
run = asyncio.run


@pytest.fixture
def world(tmp_path):
    reset_hub()
    runtime = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    yield runtime
    runtime.dispose()
    reset_hub()


def context(world, umo=ROOM, tier="full", sender="7", pid=PID):
    private = "FriendMessage" in umo
    gid = "" if private else umo.split(":")[-1]
    ctx = ReplyContext(umo, gid, pid, "最近看了什么视频", sender_id=sender, sender_name="Bob",
                       extra={"is_private": private, "context_tier": tier})
    run(world.before_reply_context(ctx))
    return "\n".join(ctx.system_blocks)


def test_disabled_install_restart_and_failed_setup(tmp_path, monkeypatch):
    hub = reset_hub()
    db = tmp_path / "restart.db"
    first = DynamicsWorldRuntime(db_path=db, config={"enabled": False})
    first.config_service.update({"enabled": True})
    first.dispose()
    second = DynamicsWorldRuntime(db_path=db)
    second.config_service.update({"enabled": False})
    second.dispose()
    third = DynamicsWorldRuntime(db_path=db)
    assert not context(third)
    third.config_service.update({"enabled": True})
    assert "world_now" in context(third)
    third.dispose()
    monkeypatch.setattr(DynamicsWorldRuntime, "_bind_hooks", lambda _: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        DynamicsWorldRuntime(db_path=db)
    assert not hub.get_capabilities_payload()["plugins"]


@pytest.mark.parametrize("fields", [{"group_id": "42", "umo": ROOM}, {"group_id": ROOM}])
def test_group_questions_and_explicit_scope(world, fields):
    api = world.api.horizons_api
    run(api.mutate_discussion(body={"persona_id": PID, "topic": "group", "question": "ROOMONLY",
                                    **fields}))
    assert "ROOMONLY" in context(world)
    for other in (PM, "q:GroupMessage:99", "other:GroupMessage:42"):
        assert "ROOMONLY" not in context(world, other)
        assert "ROOMONLY" not in world.commands.tool_query_horizons_topics(persona_id=PID, umo=other)
    assert run(api.list_discussions(params={"persona_id": PID}))["data"]["items"]


def test_muted_notes_do_not_reenter_through_events_or_tools(world):
    world.config_service.update({"horizons_sessions": [ROOM], "allow_same_provider_for_review": True})
    clip = world.horizons.add_clipping(PID, title="TIDE", text="TIDE")
    get_hub().llm.bind_chat(AsyncMock(side_effect=[json.dumps({"digest": "TIDE", "reflection": "TIDE"}),
                                                  '{"verdict":"approve"}']))
    result = run(world.horizons.run_idle_reading_cycle(PID, candidate_id=clip["candidate_id"], force=True))
    assert result["note"]["review_state"] == "approved"
    assert "TIDE" in context(world)
    world.commands.cmd_horizons_opt_out(scope_key=ROOM, text="tide")
    for room in (ROOM, "q:GroupMessage:99"):
        assert "TIDE" not in context(world, room)
        assert "TIDE" not in world.commands.tool_query_horizons_topics(persona_id=PID, umo=room)
        decision = SimpleNamespace(umo=room, persona_id=PID, text="TIDE", context_blocks={})
        run(world.before_decision_context(decision))
        assert "TIDE" not in str(decision.context_blocks)


def test_gift_scope_and_sender(world):
    world.commands.tool_receive_gift_or_item(umo=PM, sender_id="7", sender_name="Alice", title="GIFT",
                                             persona_id=PID, message="PERSONAL")
    assert "PERSONAL" in context(world, PM)
    assert "PERSONAL" not in context(world, PM, sender="8")
    assert "GIFT" not in context(world)
    assert "Alice" not in world.commands.tool_get_world_state(persona_id=PID, umo=ROOM, sender_id="8")


def test_embedded_book_never_becomes_global_by_deletion(world):
    card = world.worldbook.save_card({"spec": "chara_card_v2", "data": {"persona_id": PID, "name": "A",
        "character_book": {"entries": [{"constant": True, "content": "PRIVATE_LORE"}]}}})
    assert "PRIVATE_LORE" in context(world)
    assert "PRIVATE_LORE" not in context(world, pid="bob")
    world.store.delete_card(card["id"])
    assert "PRIVATE_LORE" not in context(world, pid="bob")
    book = world.store.get_worldbook(card["linked_book_id"])
    assert book.origin == "embedded" and not book.enabled
    world.worldbook.save_worldbook({**book.to_dict(), "make_public": True, "enabled": True})
    assert "PRIVATE_LORE" in context(world, pid="bob")


def test_disabled_freezes_claim_and_rechecks(world):
    note = world.store.save_note(ReadingNote(persona_id=PID, title="book"))
    world.horizons._materialize_approved_proposal(PID, note, {"discussion_questions": [{"question": "Idea?"}]},
                                                   group_id="42", target_umo=ROOM)
    api = world.api.autonomy_api
    iid = api.intents.list(PID)[0]["intent_id"]
    body = {"persona_id": PID, "for_autonomy": True, "intent_id": iid, "umo": ROOM, "group_id": "42"}
    world.config_service.update({"enabled": False})
    assert not run(api.list_intents(params=body))["data"]["items"]
    assert not run(api.get_state(params=body))["ok"]
    assert not run(api.mutate_intent(body={**body, "action": "claim"}))["ok"]
    world.config_service.update({"enabled": True})
    assert run(api.mutate_intent(body={**body, "action": "claim"}))["ok"]
    world.config_service.update({"enabled": False})
    assert not run(api.mutate_intent(body={**body, "action": "check"}))["ok"]
    assert run(api.mutate_intent(body={**body, "action": "mark_sent"}))["ok"]


@pytest.mark.parametrize("tier", ["minimal", "standard", "full"])
def test_card_toggle(world, tier):
    world.worldbook.save_card({"persona_id": PID, "name": PID, "group_addendum": "SAMPLE", "scenario": "ABC"})
    assert "SAMPLE" in context(world, tier=tier)
    world.config_service.update({"worldbook_enabled": False})
    assert "SAMPLE" not in context(world, tier=tier) and "world_scene" not in context(world, tier=tier)


@pytest.mark.parametrize("verdict", ["approved", "rejected"])
def test_pending_review_survives_prune(world, verdict):
    world.config_service.update({"horizons_review_mode": "human", "active_candidate_limit": 50})
    for i in range(51):
        item = world.store.upsert_candidate(HorizonCandidate(persona_id=PID, title="book", source_id="test",
            external_id=str(i), content_ready=True, full_text="TIDE", published_at=10000 + i))
        if not i:
            first = item.candidate_id
    api = world.api.horizons_api
    result = run(api.mutate_candidate(body={"persona_id": PID, "candidate_id": first, "action": "read_now"}))
    note = result["data"]["note"]
    assert note["review_state"] == "pending_review" and world.store.get_candidate(first)
    reviewed = run(api.mutate_notes(body={"action": "review", "persona_id": PID, "note_id": note["note_id"], "state": verdict}))
    assert reviewed["data"]["review_state"] == verdict


def test_highlight_uncertain_delivery_never_becomes_pending(world):
    world.config_service.update({"snapshot_enabled": False})
    world.clock.transition(PID, state="awake", quiet_hours="off")
    ids = []

    async def dispatch(body, before_group_segment):
        ids.append(body["business_id"])
        assert await before_group_segment()
        world.clock.transition(PID, state="sleep")
        assert not await before_group_segment()
        raise DeliveryUncertain("no receipt")

    fake = register_extension("test", "1.0.0")
    fake.register_api("POST", "/api/dynamics/core/outreach/dispatch", dispatch)
    result = run(world.snapshot.maybe_share_highlight(PID, highlight_kind="weather_shift", highlight_text="rain",
                                                      target_umo=ROOM, group_id="42"))
    assert ids == [result["business_id"]] and result["reason"] == "unconfirmed"
    assert world.store.list_postcards(PID)[0]["delivery_status"] == "unconfirmed"
    assert not world.store.list_outreach(PID)


def test_geo_races_and_backoff(world, monkeypatch):
    geo = world.geo_weather
    geo.geo_provider = "osm"

    async def move(*args):
        geo.configure_real_map(PID, city="New", latitude=22, longitude=113)
        return []

    monkeypatch.setattr(geo, "_fetch_osm_pois", move)
    assert run(geo.refresh_nearby_pois(PID, force=True))["city"] == "New"
    monkeypatch.setattr(geo, "_fetch_osm_pois", AsyncMock(return_value=[]))
    run(geo.refresh_nearby_pois(PID, force=True))
    assert not geo.needs_poi_refresh(PID)
    geo.configure_weather(PID, mode="open_meteo")

    async def switch(*args):
        geo.configure_weather(PID, mode="simulated")
        return {"mode": "open_meteo"}

    monkeypatch.setattr(geo, "_fetch_open_meteo", switch)
    assert run(geo.get_weather(PID))["mode"] == "simulated"
    geo.configure_weather(PID, mode="open_meteo")
    request = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(geo, "_fetch_open_meteo", request)
    run(geo.get_weather(PID))
    assert not geo.get_weather_cached(PID)[1]
    run(geo.get_weather(PID))
    assert request.await_count == 1
    run(geo.get_weather(PID, force_refresh=True))
    assert request.await_count == 2


def test_video_template_legacy_url_and_empty_queue(world):
    panel = get_hub().panel
    root = "/api/dynamics/world/horizons/"
    payload = run(panel.dispatch("GET", root + "templates"))["data"]["items"]
    template = next(t for t in payload if t["template_id"] == "video_media")
    assert any(f["name"] == "items" and f["required"] for f in template["fields"])
    body = {"persona_id": PID, "name": "video", "source_kind": "video_media"}
    for items in ([], [{}], [None]):
        with pytest.raises(ValueError, match="至少一条"):
            run(panel.dispatch("POST", root + "sources", body={**body, "config": {"items": items}}))
    url = "https://example.org/video"
    cfg = {**template["default_config"], "url": url}
    result = run(panel.dispatch("POST", root + "sources", body={**body, "config": cfg}))
    assert result["data"]["config"]["items"][0]["url"] == url
    assert run(world.horizons.poll_persona_sources(PID, force=True))["inserted"] == 1
    assert world.store.list_candidates(PID)[0].url == url


def test_poll_outcome_counts_and_single_source_retry(world, monkeypatch):
    h = world.horizons
    sid = h.add_source(PID, source_kind="clippings", name="clip")["source_id"]
    h.add_source(PID, source_kind="clippings", name="other")
    responses = [{"items": [{"external_id": "id", "title": title}]} for title in ("a", "a", "b")]
    responses += [{"status": "error:http_503"}, {"status": "rate_limited", "cooldown_until": time.time() + 600}]
    monkeypatch.setattr(h._adapter_for("builtin:clippings"), "poll", AsyncMock(side_effect=responses))
    for expected in ("inserted", "duplicate", "updated", "failed", "backoff"):
        result = run(h.poll_persona_sources(PID, force=True, source_id=sid))
        assert result[expected] == 1 and result["polled"] == 1
        assert result["ingested"] == int(expected == "inserted")
        assert bool(result["errors"]) == (expected in {"failed", "backoff"})


def test_private_recommendation_and_confirmation(world):
    world.config_service.update({"horizons_review_mode": "human"})
    world.commands.cmd_anli(text="PRIVATE_SOURCE", group_id="", umo=PM, sender_id="7", persona_id=PID)
    api = world.api.horizons_api
    note = run(world.horizons.run_idle_reading_cycle(PID, force=True, group_id="42", target_umo=ROOM))["note"]
    body = {"persona_id": PID, "note_id": note["note_id"]}
    run(api.mutate_notes(body={**body, "action": "review", "state": "approved"}))
    assert "PRIVATE_SOURCE" not in context(world)
    assert "PRIVATE_SOURCE" in context(world, PM)
    assert "PRIVATE_SOURCE" not in context(world, PM, sender="8")
    assert not world.store.list_interests(PID)
    assert not world.store.list_outreach(PID)
    with pytest.raises(ValueError):
        run(api.mutate_notes(body={**body, "action": "publish"}))
    run(api.mutate_notes(body={**body, "action": "publish", "confirm_public": True}))
    assert "PRIVATE_SOURCE" in context(world)


def test_old_unscoped_submission_remains_quarantined_after_restart(world):
    world.commands.cmd_anli(text="LEGACY_NOTE", sender_id="7", persona_id=PID)
    result = run(world.horizons.run_idle_reading_cycle(PID, force=True))["note"]
    world.horizons.review_note(PID, result["note_id"], state="approved")
    path = world.store.db_path
    world.store.execute("DROP TABLE reading_visibility")
    world.dispose()
    reopened = DynamicsWorldRuntime(db_path=path)
    try:
        note = reopened.store.get_note(PID, result["note_id"])
        assert note.visibility == "unconfirmed"
        assert "LEGACY_NOTE" not in context(reopened, PM)
        assert "LEGACY_NOTE" not in context(reopened)
        assert reopened.store.fetchone("PRAGMA quick_check")["quick_check"] == "ok"
    finally:
        reopened.dispose()


def test_expired_invites_and_peer_filtering(world):
    sub = world.subsystems
    world.clock.transition(PID, quiet_hours="off")
    sub.upsert_resident(PID, {"resident_id": "r1", "name": "resident"})
    ts = time.time()
    sub.create_invitation(PID, {"guest": "r1", "scheduled_at": ts + 3600})
    assert "life_invite" not in inspect_world(world.clock, sub, PID, ts)[1]
    assert "life_invite" in inspect_world(world.clock, sub, PID, ts + 86400)[1]
    sub.upsert_resident(PID, {"resident_id": "r2", "name": "another"})
    for delay in (0, 7 * 86400, 90 * 86400):
        assert inspect_world(world.clock, sub, PID, ts + delay)[1]["life_invite"].target["resident_id"] == "r2"


def test_book_eligibility_and_recheck(world):
    ts = datetime(2026, 5, 13, 9, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    book = {"book_id": "b", "title": "BOOK", "total_chapters": 2, "chapter_index": 1}
    world.store.save_book(PID, book)
    assert "BOOK" in str(world.clock.advance_tick(PID, now=ts)[0].daily_plan)
    for status in ("dropped", "paused", "finished"):
        world.store.save_book(PID, {**book, "status": status})
        assert not world.clock._active_book_titles(PID)
        assert "BOOK" not in str(world.clock.advance_tick(PID, now=ts + 60)[0].daily_plan)


@pytest.mark.parametrize("zone,day", [("Asia/Shanghai", "2026-12-01"), ("America/New_York", "2026-03-08"),
                                      ("America/New_York", "2026-11-01")])
def test_offline_and_live_agree_across_quiet_boundaries(world, zone, day):
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(zone))
    end = start.replace(hour=8)
    results = []
    for pid, step in (("live", 600), ("offline", int(end.timestamp() - start.timestamp()))):
        state = world.clock.get_state(pid)
        state.timezone = zone
        state.body = {"settled_at": start.timestamp(), "energy": 25, "satiety": 70, "hydration": 70}
        world.store.save_clock(state)
        for t in range(int(start.timestamp()) + step, int(end.timestamp()) + 1, step):
            state, _ = world.clock.advance_tick(pid, now=t)
        results.append([state.body[k] for k in ("energy", "satiety", "hydration")])
    assert results[0] == pytest.approx(results[1])
    assert results[1][0] == 100


def test_timezone_change_preserves_absolute_events_and_future_wall_times(world):
    start = datetime(2026, 12, 1, 9, tzinfo=ZoneInfo("Asia/Shanghai"))
    ts = start.timestamp()
    world.clock.advance_tick(PID, now=ts)
    world.clock.record_event(PID, kind="test", title="past", now=ts-7200)
    world.works_schedule.mutate_schedule(PID, action="upsert", item={
        "id": "later", "date": "2026-12-01", "start_label": "16:10", "end_label": "16:50", "activity": "约见",
    })
    world.clock.transition(PID, timezone="UTC", now=ts)
    state, _ = world.clock.advance_tick(PID, now=ts + 60)
    expected = start.replace(hour=16, minute=10, tzinfo=ZoneInfo("UTC")).timestamp()
    assert next(s for s in state.daily_plan if s["id"] == "later")["start"] == expected
    assert world.store.list_life_events(PID, kind="test")[0]["occurred_at"] == ts - 7200


def test_same_date_new_zone_and_chapter_scope(world):
    ts = datetime(2026, 12, 1, 9, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    state, _ = world.clock.advance_tick(PID, now=ts)
    initial = state.daily_plan[0]["start"]
    world.config_service.update({"timezone": "UTC"})
    state, _ = world.clock.advance_tick(PID, now=ts + 60)
    assert state.plan_timezone == "UTC" and state.daily_plan[0]["start"] == initial + 8 * 3600
    world.store.save_book(PID, {"book_id": "b", "title": "Book", "total_chapters": 1,
                                "chapters": [{"label": "One", "text": "body"}]})
    api = world.api.horizons_api
    for endpoint in (api.list_book_chapters, api.get_book_chapter):
        with pytest.raises(KeyError):
            run(endpoint(params={"book_id": "b", "persona_id": "bob"}))
        assert run(endpoint(params={"book_id": "b", "persona_id": PID}))["ok"]
