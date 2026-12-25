"""T01/T03/T05/T06. Exercise the SDK hooks, command handlers and panel with local fixtures."""

import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from steam_monitor.models import ActiveSession, PlayerStatus
from steam_monitor.runtime import CORE_OUTREACH_DISPATCH_PATH, SteamMonitorRuntime
from steam_monitor.services.steam_parsers import derive_scoped_group_id
from steam_monitor.store import SteamStore
from steam_monitor.store.subscriptions import GroupFullError

from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub

A, B = "76561198010000001", "76561198010000002"
G = "bot1:42"
PATH = "/api/dynamics/steam/bindings"


def event(sender="77", group="42", adapter="bot1"):
    return SimpleNamespace(
        unified_msg_origin=f"{adapter}:GroupMessage:{sender}_{group}",
        get_group_id=lambda: group,
        get_sender_id=lambda: sender,
        get_sender_name=lambda: f"member-{sender}",
    )


@pytest.fixture
def rt(tmp_path):
    reset_hub()
    runtime = SteamMonitorRuntime(tmp_path, {"notify_send_image": False})
    runtime.start()
    runtime.client._get_json = AsyncMock(side_effect=AssertionError("unexpected network operation"))
    runtime.client.get_game_name = AsyncMock(return_value="CS2")
    try:
        yield runtime
    finally:
        runtime.stop()
        reset_hub()


def test_member_sessions_share_monitor_and_keep_delivery_umo(rt):
    core = register_extension("chat_dynamics", "2.0.0", official=True, api_prefix="/api/dynamics/core")
    sender = AsyncMock(return_value={"sent": True})
    core.register_api("POST", CORE_OUTREACH_DISPATCH_PATH, sender)
    alice, bob = event(), event("88")

    async def run():
        for user, sid, name in ((alice, A, "Alpha"), (bob, B, "Beta")):
            assert (await rt.commands.dispatch(user, f"绑定 {sid} {name}"))["ok"]
            assert derive_scoped_group_id(user.unified_msg_origin) == G
        assert [g.group_id for g in rt.store.list_group_settings()] == [G]
        for user in (alice, bob):
            result = await rt.commands.dispatch(user, "列表")
            assert result["count"] == 2 and "Alpha" in result["text"] and "Beta" in result["text"]
        await rt.commands.dispatch(alice, "off", is_admin=True)
        assert rt.store.list_monitored_steam_ids() == []
        await rt.commands.dispatch(bob, "on", is_admin=True)
        rt.config["steam_api_key"] = "fixture"
        rt.client.get_player_summaries = AsyncMock(return_value=(
            {sid: PlayerStatus(sid, "Name", game_id="730") for sid in (A, B)}, set(),
        ))
        assert (await rt.poller.poll_once())["playing_count"] == 2
        assert sender.await_count == 2
        for call in sender.await_args_list:
            assert call.kwargs["body"]["group_id"] == "42"
            assert call.kwargs["body"]["umo"] == bob.unified_msg_origin
        assert alice.unified_msg_origin == "bot1:GroupMessage:77_42"
        assert bob.unified_msg_origin == "bot1:GroupMessage:88_42"

    try:
        asyncio.run(run())
    finally:
        core.dispose()


