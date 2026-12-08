"""Tests for Steam Monitor REST API, secret masking, chat commands, LLM tool, and SDK bootstrap."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from typing import Any

from steam_monitor.models import PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime

from chat_dynamics.sdk import SECRET_MASK, get_hub, reset_hub


class _FakeEvent:
    def __init__(self, umo: str, sender_id: str, sender_name: str = "测试群友") -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._sender_name = sender_name

    def get_group_id(self) -> str:
        parts = self.unified_msg_origin.split(":")
        return parts[-1] if len(parts) == 3 else ""

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name


def test_rest_api_routes_secret_masking_and_commands(tmp_path: Path) -> None:
    reset_hub()
    runtime = SteamMonitorRuntime(
        tmp_path,
        {
            "steam_api_key": "STEAM_SECRET_123456",
            "sgdb_api_key": "SGDB_SECRET_999999",
            "itad_api_key": "ITAD_SECRET_888888",
            "poll_interval_seconds": 45,
        },
    )
    runtime.start(start_poller=False)
    hub = get_hub()

    async def fake_resolve(raw: str) -> str | None:
        if raw == "alice_vanity":
            return "76561198000000777"
        return raw if raw.isdigit() and len(raw) == 17 else None

    async def fake_summaries(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        return (
            {
                s: PlayerStatus(
                    steam_id=s,
                    persona_name="AliceSteam",
                    personastate=1,
                    game_id="730",
                    game_name="Counter-Strike 2",
                    avatar_url="https://img/alice.jpg",
                )
                for s in sids
            },
            set(),
        )

    async def fake_game_name(appid: str, fallback: str = "") -> str:
        return "反恐精英2" if appid == "730" else fallback

    async def fake_cover_url(appid: str) -> str:
        return runtime.client.default_cover_url(appid)

    runtime.client.resolve_steam_input = fake_resolve  # type: ignore[method-assign]
    runtime.client.get_player_summaries = fake_summaries  # type: ignore[method-assign]
    runtime.client.get_game_name = fake_game_name  # type: ignore[method-assign]
    runtime.client.get_cover_url = fake_cover_url  # type: ignore[method-assign]

    async def _run() -> None:
        # 1. Official tab registration check
        caps = hub.get_capabilities_payload()
        steam_tab = next((t for t in caps["tabs"] if t["tab_id"] == "steam"), None)
        assert steam_tab is not None
        assert steam_tab["icon"] == "gamepad"
        assert steam_tab["order"] == 50
        assert steam_tab["api_prefix"] == "/api/dynamics/steam"

        # 2. Bindings upsert via REST API (using vanity input)
        res_bind = await hub.panel.dispatch(
            "POST",
            "/api/dynamics/steam/bindings",
            body={"action": "upsert", "steam_input": "alice_vanity", "group_id": "bot1:1001", "qq_id": "100555", "nickname": "爱丽丝"},
        )
        assert res_bind["status"] == "ok"
        assert res_bind["binding"]["steam_id"] == "76561198000000777"

        # 3. Manual poll-now via POST /poll
        res_poll = await hub.panel.dispatch("POST", "/api/dynamics/steam/poll", body={"notify": False})
        assert res_poll["status"] == "ok"
        assert res_poll["playing_count"] == 1
        assert res_poll["overview"]["playing_count"] == 1
        assert res_poll["overview"]["api_key_set"] is True

        # 4. Overview & bindings GET
        ov = await hub.panel.dispatch("GET", "/api/dynamics/steam/overview")
        assert ov["total_bindings"] == 1 and ov["online_count"] == 1 and ov["playing_count"] == 1
        assert ov["active_players"][0]["game_name"] == "反恐精英2"

        blist = await hub.panel.dispatch("GET", "/api/dynamics/steam/bindings", query={"group_id": "bot1:1001"})
        assert blist["total"] == 1 and blist["items"][0]["is_playing"] is True

        # 5. Sessions & leaderboard + Achievements
        runtime.store.record_play_session(
            steam_id="76561198000000777", game_id="730", game_name="反恐精英2", started_at=1000.0, ended_at=4600.0
        )
        runtime.store.record_achievement_events(
            steam_id="76561198000000777",
            player_name="爱丽丝",
            game_id="730",
            game_name="反恐精英2",
            achievements=[{"apiname": "ACE", "display_name": "五杀", "percent": 4.2}],
        )
        sess_res = await hub.panel.dispatch("GET", "/api/dynamics/steam/sessions", query={"period": "all"})
        assert sess_res["total"] == 1 and len(sess_res["leaderboard"]) == 1 and len(sess_res["top_games"]) == 1
        ach_res = await hub.panel.dispatch("GET", "/api/dynamics/steam/achievements")
        assert ach_res["total"] == 1 and ach_res["items"][0]["display_name"] == "五杀"

        # 6. Config GET/POST secret masking & group reset
        cfg_get = await hub.panel.dispatch("GET", "/api/dynamics/steam/config")
        assert cfg_get["config"]["steam_api_key"] == SECRET_MASK
        assert cfg_get["config"]["sgdb_api_key"] == SECRET_MASK
        assert cfg_get["config"]["itad_api_key"] == SECRET_MASK
        assert cfg_get["config"]["steam_api_key_set"] is True
        assert "STEAM_SECRET_123456" not in str(cfg_get)

        # Updating non-secret field with masked secret preserves real secret
        await hub.panel.dispatch(
            "POST",
            "/api/dynamics/steam/config",
            body={"poll_interval_seconds": 90, "steam_api_key": SECRET_MASK},
        )
        assert runtime.config["steam_api_key"] == "STEAM_SECRET_123456"
        assert runtime.config["poll_interval_seconds"] == 90

        # Group reset resets polling group only, keeps credentials
        await hub.panel.dispatch("POST", "/api/dynamics/steam/config", body={"reset": True, "group_id": "polling"})
        assert runtime.config["poll_interval_seconds"] == 60
        assert runtime.config["steam_api_key"] == "STEAM_SECRET_123456"

        # 7. Commands manifest endpoint
        cmds = await hub.panel.dispatch("GET", "/api/dynamics/steam/commands")
        assert len(cmds["commands"]) >= 8
        assert any(t["name"] == "query_steam_playing" for t in cmds["llm_tools"])

        # 8. Chat commands & LLM tool
        ev = _FakeEvent("bot1:GroupMessage:1001", "100555", "爱丽丝")
        assert (await runtime.commands.dispatch(ev, "列表"))["ok"] is True
        assert "反恐精英2" in (await runtime.commands.dispatch(ev, "游玩"))["text"]
        assert "反恐精英2" in (await runtime.commands.dispatch(ev, "状态 @100555"))["text"]
        assert (await runtime.commands.dispatch(ev, "统计"))["ok"] is True
        assert "五杀" in (await runtime.commands.dispatch(ev, "成就"))["text"]
        assert (await runtime.commands.dispatch(ev, "开关 off", is_admin=False))["ok"] is False
        assert (await runtime.commands.dispatch(ev, "开关 off", is_admin=True))["ok"] is True

        tool_res = await runtime.commands.tool_query_steam_playing(group_id="1001", umo="bot1:GroupMessage:1001")
        assert tool_res["ok"] is True

        # 9. Toggle group & delete binding via API
        tg = await hub.panel.dispatch(
            "POST", "/api/dynamics/steam/bindings", body={"action": "toggle_group", "group_id": "bot1:1001", "monitor_enabled": True}
        )
        assert tg["group"]["monitor_enabled"] is True
        rm = await hub.panel.dispatch(
            "POST", "/api/dynamics/steam/bindings", body={"action": "delete", "steam_id": "76561198000000777"}
        )
        assert rm["deleted"] is True

    async def _run_and_close() -> None:
        try:
            await _run()
        finally:
            await runtime.astop()

    asyncio.run(_run_and_close())


def test_unsorted_load_order_sdk_bootstrap(monkeypatch: Any) -> None:
    """Verify steam_monitor.main tries importing AstrBot Core SDK alias when chat_dynamics.sdk isn't loaded yet."""
    called: list[str] = []
    real_import_module = importlib.import_module
    saved_sdk = sys.modules.pop("chat_dynamics.sdk", None)
    saved_main = sys.modules.pop("steam_monitor.main", None)

    def fake_import(name: str, package: str | None = None) -> Any:
        called.append(name)
        if name == "data.plugins.astrbot_plugin_chat_dynamics.sdk":
            assert saved_sdk is not None
            sys.modules["chat_dynamics.sdk"] = saved_sdk
            return saved_sdk
        return real_import_module(name, package)

    try:
        monkeypatch.setattr(importlib, "import_module", fake_import)
        mod = importlib.import_module("steam_monitor.main")
        assert isinstance(mod, types.ModuleType)
        assert "data.plugins.astrbot_plugin_chat_dynamics.sdk" in called
        assert hasattr(mod, "SteamMonitorPlugin")
    finally:
        if saved_sdk is not None:
            sys.modules["chat_dynamics.sdk"] = saved_sdk
        if saved_main is not None:
            sys.modules["steam_monitor.main"] = saved_main


def test_star_plugin_initialize_command_tool_and_terminate(tmp_path: Path, monkeypatch: Any) -> None:
    reset_hub()
    import steam_monitor.main as main_mod

    monkeypatch.setattr(main_mod.StarTools, "get_data_dir", lambda _name: tmp_path)
    plugin = main_mod.SteamMonitorPlugin(context=object(), config={"steam_api_key": ""})

    async def _run() -> None:
        await plugin.initialize()
        assert plugin.runtime.poller.is_polling is True
        ev = _FakeEvent("bot1:GroupMessage:2002", "100999", "路人")
        ev.message_str = "/steam 帮助"  # type: ignore[attr-defined]
        results = [item async for item in plugin.cmd_steam(ev)]
        assert results and results[0]["ok"] is True and "Steam 状态监控" in results[0]["text"]

        tool_res = await plugin.query_steam_playing(ev)
        assert tool_res["ok"] is True and tool_res["playing_count"] == 0

        await plugin.terminate()
        assert plugin.runtime.poller.is_polling is False

    asyncio.run(_run())

