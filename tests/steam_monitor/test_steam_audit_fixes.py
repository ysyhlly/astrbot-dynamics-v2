"""Regression tests for Steam Monitor audit fixes (STEAM-01..STEAM-10, WEB-13, XMOD-01, XMOD-02)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from steam_monitor.models import ActiveSession, PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.card_renderer import prune_old_cards, render_status_card_bytes
from steam_monitor.services.state_machine import apply_poll_observation
from steam_monitor.services.steam_client import SteamApiClient

from chat_dynamics.sdk import SECRET_MASK, get_hub, reset_hub


class _Event:
    def __init__(self, umo: str, sender_id: str, sender_name: str = "测试", chain: list[Any] | None = None) -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._sender_name = sender_name
        self.message_obj = SimpleNamespace(message=chain or [], self_id="bot_self")

    def get_group_id(self) -> str:
        parts = self.unified_msg_origin.split(":")
        return parts[-1] if len(parts) == 3 else ""

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name


def test_steam01_steam02_steam05_steam07_steam09_commands_security_and_ux(tmp_path: Path) -> None:
    """STEAM-01, STEAM-02, STEAM-05, STEAM-07, STEAM-09: ownership checks, missing key UX, privacy warning, group isolation, At chain."""
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": ""})
    rt.start(start_poller=False)

    async def _run() -> None:
        ev_a = _Event("bot1:GroupMessage:1001", "qq_alice", "Alice")
        ev_b = _Event("bot1:GroupMessage:1001", "qq_bob", "Bob")
        ev_priv = _Event("bot1:FriendMessage:qq_bob", "qq_bob", "Bob")
        ev_g2 = _Event("bot1:GroupMessage:2002", "qq_charlie", "Charlie")

        # STEAM-02: vanity bind without API key gives clear API key guidance
        r_no_key_vanity = await rt.commands.dispatch(ev_a, "绑定 https://steamcommunity.com/id/gaben")
        assert r_no_key_vanity["ok"] is False and "Steam Web API Key" in r_no_key_vanity["text"]

        # STEAM-02: SteamID64 bind without API key succeeds with warning and hides raw adapter: prefix
        sid_alice = "76561198000000111"
        r_bind = await rt.commands.dispatch(ev_a, f"绑定 {sid_alice} 爱丽丝")
        assert r_bind["ok"] is True
        assert "尚未配置 Steam Web API Key" in r_bind["text"]
        assert "bot1:1001" not in r_bind["text"]

        # STEAM-01: Bob cannot hijack Alice's qq_id/nickname or unbind Alice (in group OR private chat!)
        r_hijack = await rt.commands.dispatch(ev_b, f"绑定 {sid_alice} 恶意昵称")
        assert r_hijack["ok"] is True
        b_after = rt.store.get_binding(sid_alice)
        assert b_after is not None and b_after.qq_id == "qq_alice" and b_after.nickname == "爱丽丝"

        r_unbind_grp = await rt.commands.dispatch(ev_b, f"解绑 {sid_alice}", is_admin=False)
        assert r_unbind_grp["ok"] is False and "仅允许解绑自己" in r_unbind_grp["text"]

        r_unbind_priv = await rt.commands.dispatch(ev_priv, f"解绑 {sid_alice}", is_admin=False)
        assert r_unbind_priv["ok"] is False
        assert rt.store.get_binding(sid_alice) is not None

        # STEAM-07: /steam alllist blocked for non-admin, allowed for admin
        assert (await rt.commands.dispatch(ev_b, "alllist", is_admin=False))["ok"] is False
        assert (await rt.commands.dispatch(ev_b, "alllist", is_admin=True))["ok"] is True

        # STEAM-07: /steam 成就 in Group 2 does NOT leak Group 1 achievements
        rt.store.record_achievement_events(
            steam_id=sid_alice, player_name="爱丽丝", game_id="730", game_name="CS2",
            achievements=[{"apiname": "A1", "display_name": "群1专属成就", "percent": 5.0}],
        )
        r_ach_g2 = await rt.commands.dispatch(ev_g2, "成就")
        assert "群1专属成就" not in r_ach_g2["text"]

        # STEAM-05 + STEAM-09: At component extraction & private profile warning
        rt.config["steam_api_key"] = "FAKE_KEY"

        async def _private_summary(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
            return (
                {s: PlayerStatus(steam_id=s, persona_name="Alice", personastate=0, visibility=1) for s in sids},
                set(),
            )

        async def _no_recent(_sid: str, count: int = 5) -> list[dict[str, Any]]:
            _ = count
            return []

        rt.client.get_player_summaries = _private_summary  # type: ignore[method-assign]
        rt.client.get_recently_played_games = _no_recent  # type: ignore[method-assign]
        at_seg = type("At", (), {"qq": "qq_alice"})()
        ev_at = _Event("bot1:GroupMessage:1001", "qq_bob", "Bob", chain=[at_seg])
        r_stat = await rt.commands.dispatch(ev_at, "状态 @爱丽丝")
        assert r_stat["ok"] is True and "未设为公开" in r_stat["text"]

        # Owner can unbind themselves; last-group unbind cleans orphan player_bindings
        r_self_unbind = await rt.commands.dispatch(ev_a, f"解绑 {sid_alice}", is_admin=False)
        assert r_self_unbind["ok"] is True
        assert rt.store.get_binding(sid_alice) is None

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_steam04_resolve_steam_invite_subpage_and_friend_code(tmp_path: Path) -> None:
    """STEAM-04: s.team/p/ invite code, profile subpage URL, 6-digit friend code, 17-digit range check."""
    client = SteamApiClient(lambda: {"steam_api_key": "K"})

    async def _run() -> None:
        # s.team/p/ short link: account_id = 0x123456 = 1193046 -> hex '123456' -> alphabet 'cdfghj'
        expected_sid = str(0x123456 + 76561197960265728)
        assert await client.resolve_steam_input("https://s.team/p/cdfg-hj/abcde") == expected_sid
        # Profile subpage URL
        assert await client.resolve_steam_input(f"https://steamcommunity.com/profiles/{expected_sid}/games/?tab=all") == expected_sid
        # 6-digit friend code
        assert await client.resolve_steam_input("123456") == str(123456 + 76561197960265728)
        # Arbitrary non-Steam 17-digit number rejected
        assert await client.resolve_steam_input("12345678901234567") is None

    asyncio.run(_run())


def test_steam03_steam06_steam08_steam10_cards_stale_switch_and_daily_rank(tmp_path: Path) -> None:
    """STEAM-03, STEAM-06, STEAM-08, STEAM-10: card pixel truncation & pruning, stale downtime cap, game-switch merge, daily rank push."""
    # STEAM-06: stale session across long bot downtime closes at last_seen_at (not inflated now)
    stale_sess = ActiveSession(
        steam_id="76561198000000111", game_id="730", game_name="CS2", started_at=1000.0, last_seen_at=1600.0
    )
    nxt, evs = apply_poll_observation(
        stale_sess, None, now=20000.0, steam_id="76561198000000111", debounce_seconds=180, max_stale_gap=600.0
    )
    assert nxt is None and len(evs) == 1 and evs[0].duration_sec == 600.0

    # STEAM-03: long CJK text renders valid PNG and old cards get pruned
    png = render_status_card_bytes(
        badge="开始游玩",
        title="超级无敌非常非常长的一个测试中文昵称看看会不会超出卡片边界被截断",
        subtitle="正在游玩《艾尔登法环：黄金树幽影豪华典藏年度终极版超长副标题测试》",
        lines=["测试一行非常非常长的中文内容用来验证按像素宽度精确截断功能是否正常"],
    )
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    cards_dir = tmp_path / "cards"
    cards_dir.mkdir()
    for i in range(60):
        (cards_dir / f"c_{i:02d}.png").write_bytes(png)
    removed = prune_old_cards(cards_dir, max_files=20)
    assert removed == 40 and len(list(cards_dir.glob("*.png"))) == 20

    # STEAM-06 (switch merge) + STEAM-08 (daily rank push) + STEAM-10 (image-only fallback & notify dest)
    reset_hub()
    sent: list[tuple[str, str, Path | None]] = []

    async def _send(dest: str, text: str, card: Path | None) -> None:
        sent.append((dest, text, card))

    rt = SteamMonitorRuntime(
        tmp_path,
        config={"steam_api_key": "KEY", "rank_push_hour": 8, "rank_push_minute": 0, "notify_send_text": False, "notify_send_image": True},
        send_callback=_send,
    )
    rt.start(start_poller=False)
    sid = "76561198000000222"
    rt.store.upsert_binding(sid, nickname="小王", group_id="bot1:9001")  # no notify_session -> auto-derives UMO!
    rt.store.upsert_group_settings("bot1:9001", monitor_enabled=True, rank_push_enabled=True)

    # Record yesterday session for daily rank push
    now_local = datetime.now().astimezone().replace(hour=9, minute=30, second=0, microsecond=0)
    yday_start = (now_local - timedelta(days=1)).replace(hour=20, minute=0).timestamp()
    rt.store.record_play_session(
        steam_id=sid, game_id="730", game_name="CS2", started_at=yday_start, ended_at=yday_start + 3600.0
    )

    async def _run() -> None:
        pushed1 = await rt.poller.maybe_push_daily_rank(now_dt=now_local)
        assert pushed1 == 1
        assert sent[-1][0] == "bot1:GroupMessage:9001"
        # Idempotent same day: second call pushes 0
        pushed2 = await rt.poller.maybe_push_daily_rank(now_dt=now_local)
        assert pushed2 == 0

        # Game switch emits 1 merged notification instead of 2 separate messages
        game = {"id": "730", "name": "CS2"}

        async def _sum(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
            return (
                {s: PlayerStatus(steam_id=s, persona_name="Wang", personastate=1, game_id=game["id"], game_name=game["name"]) for s in sids},
                set(),
            )

        rt.client.get_player_summaries = _sum  # type: ignore[method-assign]
        rt.client.get_game_name = lambda gid, fallback="": asyncio.sleep(0, result=fallback or gid)  # type: ignore[method-assign,assignment]
        await rt.poller.poll_once(notify=True, now=5000.0)
        count_after_start = len(sent)
        game["id"], game["name"] = "570", "Dota 2"
        await rt.poller.poll_once(notify=True, now=5300.0)
        assert len(sent) == count_after_start + 1  # single merged switch notification!

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())


def test_web13_and_xmod02_api_period_group_filters_and_secret_clear(tmp_path: Path) -> None:
    """WEB-13 & XMOD-02: sessions period filters items; achievements group_id filters; diff persist & __clear."""
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": "STEAM_KEY_999"})
    rt.start(start_poller=False)
    hub = get_hub()

    now_ts = datetime.now().astimezone().timestamp()
    rt.store.upsert_binding("76561198000000333", nickname="P1", group_id="bot1:101")
    rt.store.upsert_binding("76561198000000444", nickname="P2", group_id="bot1:202")
    # Old session (60 days ago) vs today session
    rt.store.record_play_session(
        steam_id="76561198000000333", game_id="730", game_name="CS2",
        started_at=now_ts - 60 * 86400, ended_at=now_ts - 60 * 86400 + 1800,
    )
    rt.store.record_play_session(
        steam_id="76561198000000333", game_id="570", game_name="Dota 2",
        started_at=now_ts - 1200, ended_at=now_ts - 600,
    )
    rt.store.record_achievement_events(
        steam_id="76561198000000333", player_name="P1", game_id="730", game_name="CS2",
        achievements=[{"apiname": "G1", "display_name": "G1成就"}],
    )
    rt.store.record_achievement_events(
        steam_id="76561198000000444", player_name="P2", game_id="570", game_name="Dota 2",
        achievements=[{"apiname": "G2", "display_name": "G2成就"}],
    )

    async def _run() -> None:
        # WEB-13: period=today filters items to only today's session (not 60-day-old session)
        s_today = await hub.panel.dispatch("GET", "/api/dynamics/steam/sessions", query={"period": "today"})
        assert s_today["total"] == 1 and s_today["items"][0]["game_id"] == "570"

        # WEB-13: achievements group_id filters to that group only
        a_g1 = await hub.panel.dispatch("GET", "/api/dynamics/steam/achievements", query={"group_id": "bot1:101"})
        assert a_g1["total"] == 1 and a_g1["items"][0]["display_name"] == "G1成就"

        # XMOD-02: diff-only persistence, empty/mask protection, and explicit __clear
        await hub.panel.dispatch("POST", "/api/dynamics/steam/config", body={"poll_interval_seconds": 75, "steam_api_key": ""})
        assert rt.config["steam_api_key"] == "STEAM_KEY_999"
        saved = json.loads((tmp_path / "steam_config.json").read_text(encoding="utf-8"))
        assert saved.get("_diff_version") == 2
        assert [k for k in saved if k != "_diff_version"] == ["poll_interval_seconds"]

        await hub.panel.dispatch("POST", "/api/dynamics/steam/config", body={"steam_api_key": SECRET_MASK})
        assert rt.config["steam_api_key"] == "STEAM_KEY_999"

        cleared = await hub.panel.dispatch("POST", "/api/dynamics/steam/config", body={"steam_api_key__clear": True})
        assert cleared["config"]["steam_api_key_set"] is False and rt.config["steam_api_key"] == ""
        saved2 = json.loads((tmp_path / "steam_config.json").read_text(encoding="utf-8"))
        assert "steam_api_key__clear" not in saved2

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await rt.astop()

    asyncio.run(_run_and_close())