def test_migrate_split_groups_on_existing_sdk_database(tmp_path):
    path = tmp_path / "steam.db"
    store = SteamStore(path)
    store.init()
    for sid in (A, B):
        store.upsert_binding(sid)
    store.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE _sdk_schema_meta SET value = '1' WHERE key = 'schema_version'")
        for i, (uid, sid) in enumerate((("77", A), ("88", B))):
            key = f"bot1:{uid}_42"
            conn.execute("INSERT INTO group_settings(group_id,notify_session,monitor_enabled,achievement_enabled,"
                         "rank_push_enabled,rank_push_global,updated_at) VALUES (?, ?, ?, 1, 1, 0, ?)",
                         (key, f"bot1:GroupMessage:{uid}_42", i, 10 + i))
            conn.execute("INSERT INTO group_players VALUES (?, ?, ?)", (key, sid, i))
            conn.execute("INSERT INTO push_routes VALUES (?, ?, ?)", (A, key, 100 + i))
        conn.execute("INSERT INTO group_players VALUES ('bot1:88_42', ?, 9)", (A,))
        conn.execute("INSERT INTO group_players VALUES ('bot2:77_42', 'other', 2)")
        conn.execute("INSERT INTO kv_meta VALUES ('rank_push_last_day:bot1:77_42','2026-12-13', 1)")
        conn.execute("INSERT INTO kv_meta VALUES ('rank_push_attempt:bot1:88_42','2026-12-14:pending', 2)")
    conn.close()
    for _ in range(2):
        store.init()
        try:
            assert [g.group_id for g in store.list_group_settings()] == [G, "bot2:42"]
            assert store.list_group_players("bot1:77_42") == [A, B]
            assert store.list_group_players("bot2:42") == ["other"]
            assert store.get_group_settings(G).notify_session == "bot1:GroupMessage:88_42"
            assert not store.get_group_settings(G).monitor_enabled
            assert store.get_kv(f"rank_push_last_day:{G}") == "2026-12-13"
            assert store.get_kv(f"rank_push_attempt:{G}") == "2026-12-14:pending"
            assert store.fetchall("SELECT target_group_id, created_at FROM push_routes") == [
                {"target_group_id": G, "created_at": 100},
            ]
        finally:
            store.close()


@pytest.mark.parametrize("stored, dest, known", [
    (G, "", True), ("42", "bot1:GroupMessage:77_42", True), ("42", "", False),
    ("42", "bot1:FriendMessage:42", False), ("42", "bot1:GroupMessage:99", False),
])
def test_adapter_does_not_fall_through_to_other_or_unattributed_records(rt, stored, dest, known):
    now = time.time()
    rt.store.upsert_binding(A, qq_id="77", nickname="Alpha", group_id=stored)
    # Simulate a v1 supplement adding bare rows while the database is open.
    rt.store.execute("UPDATE group_settings SET notify_session=? WHERE group_id=?", (dest, stored))
    rt.store.upsert_active_session(ActiveSession(A, "730", "CS2", now - 60, last_seen_at=now))
    rt.store.record_play_session(steam_id=A, game_id="730", game_name="CS2", started_at=now-1200, ended_at=now-600)
    rt.store.upsert_binding(B, nickname="Unknown", group_id=stored)
    assert rt.store.resolve_group_id("42", preferred_adapter="bot2") == "bot2:42"

    async def check(adapter, visible):
        umo = f"{adapter}:GroupMessage:77_42"
        decision = SimpleNamespace(umo=umo, group_id="42", extra={}, context_blocks={})
        reply = ReplyContext(umo, "42", "p", "大家在玩什么游戏")
        await rt.before_decision_context(decision)
        await rt.before_reply_context(reply)
        assert bool(decision.context_blocks) == bool(reply.system_blocks) == visible
        assert bool(rt.poller.build_context_block("42", umo)) == visible
        result = await rt.commands.tool_query_steam_playing(group_id="42", umo=umo)
        assert result["scope_group"] == f"{adapter}:42"
        assert result["playing_count"] == result["unknown_count"] == int(visible)
        assert bool(result["recent_sessions"]) == visible
        assert bool(rt.library._list_candidate_bindings(f"{adapter}:42")) == visible
        assert (await rt.library.resolve_member("我", group_id="42", umo=umo, sender_id="77"))[0] == (A if visible else None)
        assert (await rt.library.resolve_member(A, group_id="42", umo=umo))[1] == ("Alpha" if visible else A)

    asyncio.run(check("bot2", False))
    asyncio.run(check("bot1", known))


