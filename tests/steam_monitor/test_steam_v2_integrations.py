"""Tests for Steam Monitor v2 integrations: Core Outreach routing, before_decision_context, Steam<->Wiki bridge."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from steam_monitor.main import SteamMonitorPlugin
from steam_monitor.models import ActiveSession
from steam_monitor.runtime import CORE_OUTREACH_DISPATCH_PATH, SteamMonitorRuntime, match_wiki_games

from chat_dynamics.sdk import ReplyContext, get_hub, register_extension, reset_hub


@dataclass
class _DummyDecisionInput:
    umo: str
    group_id: str
    user_id: str = "u1"
    text: str = "有人一起玩吗"
    extra: dict[str, Any] = field(default_factory=dict)
    context_blocks: dict[str, Any] = field(default_factory=dict)


def _seed_playing_member(
    rt: SteamMonitorRuntime,
    *,
    steam_id: str = "76561198000000001",
    nickname: str = "小林",
    group_id: str = "bot1:1001",
    game_id: str = "2868840",
    game_name: str = "杀戮尖塔 2",
) -> None:
    rt.store.upsert_binding(steam_id, qq_id="10001", nickname=nickname, group_id=group_id)
    rt.store.upsert_active_session(
        ActiveSession(
            steam_id=steam_id,
            game_id=game_id,
            game_name=game_name,
            started_at=time.time() - 900.0,
            last_seen_at=time.time(),
            state="playing",
            player_name=nickname,
        )
    )


def test_steam_notifications_route_via_core_outreach_and_respect_suppression(tmp_path: Path) -> None:
    reset_hub()
    fallback_calls: list[tuple[str, str, Any]] = []
    outreach_calls: list[dict[str, Any]] = []
    outreach_response: dict[str, Any] = {"sent": True, "reason": "steam_monitor"}

    async def _fallback(umo: str, text: str, img: Path | str | None) -> None:
        fallback_calls.append((umo, text, img))

    core_handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True, api_prefix="/api/dynamics/core")

    async def _fake_outreach(body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        outreach_calls.append(dict(body or {}))
        return dict(outreach_response)

    core_handle.register_api("POST", CORE_OUTREACH_DISPATCH_PATH, _fake_outreach)

    rt = SteamMonitorRuntime(tmp_path, {"enabled": True}, send_callback=_fallback)
    rt.start(start_poller=False)

    async def _run() -> None:
        img_file = tmp_path / "card.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")

        # 1) Core outreach registered -> routes through Core, fallback NOT called
        await rt._dispatch_notification("bot1:GroupMessage:1001", "🎮 小林 开始游玩《CS2》！", img_file)
        assert len(outreach_calls) == 1
        assert outreach_calls[0]["umo"] == "bot1:GroupMessage:1001"
        assert outreach_calls[0]["group_id"] == "1001"
        assert outreach_calls[0]["reason"] == "steam_monitor"
        assert outreach_calls[0]["attachments"] == [{"type": "image", "file_path": str(img_file.resolve())}]
        assert fallback_calls == []

        # 2) Core outreach suppresses (shadow_mode / quiet hours / anti-spam) -> MUST NOT fall back
        outreach_response.update({"sent": False, "reason": "shadow_mode"})
        await rt._dispatch_notification("bot1:GroupMessage:1001", "🏁 结束游戏", "https://cdn.example.com/card.png")
        assert len(outreach_calls) == 2
        assert outreach_calls[1]["attachments"] == [{"type": "image", "url": "https://cdn.example.com/card.png"}]
        assert fallback_calls == []

        # 3) SteamMonitorPlugin._send_notification also honors Core outreach when attached
        plugin = SteamMonitorPlugin.__new__(SteamMonitorPlugin)
        plugin.runtime = rt
        plugin.context = None  # type: ignore[assignment]
        await plugin._send_notification("bot1:GroupMessage:1001", "🏆 解锁成就", None)
        assert len(outreach_calls) == 3

        # 4) When Core outreach is unregistered -> cleanly falls back to send_callback
        core_handle.dispose()
        await rt._dispatch_notification("bot1:GroupMessage:1001", "回退推送", None)
        assert len(fallback_calls) == 1
        assert fallback_calls[0] == ("bot1:GroupMessage:1001", "回退推送", None)

    try:
        asyncio.run(_run())
    finally:
        rt.stop()
        reset_hub()


def test_before_decision_context_injects_compact_steam_signal(tmp_path: Path) -> None:
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, {"enabled": True, "enable_context_injection": True})
    rt.start(start_poller=False)
    try:
        _seed_playing_member(rt, nickname="小林", group_id="bot1:1001", game_id="730", game_name="Counter-Strike 2")
        hub = get_hub()

        dec = _DummyDecisionInput(umo="bot1:GroupMessage:1001", group_id="1001", text="大家在干嘛")
        t0 = time.monotonic()
        out = asyncio.run(hub.bus.run_middleware("before_decision_context", dec, timeout=0.5))
        elapsed = time.monotonic() - t0

        assert elapsed < 0.5
        sig = out.extra.get("steam_playing")
        assert isinstance(sig, dict)
        assert sig["active_count"] == 1
        assert "Counter-Strike 2" in sig["games"]
        assert "小林" in sig["summary"]
        assert "Counter-Strike 2" in out.context_blocks.get("steam_playing", "")

        # Private UMO must NOT leak group Steam playing data
        priv = _DummyDecisionInput(umo="bot1:FriendMessage:99999", group_id="", text="私聊")
        out_priv = asyncio.run(hub.bus.run_middleware("before_decision_context", priv, timeout=0.5))
        assert "steam_playing" not in out_priv.extra
        assert "steam_playing" not in out_priv.context_blocks
    finally:
        rt.stop()
        reset_hub()


def test_steam_to_game_wiki_bridge_hint_in_before_reply_context(tmp_path: Path) -> None:
    reset_hub()
    rt = SteamMonitorRuntime(tmp_path, {"enabled": True, "enable_context_injection": True})
    rt.start(start_poller=False)
    try:
        _seed_playing_member(rt, nickname="小林", group_id="bot1:1001", game_id="2868840", game_name="Slay the Spire 2")
        hub = get_hub()

        # 1) Without game_wiki registered -> NO wiki_search hint
        ctx1 = ReplyContext(
            umo="bot1:GroupMessage:1001",
            group_id="1001",
            persona_id="p1",
            trigger_text="小林在玩啥游戏",
        )
        out1 = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx1))
        joined1 = "\n".join(out1.system_blocks)
        assert "[steam_playing]" in joined1
        assert "Slay the Spire 2" in joined1
        assert "wiki_search" not in joined1

        # 2) Register game_wiki on hub -> appends tiny wiki_search hint
        wiki_handle = register_extension("game_wiki", "2.0.0", title="游戏百科", official=True, api_prefix="/api/dynamics/wiki")
        ctx2 = ReplyContext(
            umo="bot1:GroupMessage:1001",
            group_id="1001",
            persona_id="p1",
            trigger_text="小林在玩啥游戏",
        )
        out2 = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx2))
        joined2 = "\n".join(out2.system_blocks)
        assert "[steam_playing]" in joined2
        assert "wiki_search" in joined2
        assert "杀戮尖塔 2" in joined2
        assert out2.extra.get("steam_wiki_games") == ["slay_the_spire_2"]

        # 3) Matcher unit checks across known games (including STS1 vs STS2 and Arknights vs Endfield)
        matched = match_wiki_games(
            [
                {"game_id": "646570", "game_name": "Slay the Spire"},
                {"game_id": "730", "game_name": "Counter-Strike 2"},
                {"game_id": "999999", "game_name": "Elden Ring"},
                {"game_id": "", "game_name": "明日方舟：终末地"},
            ]
        )
        assert [gid for gid, _ in matched] == ["slay_the_spire", "cs", "endfield"]
        wiki_handle.dispose()
    finally:
        rt.stop()
        reset_hub()


def test_duckov_steam_and_wiki_share_appid_and_aliases(tmp_path: Path) -> None:
    rt = SteamMonitorRuntime(tmp_path, {"enabled": False})
    try:
        for alias in ("Duckov", "Escape from Duckov", "鸭科夫", "逃离鸭科夫", "鴨科夫"):
            assert asyncio.run(rt.library.resolve_appid(alias)) == ("3167020", "")
            assert match_wiki_games([{"game_name": alias}]) == [("duckov", "逃离鸭科夫")]
        assert match_wiki_games([{"game_id": "3167020"}, {"game_name": "Escape from Duckov"}]) == [("duckov", "逃离鸭科夫")]
        assert not match_wiki_games([{"game_name": "Escape from Tarkov"}])
    finally:
        rt.stop()
