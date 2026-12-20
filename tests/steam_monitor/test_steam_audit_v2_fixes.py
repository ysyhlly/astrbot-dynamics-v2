"""Comprehensive regression tests for STEAM-1 through STEAM-9 audit fixes."""

from __future__ import annotations

import asyncio
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from steam_monitor.main import SteamMonitorPlugin
from steam_monitor.models import ActiveSession, PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.html_render_cards import sanitize_http_url
from steam_monitor.services.html_renderer import SteamCardRenderer, render_card_with_pillow_fallback
from steam_monitor.services.poller import derive_scoped_group_id
from steam_monitor.services.state_machine import parse_rank_period

from chat_dynamics.sdk import get_hub, reset_hub


class _MockEvent:
    def __init__(
        self,
        umo: str,
        sender_id: str,
        sender_name: str = "测试用户",
        *,
        is_admin: bool = False,
        group_id: str | None = None,
    ) -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._is_admin = is_admin
        self._group_id = group_id

    def get_group_id(self) -> str:
        if self._group_id is not None:
            return self._group_id
        parts = self.unified_msg_origin.split(":")
        return parts[-1] if len(parts) == 3 else ""

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def is_admin(self) -> bool:
        return self._is_admin


def test_steam1_friend_message_scoping(tmp_path: Path) -> None:
    """STEAM-1: FriendMessage / private UMOs must never be treated as group IDs."""
    assert derive_scoped_group_id("bot1:FriendMessage:100555", "") == ""
    assert derive_scoped_group_id("bot1:FriendMessage:100555", "100555") == ""
    assert derive_scoped_group_id("bot1:PrivateMessage:200666", "200666") == ""
    assert derive_scoped_group_id("bot1:GroupMessage:1001", "1001") == "bot1:1001"
    assert derive_scoped_group_id("bot1:GroupMessage:1001", "") == "bot1:1001"

    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": ""})
    rt.start(start_poller=False)

    async def _run() -> None:
        # Seed a player in a real group so we verify DM doesn't leak group data
        sid_grp = "76561198000000101"
        rt.store.upsert_binding(sid_grp, qq_id="9001", nickname="群内玩家", group_id="bot1:1001")
        rt.store.upsert_active_session(
            ActiveSession(steam_id=sid_grp, game_id="730", game_name="CS2", started_at=time.time() - 300)
        )
        rt.store.record_achievement_events(
            steam_id=sid_grp,
            player_name="群内玩家",
            game_id="730",
            game_name="CS2",
            achievements=[{"apiname": "G1_ACH", "display_name": "群1私有成就"}],
        )

        # FriendMessage event whose get_group_id() even erroneously returns user ID
        ev_dm = _MockEvent("bot1:FriendMessage:100555", "100555", "私聊路人", is_admin=True, group_id="100555")

        # /steam 开关 rejected in FriendMessage (no fake group_settings row created)
        r_toggle = await rt.commands.dispatch(ev_dm, "开关 off", is_admin=True)
        assert r_toggle["ok"] is False and "群聊" in r_toggle["text"]
        assert all(g.group_id != "bot1:100555" for g in rt.store.list_group_settings())

        # /steam 绑定 in FriendMessage binds globally without polluting group_players / group_settings
        sid_dm = "76561198000000202"
        r_bind = await rt.commands.dispatch(ev_dm, f"绑定 {sid_dm} 私聊号")
        assert r_bind["ok"] is True
        assert rt.store.get_binding(sid_dm) is not None
        assert rt.store.list_group_players("bot1:100555") == []
        assert all(g.group_id != "bot1:100555" for g in rt.store.list_group_settings())

        # /steam 列表 / 游玩 / 统计 reject cleanly in DM without leaking group 1001
        r_list = await rt.commands.dispatch(ev_dm, "列表")
        assert r_list["ok"] is False and "群内玩家" not in r_list["text"]
        r_play = await rt.commands.dispatch(ev_dm, "游玩")
        assert r_play["ok"] is False and "群内玩家" not in r_play["text"]
        r_stats = await rt.commands.dispatch(ev_dm, "统计")
        assert r_stats["ok"] is False

        # Unbound DM user running /steam 成就 must not see Group 1's achievements
        ev_dm_unbound = _MockEvent("bot1:FriendMessage:888888", "888888", "陌生人", group_id="888888")
        r_ach = await rt.commands.dispatch(ev_dm_unbound, "成就")
        assert r_ach["ok"] is False and "群1私有成就" not in r_ach["text"]

        # Context injection in FriendMessage must stay empty
        assert rt.poller.build_context_block("100555", "bot1:FriendMessage:100555") == ""

        # Admin /steam alllist still works in DM
        r_all = await rt.commands.dispatch(ev_dm, "alllist", is_admin=True)
        assert r_all["ok"] is True and "群内玩家" in r_all["text"]

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_steam2_query_steam_playing_admin_gate_and_redaction(tmp_path: Path) -> None:
    """STEAM-2: query_steam_playing gates include_all by admin, redacts PII, and has Args docstring."""
    doc = SteamMonitorPlugin.query_steam_playing.__doc__ or ""
    assert "Args:" in doc and "include_all" in doc

    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": ""})
    rt.start(start_poller=False)

    plugin = SteamMonitorPlugin.__new__(SteamMonitorPlugin)
    plugin.runtime = rt

    sid1, sid2 = "76561198000000111", "76561198000000222"
    rt.store.upsert_binding(sid1, qq_id="100111", nickname="爱丽丝", group_id="bot1:1001")
    rt.store.upsert_binding(sid2, qq_id="200222", nickname="鲍勃", group_id="bot1:2002")
    now_ts = time.time()
    rt.store.upsert_active_session(
        ActiveSession(steam_id=sid1, game_id="730", game_name="CS2", started_at=now_ts - 600, last_seen_at=now_ts)
    )
    rt.store.upsert_active_session(
        ActiveSession(steam_id=sid2, game_id="570", game_name="Dota 2", started_at=now_ts - 900, last_seen_at=now_ts)
    )
    rt.store.record_play_session(
        steam_id=sid1, game_id="730", game_name="CS2", started_at=now_ts - 3600, ended_at=now_ts - 1800
    )
    rt.store.record_play_session(
        steam_id=sid2, game_id="570", game_name="Dota 2", started_at=now_ts - 3600, ended_at=now_ts - 1800
    )

    async def _run() -> None:
        # 1. Non-admin in group 1001 requesting include_all=True stays scoped to group 1001
        ev_member = _MockEvent("bot1:GroupMessage:1001", "100111", "爱丽丝", is_admin=False)
        res_member = await plugin.query_steam_playing(ev_member, include_all=True)
        assert res_member["ok"] is True
        assert res_member["scope_group"] == "bot1:1001"
        assert res_member["playing_count"] == 1
        assert res_member["playing"][0]["player_name"] == "爱丽丝"
        # PII / internal fields redacted from LLM tool output
        assert "qq_id" not in res_member["playing"][0]
        assert "groups" not in res_member["playing"][0]
        assert "steam_id" not in res_member["playing"][0]
        assert "steam_id" not in res_member["recent_sessions"][0]
        assert res_member["recent_sessions"][0]["player_name"] == "爱丽丝"
        assert "鲍勃" not in str(res_member)
        assert "200222" not in str(res_member)

        # 2. Non-admin in DM requesting include_all=True gets empty private scope (no cross-group leak)
        ev_dm = _MockEvent("bot1:FriendMessage:999999", "999999", "陌生人", is_admin=False)
        res_dm = await plugin.query_steam_playing(ev_dm, include_all=True)
        assert res_dm["scope_group"] == "private"
        assert res_dm["playing_count"] == 0 and res_dm["playing"] == [] and res_dm["recent_sessions"] == []

        # 3. Admin requesting include_all=True sees both groups, still with qq_id/groups/steam_id redacted
        ev_admin = _MockEvent("bot1:GroupMessage:1001", "999000", "Bot管理员", is_admin=True)
        res_admin = await plugin.query_steam_playing(ev_admin, include_all=True)
        assert res_admin["scope_group"] == "global"
        assert res_admin["playing_count"] == 2
        for p in res_admin["playing"]:
            assert "qq_id" not in p and "groups" not in p and "steam_id" not in p

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_steam3_unowned_qq_id_protection(tmp_path: Path) -> None:
    """STEAM-3: Non-admins cannot hijack or unbind accounts with empty qq_id (Web UI / migrated)."""
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": ""})
    rt.start(start_poller=False)

    sid = "76561198000000333"
    rt.store.upsert_binding(sid, qq_id="", nickname="面板托管号", group_id="bot1:1001")

    async def _run() -> None:
        ev_member_grp = _MockEvent("bot1:GroupMessage:1001", "555001", "普通群员", is_admin=False)
        ev_member_dm = _MockEvent("bot1:FriendMessage:555001", "555001", "普通群员", is_admin=False)
        ev_admin_grp = _MockEvent("bot1:GroupMessage:1001", "999000", "管理员", is_admin=True)

        # Non-admin /steam 绑定 cannot claim qq_id or overwrite nickname
        r_hijack = await rt.commands.dispatch(ev_member_grp, f"绑定 {sid} 恶意篡改", is_admin=False)
        assert r_hijack["ok"] is True
        b = rt.store.get_binding(sid)
        assert b is not None and b.qq_id == "" and b.nickname == "面板托管号"

        # Non-admin /steam 解绑 blocked in both group and DM
        r_unbind_grp = await rt.commands.dispatch(ev_member_grp, f"解绑 {sid}", is_admin=False)
        assert r_unbind_grp["ok"] is False and "管理员" in r_unbind_grp["text"]
        assert rt.store.get_binding(sid) is not None

        r_unbind_dm = await rt.commands.dispatch(ev_member_dm, f"解绑 {sid}", is_admin=False)
        assert r_unbind_dm["ok"] is False and "管理员" in r_unbind_dm["text"]
        assert rt.store.get_binding(sid) is not None

        # Admin CAN update and unbind unowned account
        r_admin_bind = await rt.commands.dispatch(ev_admin_grp, f"绑定 {sid} 管理员更新", is_admin=True)
        assert r_admin_bind["ok"] is True
        assert rt.store.get_binding(sid).nickname == "管理员更新"  # type: ignore[union-attr]

        r_admin_unbind = await rt.commands.dispatch(ev_admin_grp, f"解绑 {sid}", is_admin=True)
        assert r_admin_unbind["ok"] is True
        assert rt.store.get_binding(sid) is None

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_steam4_achievement_confirming_exit_baseline_and_dedup(tmp_path: Path) -> None:
    """STEAM-4: Keep achievement baseline across confirming_exit, update monotonically, and dedupe via DB."""
    reset_hub()
    sent: list[tuple[str, str, Path | str | None]] = []

    async def fake_send(dest: str, text: str, card: Path | str | None) -> None:
        sent.append((dest, text, card))

    rt = SteamMonitorRuntime(
        tmp_path,
        config={
            "steam_api_key": "K",
            "exit_debounce_seconds": 180,
            "enable_achievement_poll": True,
            "achievement_poll_interval_seconds": 30,
            "enable_game_start_notify": False,
            "enable_game_end_notify": False,
            "notify_send_image": False,
            "notify_send_text": True,
        },
        send_callback=fake_send,
    )
    rt.start(start_poller=False)
    sid = "76561198000000444"
    rt.store.upsert_binding(sid, nickname="成就猎人", group_id="bot1:1001", notify_session="bot1:GroupMessage:1001")

    state: dict[str, Any] = {"gid": "730", "achs": {"A1", "A2"}}

    async def fake_summaries(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        return (
            {
                s: PlayerStatus(
                    steam_id=s,
                    persona_name="Hunter",
                    personastate=1,
                    game_id=state["gid"],
                    game_name="CS2" if state["gid"] else None,
                )
                for s in sids
            },
            set(),
        )

    async def fake_gname(gid: str, fallback: str = "") -> str:
        return fallback or gid

    async def fake_achs(_s: str, _g: str) -> set[str]:
        return set(state["achs"])

    async def fake_schema(_g: str, lang: str = "schinese") -> dict[str, dict[str, Any]]:
        _ = lang
        return {
            "A2": {"apiname": "A2", "display_name": "旧成就A2", "global_percent": 50.0},
            "A3": {"apiname": "A3", "display_name": "新成就A3", "global_percent": 8.0},
        }

    rt.client.get_player_summaries = fake_summaries  # type: ignore[method-assign]
    rt.client.get_game_name = fake_gname  # type: ignore[method-assign]
    rt.client.get_player_achievements = fake_achs  # type: ignore[method-assign]
    rt.client.get_achievement_schema = fake_schema  # type: ignore[method-assign]

    async def _run() -> None:
        # Poll 1: initial baseline {"A1", "A2"} -> silent
        r1 = await rt.poller.poll_once(notify=True, now=1000.0)
        assert r1["achievements_unlocked"] == 0 and len(sent) == 0

        # Poll 2: transient exit -> confirming_exit MUST preserve baseline!
        state["gid"] = None
        await rt.poller.poll_once(notify=True, now=1060.0)
        assert (sid, "730") in rt.poller._ach_baselines

        # Poll 3: resumes within debounce with A3 unlocked -> A3 MUST be detected & notified!
        state["gid"] = "730"
        state["achs"] = {"A1", "A2", "A3"}
        r3 = await rt.poller.poll_once(notify=True, now=1120.0)
        assert r3["achievements_unlocked"] == 1
        assert len(sent) == 1 and "新成就A3" in sent[0][1]

        # Poll 4: partial Steam response drops A2 and A3 -> baseline MUST NOT shrink
        state["achs"] = {"A1"}
        r4 = await rt.poller.poll_once(notify=True, now=1200.0)
        assert r4["achievements_unlocked"] == 0
        assert rt.poller._ach_baselines[(sid, "730")] == {"A1", "A2", "A3"}

        # Poll 5: full Steam response returns A1/A2/A3 -> ZERO duplicate notification
        state["achs"] = {"A1", "A2", "A3"}
        r5 = await rt.poller.poll_once(notify=True, now=1260.0)
        assert r5["achievements_unlocked"] == 0 and len(sent) == 1

        # Poll 6: even if memory baseline was artificially shrunk, DB dedupe prevents re-notifying A3
        rt.poller._ach_baselines[(sid, "730")] = {"A1", "A2"}
        r6 = await rt.poller.poll_once(notify=True, now=1320.0)
        assert r6["achievements_unlocked"] == 0 and len(sent) == 1

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_steam5_invalid_html_render_path_falls_back_to_pillow(tmp_path: Path) -> None:
    """STEAM-5: Non-existent local paths returned by html_render must degrade to Pillow instead of dropping."""
    missing = tmp_path / "ghost_card.png"

    async def bad_html_render(_tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> str:
        _ = (return_url, options)
        return str(missing)

    renderer = SteamCardRenderer(html_render_fn=bad_html_render, cards_dir=tmp_path / "cards")

    async def _run() -> None:
        ref, _ = await renderer.render_game_start({"player_name": "P", "game_name": "CS2", "appid": "730"})
        assert ref is None

        card = await render_card_with_pillow_fallback(
            renderer,
            render_html=lambda r: r.render_game_start({"player_name": "P", "game_name": "CS2", "appid": "730"}),
            cards_dir=tmp_path / "cards",
            pillow_filename="fallback_test.png",
            pillow_kwargs={"badge": "开始游玩", "title": "P", "subtitle": "CS2", "lines": ["ok"]},
        )
        assert isinstance(card, Path) and card.is_file()

    asyncio.run(_run())


def test_steam6_jinja_comment_escape_bytes_pruning_and_url_whitelist(tmp_path: Path) -> None:
    """STEAM-6: Escape {# comments, persist bytes to cards_dir with pruning, and enforce http(s) URL allowlist."""
    # 1. URL sanitizer
    assert sanitize_http_url("https://avatars.steamstatic.com/a.jpg") == "https://avatars.steamstatic.com/a.jpg"
    assert sanitize_http_url("http://img.example.com/b.png") == "http://img.example.com/b.png"
    assert sanitize_http_url("javascript:alert(1)") == ""
    assert sanitize_http_url("file:///etc/passwd") == ""
    assert sanitize_http_url("data:image/svg+xml,<svg/>") == ""
    assert sanitize_http_url("https://ok.com/a.jpg\nX-Inject: 1") == ""

    captured: list[str] = []

    async def bytes_render(tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> bytes:
        _ = (return_url, options)
        captured.append(tmpl)
        return b"\x89PNG\r\n\x1a\nfake_png_bytes"

    cards_dir = tmp_path / "cards"
    cards_dir.mkdir()
    # Pre-seed 55 old PNG files so pruning triggers when bytes are persisted
    for i in range(55):
        (cards_dir / f"old_{i:02d}.png").write_bytes(b"\x89PNG\r\n\x1a\nold")

    renderer = SteamCardRenderer(html_render_fn=bytes_render, cards_dir=cards_dir)

    async def _run() -> str | None:
        ref, _ = await renderer.render_game_start(
            {
                "player_name": "玩家{#comment#}{{x}}{%y%}",
                "game_name": "测试{#g#}",
                "appid": "730",
                "avatar_url": "file:///etc/passwd",
                "avatar_frame_url": "javascript:alert(1)",
                "cover_url": "data:text/html,evil",
            }
        )

        # API POST /bindings rejects non-http(s) last_avatar_url
        reset_hub()
        rt = SteamMonitorRuntime(tmp_path / "rt", config={"steam_api_key": ""})
        rt.start(start_poller=False)
        hub = get_hub()
        try:
            with pytest.raises(ValueError, match="last_avatar_url"):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/steam/bindings",
                    body={
                        "action": "upsert",
                        "steam_id": "76561198000000555",
                        "last_avatar_url": "file:///etc/passwd",
                    },
                )
        finally:
            await rt.astop()
        return ref

    ref = asyncio.run(_run())
    assert ref is not None
    out_path = Path(ref)
    assert out_path.is_file() and out_path.parent == cards_dir
    # Pruned to <= 50 PNG files
    assert len(list(cards_dir.glob("*.png"))) <= 50

    # Jinja delimiters escaped including {#
    html = captured[-1]
    assert "{#" not in html and "{{" not in html and "{%" not in html
    assert "&#123;#comment#}" in html
    # Disallowed URL schemes stripped from <img src>
    assert "file:///etc/passwd" not in html
    assert "javascript:alert" not in html
    assert "data:text/html" not in html


def test_steam7_session_close_cache_ttl_global_binding_and_reset_bool(tmp_path: Path) -> None:
    """STEAM-7: Clean aiohttp session close, game_cache TTL & clear, global bindings monitored, reset='false' safe."""
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": "KEEP_THIS_KEY", "cache_cover_hours": 1})
    rt.start(start_poller=False)

    # 1. reset="false" / "0" must NOT wipe steam_api_key or reset config
    rt.update_config({"reset": "false", "poll_interval_seconds": 75})
    assert rt.config["steam_api_key"] == "KEEP_THIS_KEY"
    assert rt.config["poll_interval_seconds"] == 75
    rt.update_config({"reset": "0"})
    assert rt.config["steam_api_key"] == "KEEP_THIS_KEY"
    assert rt.config["poll_interval_seconds"] == 75

    # 2. Global-only binding (group_id="") IS monitored while disabled-group binding is excluded
    sid_global = "76561198000000601"
    sid_disabled = "76561198000000602"
    rt.store.upsert_binding(sid_global, nickname="全局玩家")
    rt.store.upsert_binding(sid_disabled, nickname="禁用群玩家", group_id="bot1:9009")
    rt.store.upsert_group_settings("bot1:9009", monitor_enabled=False)
    monitored = rt.store.list_monitored_steam_ids()
    assert sid_global in monitored
    assert sid_disabled not in monitored

    # 3. SQLite game_cache respects cache_cover_hours TTL & update_config clears caches
    old_ts = time.time() - 7200.0  # 2h old > 1h TTL
    rt.store.execute(
        "INSERT INTO game_cache(game_id, name_zh, name_en, header_url, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("730", "旧译名", "CS2", "https://cdn/730.jpg", old_ts),
    )
    fetch_calls: list[str] = []

    async def fake_get_json(url: str, **_kw: Any) -> tuple[int, Any]:
        fetch_calls.append(url)
        return 200, {"730": {"success": True, "data": {"name": "反恐精英2新版", "header_image": "https://cdn/730_new.jpg"}}}

    rt.client._get_json = fake_get_json  # type: ignore[method-assign]

    async def _run_cache() -> None:
        name = await rt.client.get_game_name("730", fallback="CS2")
        assert name == "反恐精英2新版"
        assert len(fetch_calls) == 1
        # Updating price_region clears memory + DB caches
        rt.update_config({"price_region": "US"})
        assert rt.store.get_game_cache("730") is None
        assert "730" not in rt.client._game_name_cache

    asyncio.run(_run_cache())

    # 4. Real aiohttp.ClientSession closes cleanly across loop switch and stop() with zero ResourceWarning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)

        async def _open_session_loop1() -> Any:
            s1 = await rt.client._get_session()
            assert not s1.closed
            return s1

        s1 = asyncio.run(_open_session_loop1())

        async def _open_session_loop2() -> Any:
            # Switching event loops closes s1 and opens s2
            s2 = await rt.client._get_session()
            assert s1.closed
            assert not s2.closed
            return s2

        s2 = asyncio.run(_open_session_loop2())
        rt.stop()
        assert s2.closed

    unclosed = [w for w in caught if "Unclosed client session" in str(w.message) or "Unclosed connector" in str(w.message)]
    assert unclosed == []


def test_steam8_stale_gap_suppresses_duplicate_notifications(tmp_path: Path) -> None:
    """STEAM-8: Stale-gap closures backfill DB silently without spamming ended+started cards."""
    reset_hub()
    sent: list[tuple[str, str, Path | str | None]] = []

    async def fake_send(dest: str, text: str, card: Path | str | None) -> None:
        sent.append((dest, text, card))

    rt = SteamMonitorRuntime(
        tmp_path,
        config={
            "steam_api_key": "K",
            "poll_interval_seconds": 60,
            "exit_debounce_seconds": 180,
            "enable_game_start_notify": True,
            "enable_game_end_notify": True,
            "notify_send_image": False,
            "notify_send_text": True,
        },
        send_callback=fake_send,
    )
    rt.start(start_poller=False)
    sid = "76561198000000701"
    rt.store.upsert_binding(sid, nickname="重启测试员", group_id="bot1:1001", notify_session="bot1:GroupMessage:1001")

    obs: dict[str, str | None] = {"gid": "730", "gname": "CS2"}

    async def fake_sums(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        return (
            {
                s: PlayerStatus(
                    steam_id=s, persona_name="Tester", personastate=1, game_id=obs["gid"], game_name=obs["gname"]
                )
                for s in sids
            },
            set(),
        )

    async def fake_gname(gid: str, fallback: str = "") -> str:
        return fallback or gid

    rt.client.get_player_summaries = fake_sums  # type: ignore[method-assign]
    rt.client.get_game_name = fake_gname  # type: ignore[method-assign]

    async def _run() -> None:
        # Case A: Same game after long outage (> stale_gap) -> silent DB backfill, 0 notifications
        rt.store.upsert_active_session(
            ActiveSession(steam_id=sid, game_id="730", game_name="CS2", started_at=1000.0, last_seen_at=1600.0)
        )
        await rt.poller.poll_once(notify=True, now=50000.0)
        assert len(sent) == 0
        sessions, total = rt.store.list_play_sessions(steam_id=sid)
        assert total == 1 and sessions[0].duration_sec == 600.0

        # Case B: Offline after long outage -> silent DB backfill, 0 delayed exit spam
        rt.store.upsert_active_session(
            ActiveSession(steam_id=sid, game_id="730", game_name="CS2", started_at=50000.0, last_seen_at=51000.0)
        )
        obs["gid"], obs["gname"] = None, None
        await rt.poller.poll_once(notify=True, now=90000.0)
        assert len(sent) == 0
        _, total2 = rt.store.list_play_sessions(steam_id=sid)
        assert total2 == 2

        # Case C: Different game after long outage -> silent stale closure + 1 start notice for new game
        rt.store.upsert_active_session(
            ActiveSession(steam_id=sid, game_id="730", game_name="CS2", started_at=90000.0, last_seen_at=91000.0)
        )
        obs["gid"], obs["gname"] = "570", "Dota 2"
        await rt.poller.poll_once(notify=True, now=130000.0)
        assert len(sent) == 1
        assert "开始游玩《Dota 2》" in sent[0][1] and "结束了" not in sent[0][1]

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_steam9_rank_periods_copy_truncation_and_last_logoff_template(tmp_path: Path) -> None:
    """STEAM-9: Calendar week/month vs 7d/30d, 'all' support, Bot admin copy, 30-player truncation, no duplicate prefix."""
    # 1. parse_rank_period distinguishes calendar week/month vs rolling 7d/30d and handles 'all'
    now_dt = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)  # Friday
    assert parse_rank_period("week", now_dt=now_dt) == ("2026-12-14", "2026-12-18", "本周", "2026/12/14 ~ 2026/12/18")
    assert parse_rank_period("7d", now_dt=now_dt) == ("2026-12-12", "2026-12-18", "近7日", "2026/12/12 ~ 2026/12/18")
    assert parse_rank_period("month", now_dt=now_dt) == ("2026-12-01", "2026-12-18", "本月", "2026/12/01 ~ 2026/12/18")
    assert parse_rank_period("30d", now_dt=now_dt) == ("2026-11-19", "2026-12-18", "近30日", "2026/11/19 ~ 2026/12/18")
    assert parse_rank_period("all", now_dt=now_dt) == ("1970-01-01", "2099-12-31", "全部记录", "全部历史")
    assert parse_rank_period("全部", now_dt=now_dt) == ("1970-01-01", "2099-12-31", "全部记录", "全部历史")

    # 2. player_list.html single offline card has NO duplicate "上次在线：上次在线"
    renderer = SteamCardRenderer()
    single_html = renderer.render_template_html(
        "player_list.html",
        {
            "title": "老玩家 在干嘛？",
            "is_single": True,
            "players": [{"player_name": "老玩家", "personastate": 0, "last_logoff": 1700000000}],
        },
    )
    assert "上次在线：上次在线" not in single_html
    assert "上次在线 2023-11-" in single_html

    # 3. /steam 开关 copy, /steam alllist empty copy, /steam 列表 35-player truncation + card footer, /steam 统计 all
    reset_hub()
    rendered_list_html: list[str] = []

    async def capture_html(tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> str:
        _ = (return_url, options)
        rendered_list_html.append(tmpl)
        return "https://t2i.local/list.png"

    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": ""}, html_render_fn=capture_html)
    rt.start(start_poller=False)

    async def _run() -> None:
        ev_grp = _MockEvent("bot1:GroupMessage:1001", "100555", "路人", is_admin=False)

        # /steam 开关 error mentions Bot admin only
        r_sw = await rt.commands.dispatch(ev_grp, "开关 off", is_admin=False)
        assert r_sw["ok"] is False and "群管理员" not in r_sw["text"] and "Bot 管理员" in r_sw["text"]

        # /steam alllist when empty says "全局" instead of "当前群聊"
        r_empty_all = await rt.commands.dispatch(ev_grp, "alllist", is_admin=True)
        assert r_empty_all["ok"] is True and "全局尚未绑定" in r_empty_all["text"]

        # Seed 35 bindings + an old historical session for /steam 统计 all
        for i in range(35):
            rt.store.upsert_binding(f"7656119800001{i:04d}", nickname=f"玩家{i:02d}", group_id="bot1:1001")
        rt.store.record_play_session(
            steam_id="76561198000010000",
            game_id="730",
            game_name="CS2",
            started_at=1700000000.0,
            ended_at=1700003600.0,
        )

        r_list = await rt.commands.dispatch(ev_grp, "列表")
        assert r_list["ok"] is True and r_list["count"] == 35 and r_list["truncated"] is True
        assert "仅展示前 30 位（共 35 位）" in r_list["text"]
        assert rendered_list_html and "展示前 30 / 共 35 位玩家" in rendered_list_html[-1]

        r_stats_all = await rt.commands.dispatch(ev_grp, "统计 all")
        assert r_stats_all["ok"] is True and "全部记录" in r_stats_all["text"] and "玩家00" in r_stats_all["text"]

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())