@pytest.mark.parametrize("reverse", [True, False])
def test_group_scoped_qq_default_and_ambiguous_account(rt, monkeypatch, reverse):
    rt.config["steam_api_key"] = "fixture"
    for sid, name, gid in ((A, "Alpha", G), (B, "Beta", "bot1:99")):
        rt.store.upsert_binding(sid, qq_id="77", nickname=name, group_id=gid)
        rt.store.record_achievement_events(steam_id=sid, player_name=name, game_id="730", game_name="CS2",
                                           achievements=[{"apiname": name}])
    before = rt.store.get_binding(A).updated_at
    initial_links = rt.store.poll_subscriptions

    def links(steam_id=""):
        result = initial_links(steam_id)
        return dict(reversed(list(result.items()))) if reverse else result

    monkeypatch.setattr(rt.store, "poll_subscriptions", links)

    async def summaries(sids):
        if len(sids) == 2:
            assert sids == ([B, A] if reverse else [A, B])
        return {sid: PlayerStatus(sid, "synced", game_id="730") for sid in sids}, set()

    rt.client.get_player_summaries = summaries
    rt.client.get_owned_games = AsyncMock(return_value=(0, []))
    rt.client.get_recently_played_games = AsyncMock(return_value=[])

    async def run():
        await rt.poller.poll_once(notify=False, now=1000)
        assert rt.store.get_binding(A).updated_at == before
        assert rt.store.get_binding(A).profile_synced_at == 1000
        for group, sid, label in (("42", A, "Alpha"), ("99", B, "Beta")):
            ev = event(group=group)
            for command in ("状态", "成就", "状态 [At:77]", "成就 [At:77]", "状态 @77", "成就 @77"):
                assert label in (await rt.commands.dispatch(ev, command))["text"]
            lib = await rt.library.get_player_library("我", group_id=group, umo=ev.unified_msg_origin, sender_id="77")
            assert lib["steam_id"] == sid
        assert "Beta" not in (await rt.commands.dispatch(event(), f"成就 {B}"))["text"]
        assert (await rt.commands.dispatch(event(), "解绑"))["ok"]
        assert not rt.store.list_group_players(G) and rt.store.list_group_players("bot1:99") == [B]
        rt.store.upsert_binding(A, qq_id="77", group_id="bot1:99")
        ev = event(group="99")
        for command in ("状态", "成就", "解绑"):
            reply = await rt.commands.dispatch(ev, command)
            assert not reply["ok"] and "指定" in reply["text"]
        for target in ("我", "77", "@77"):
            sid, _, error = await rt.library.resolve_member(target, group_id="99", umo=ev.unified_msg_origin, sender_id="77")
            assert not sid and "指定" in error
        assert len(rt.store.list_group_players("bot1:99")) == 2
        assert (await rt.commands.dispatch(ev, f"解绑 {A}"))["ok"]
        assert rt.store.list_group_players("bot1:99") == [B]

    asyncio.run(run())


@pytest.mark.parametrize("second_from_panel", [True, False])
def test_concurrent_chat_and_panel_respect_last_slot(rt, second_from_panel):
    rt.config.update(steam_api_key="fixture", max_group_size=1)

    async def run():
        pending, release = asyncio.Event(), asyncio.Event()

        async def summaries(sids):
            if sids == [A]:
                pending.set()
                await release.wait()
            return {sid: PlayerStatus(sid, "Name") for sid in sids}, set()

        rt.client.get_player_summaries = summaries
        a = asyncio.create_task(rt.commands.dispatch(event(), f"绑定 {A}"))
        await asyncio.wait_for(pending.wait(), 3)
        panel = rt.handle.panel
        try:
            if second_from_panel:
                result = await panel.dispatch("POST", PATH, body={"group_id": G, "steam_id": B})
                assert result["status"] == "ok"
            else:
                assert (await rt.commands.dispatch(event("88"), f"绑定 {B}"))["ok"]
        finally:
            release.set()
        rejected = await a
        assert not rejected["ok"] and "上限" in rejected["text"]
        with pytest.raises(ValueError, match="上限"):
            await panel.dispatch("POST", PATH, body={"group_id": G, "steam_id": A})
        assert rt.store.get_binding(A) is None
        assert rt.store.list_group_players(G) == [B]
        await panel.dispatch("POST", PATH, body={"group_id": G, "steam_id": B, "nickname": "updated"})
        assert rt.store.get_binding(B).nickname == "updated"

    asyncio.run(run())


