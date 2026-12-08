"""R2 regression tests for steam_monitor (XMOD-01/02, PLUG-06/10/13)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from steam_monitor.main import SteamMonitorPlugin
from steam_monitor.models import ActiveSession, PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.state_machine import apply_poll_observation

from chat_dynamics.sdk import reset_hub


class _FakeSteamEvent:
    def __init__(
        self,
        msg: str,
        *,
        umo: str = "qq:GroupMessage:600",
        gid: str = "600",
        sender: str = "10001",
        is_admin: bool = False,
        at_qq: str = "",
    ) -> None:
        self.message_str = msg
        self.unified_msg_origin = umo
        self._gid = gid
        self._sender = sender
        self._is_admin = is_admin
        chain: list[Any] = []
        if at_qq:
            AtSeg = type("At", (), {"qq": at_qq})
            chain.append(AtSeg())
        self.message_obj = SimpleNamespace(message=chain)
        self.llm_suppressed = False
        self.stopped = False

    def get_group_id(self) -> str:
        return self._gid

    def get_sender_id(self) -> str:
        return self._sender

    def get_sender_name(self) -> str:
        return "Admin"

    def is_admin(self) -> bool:
        return self._is_admin

    def should_call_llm(self, val: bool) -> None:
        self.llm_suppressed = bool(val)

    def stop_event(self) -> None:
        self.stopped = True

    def plain_result(self, text: str) -> str:
        return text


def test_r2_xmod01_xmod02_steam_base_diff_secret_clear_and_migration(tmp_path: Path) -> None:
    base = {"enable_game_start_notify": False, "steam_api_key": "NATIVE_STEAM_KEY"}
    rt = SteamMonitorRuntime(tmp_path, config=base)
    try:
        # Reverting enable_game_start_notify from native False -> schema default True must persist
        rt.update_config({"enable_game_start_notify": True})
        # Clearing native secret must persist "" across reload
        rt.update_config({"steam_api_key__clear": True})
        assert rt.config["enable_game_start_notify"] is True
        assert rt.config["steam_api_key"] == ""
    finally:
        rt.stop()

    rt2 = SteamMonitorRuntime(tmp_path, config=base)
    try:
        assert rt2.config["enable_game_start_notify"] is True
        assert rt2.config["steam_api_key"] == ""
        rt2.update_config({"reset": True})
    finally:
        rt2.stop()

    rt3 = SteamMonitorRuntime(tmp_path, config=base)
    try:
        assert rt3.config["enable_game_start_notify"] is True
        assert rt3.config["steam_api_key"] == ""
    finally:
        rt3.stop()

    # Legacy unversioned dump migrates preserving native secret
    (tmp_path / "steam_config.json").write_text(
        json.dumps({"enable_game_start_notify": False, "steam_api_key": "", "poll_interval_seconds": 90}),
        encoding="utf-8",
    )
    rt4 = SteamMonitorRuntime(tmp_path, config=base)
    try:
        assert rt4.config["steam_api_key"] == "NATIVE_STEAM_KEY"
        assert rt4.config["poll_interval_seconds"] == 90
        saved = json.loads((tmp_path / "steam_config.json").read_text(encoding="utf-8"))
        assert saved["_diff_version"] == 2
        assert "enable_game_start_notify" not in saved
        assert "steam_api_key" not in saved
    finally:
        rt4.stop()


def test_r2_plug06_unbind_and_achievements_at_target_isolation(tmp_path: Path) -> None:
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": "K"})
    rt.start(start_poller=False)
    try:
        # Admin (10001) and target (20002) are bound; 30003 is unbound
        rt.store.upsert_binding("76561198000000111", qq_id="10001", nickname="Admin", group_id="qq:600")
        rt.store.upsert_binding("76561198000000222", qq_id="20002", nickname="Bob", group_id="qq:600")
        rt.store.record_achievement_events(
            steam_id="76561198000000111", player_name="Admin", game_id="730", game_name="CS2",
            achievements=[{"apiname": "A1", "display_name": "首杀"}],
        )

        # Unbind @unbound must NOT fall back to unbinding admin's own Steam account!
        ev_unbind_unbound = _FakeSteamEvent("/steam 解绑", sender="10001", is_admin=True, at_qq="30003")
        res1 = asyncio.run(rt.commands.cmd_unbind(ev_unbind_unbound, [], is_admin=True))
        assert res1["ok"] is False
        assert "尚未绑定" in res1["text"]
        assert rt.store.find_binding_by_qq("10001") is not None

        # Unbind @bound by admin unbinds target Bob, NOT admin
        ev_unbind_bob = _FakeSteamEvent("/steam 解绑", sender="10001", is_admin=True, at_qq="20002")
        res2 = asyncio.run(rt.commands.cmd_unbind(ev_unbind_bob, [], is_admin=True))
        assert res2["ok"] is True
        assert rt.store.find_binding_by_qq("10001") is not None
        assert "76561198000000222" not in rt.store.list_group_players("qq:600")

        # Achievements @unbound returns error instead of leaking group achievements
        ev_ach = _FakeSteamEvent("/steam 成就", sender="10001", at_qq="30003")
        res3 = asyncio.run(rt.commands.cmd_achievements(ev_ach, ""))
        assert res3["ok"] is False and "尚未绑定" in res3["text"]
    finally:
        rt.stop()


def test_r2_plug10_and_plug13_stale_gap_switch_rank_retry_and_stop(tmp_path: Path) -> None:
    # 1. max_stale_gap closes stale session even if resuming the SAME game after long downtime
    old = ActiveSession(
        steam_id="76561198000000999",
        game_id="730",
        game_name="CS2",
        started_at=1000.0,
        last_seen_at=1600.0,
    )
    next_s, events = apply_poll_observation(
        old, "730", now=50000.0, steam_id="76561198000000999", game_name="CS2", max_stale_gap=600.0
    )
    assert len(events) == 2
    assert events[0].kind == "closed" and events[0].ended_at == 1600.0 and events[0].duration_sec == 600.0
    assert events[1].kind == "started" and next_s is not None and next_s.started_at == 50000.0

    # 2. Switch <30s only notifies started & single-side notify flags respected
    sent_msgs: list[str] = []
    fail_send = {"on": False}

    async def _send_cb(dest: str, text: str, _img: Path | None) -> None:
        if fail_send["on"]:
            raise RuntimeError("network_down")
        sent_msgs.append(f"{dest}:{text}")

    reset_hub()
    rt = SteamMonitorRuntime(
        tmp_path,
        config={
            "steam_api_key": "K",
            "enable_game_start_notify": True,
            "enable_game_end_notify": False,
            "notify_send_image": False,
        },
        send_callback=_send_cb,
    )
    rt.start(start_poller=False)
    try:
        sid = "76561198000000555"
        rt.store.upsert_binding(sid, nickname="Gamer", group_id="qq:600", notify_session="qq:GroupMessage:600")
        rt.store.upsert_active_session(
            ActiveSession(steam_id=sid, game_id="730", game_name="CS2", started_at=1000.0, last_seen_at=1050.0)
        )

        async def _fake_summaries(_sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
            return (
                {sid: PlayerStatus(steam_id=sid, persona_name="Gamer", personastate=1, game_id="570", game_name="Dota 2")},
                set(),
            )

        async def _fake_gname(_gid: str, fallback: str = "") -> str:
            return fallback

        rt.client.get_player_summaries = _fake_summaries  # type: ignore[method-assign]
        rt.client.get_game_name = _fake_gname  # type: ignore[method-assign]

        # enable_game_end_notify=False: switch should dispatch only start notification, not combined switch
        asyncio.run(rt.poller.poll_once(notify=True, now=1200.0))
        assert len(sent_msgs) == 1
        assert "Dota 2" in sent_msgs[0] and "切换到" not in sent_msgs[0]

        # 3. maybe_push_daily_rank does NOT set kv when _send_callback fails; retries next cycle
        now_dt = datetime.now().astimezone().replace(hour=10, minute=0, second=0, microsecond=0)
        yday_mid = (now_dt - timedelta(days=1)).timestamp()
        rt.store.upsert_group_settings("qq:600", monitor_enabled=True, rank_push_enabled=True, notify_session="qq:GroupMessage:600")
        rt.store.record_play_session(
            steam_id=sid, game_id="570", game_name="Dota 2", started_at=yday_mid - 1800, ended_at=yday_mid
        )
        fail_send["on"] = True
        pushed_fail = asyncio.run(rt.poller.maybe_push_daily_rank(now_dt=now_dt))
        assert pushed_fail == 0
        assert rt.store.get_kv("rank_push_last_day:qq:600") is None

        fail_send["on"] = False
        pushed_ok = asyncio.run(rt.poller.maybe_push_daily_rank(now_dt=now_dt))
        assert pushed_ok == 1
        assert rt.store.get_kv("rank_push_last_day:qq:600") == now_dt.strftime("%Y-%m-%d")

        # 4. PLUG-13: command exception still suppresses LLM and calls stop_event()
        plugin = SteamMonitorPlugin.__new__(SteamMonitorPlugin)
        plugin.runtime = rt

        async def _boom(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("steam_boom")

        rt.commands.dispatch = _boom  # type: ignore[method-assign]
        ev_err = _FakeSteamEvent("/steam 列表")

        async def _consume() -> None:
            try:
                async for _ in plugin.cmd_steam(ev_err, "列表"):
                    pass
            except RuntimeError:
                pass

        asyncio.run(_consume())
        assert ev_err.llm_suppressed is True and ev_err.stopped is True
    finally:
        rt.stop()