def test_two_sqlite_connections_cannot_both_take_last_slot(rt):
    second = SteamStore(rt.store.db_path)
    second.init()
    gate = Barrier(2)

    def add(store, sid):
        gate.wait(timeout=5)
        try:
            store.upsert_binding(sid, group_id=G, max_group_size=1)
            return True
        except GroupFullError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(add, [rt.store, second], [A, B])) == [False, True]
        assert len(rt.store.list_group_players(G)) == len(rt.store.list_bindings_with_groups()) == 1
    finally:
        second.close()


def test_two_panel_inserts_cannot_both_take_last_slot_or_update_loser_profile(rt):
    rt.config.update(steam_api_key="fixture", max_group_size=1)
    rt.store.upsert_binding(A, nickname="unchanged", group_id="bot1:99")

    async def run():
        requests = []
        both_started, release_first = asyncio.Event(), asyncio.Event()

        async def summaries(sids):
            requests.extend(sids)
            if len(requests) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), 3)
            if sids == [A]:
                await asyncio.wait_for(release_first.wait(), 3)
            return {sid: PlayerStatus(sid, "Name") for sid in sids}, set()

        rt.client.get_player_summaries = summaries
        panel = rt.handle.panel
        first = asyncio.create_task(panel.dispatch(
            "POST", PATH, body={"group_id": G, "steam_id": A, "nickname": "should not persist"},
        ))
        try:
            second = await panel.dispatch("POST", PATH, body={"group_id": G, "steam_id": B})
            assert second["status"] == "ok"
        finally:
            release_first.set()
        with pytest.raises(ValueError, match="上限"):
            await first
        assert rt.store.list_group_players(G) == [B]
        assert rt.store.get_binding(A).nickname == "unchanged"
        assert rt.store.list_player_groups(A) == ["bot1:99"]

    asyncio.run(run())


def test_legacy_write_with_explicit_umo_never_uses_other_adapter(rt):
    rt.store.upsert_binding(A, group_id="bot1:42")
    rt.store.upsert_binding(B, group_id="42", notify_session="bot2:GroupMessage:88_42")
    assert rt.store.list_group_players("bot1:42") == [A]
    assert rt.store.list_group_players("bot2:42") == [B]
    assert not rt.store.list_group_players("42")
    rt.store.upsert_binding("third", group_id="99_42", notify_session="bot2:GroupMessage:99_42")
    assert set(rt.store.list_group_players("bot2:42")) == {B, "third"}


def test_member_merge_includes_only_proven_bare_aliases_and_preserves_standalone_keys(rt):
    for key, sid, dest in [
        ("42", A, "bot1:GroupMessage:42"),
        ("bot1:77_42", B, "bot1:GroupMessage:77_42"),
        ("99", "legacy", "bot1:GroupMessage:99"),
        ("45", "unknown", ""),
        ("bot1:77_45", "known", "bot1:GroupMessage:77_45"),
    ]:
        rt.store.execute("INSERT INTO group_settings(group_id,notify_session) VALUES (?,?)", (key, dest))
        rt.store.execute("INSERT INTO group_players VALUES (?, ?, 1)", (key, sid))
    rt.store.close()
    assert set(rt.store.list_group_players(G)) == {A, B}
    assert rt.store.list_group_players("bot1:45") == ["known"]
    assert rt.store.list_group_players("45") == ["unknown"]
    assert rt.store.list_group_players("bot2:45") == []
    assert rt.store.resolve_group_id("bot1:99") == "99"
    assert rt.store.list_group_players("bot2:99") == []


def test_non_qq_transport_and_private_umo_keep_their_own_scope(rt):
    for kind in ("GuildMessage", "ChannelMessage", "RoomMessage"):
        umo = f"{kind}:{kind}:77_42"
        group = derive_scoped_group_id(umo)
        assert group == f"{kind}:77_42"
        rt.store.upsert_binding(A, group_id=group, notify_session=umo)
        rt.store.close()
        assert rt.store.list_group_players(group) == [A]
        assert rt.store.list_group_players(f"{kind}:42") == []
    for kind in ("FriendMessage", "DirectMessage", "DM", "PrivateMessage"):
        assert not derive_scoped_group_id(f"bot1:{kind}:77_42", "42")
