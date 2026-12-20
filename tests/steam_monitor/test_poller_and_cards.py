"""Tests for SteamPollerService, achievement diff, context injection, and lazy Pillow card rendering."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from steam_monitor.models import PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.card_renderer import render_status_card_bytes

from chat_dynamics.sdk import ReplyContext, reset_hub


def test_lazy_imports_no_pillow_or_aiohttp_at_cold_import() -> None:
    code = (
        "import sys; "
        "import steam_monitor.runtime; "
        "import steam_monitor.services.card_renderer; "
        "import steam_monitor.services.steam_client; "
        "assert 'PIL' not in sys.modules, 'PIL imported eagerly'; "
        "assert 'aiohttp' not in sys.modules, 'aiohttp imported eagerly'; "
        "print('OK')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "packages")
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_pillow_card_renderer_produces_valid_png() -> None:
    png = render_status_card_bytes(
        badge="开始游玩",
        title="忆失忆hly",
        subtitle="正在游玩《吉星派对》",
        lines=["SteamID: 76561199166170416", "AppID: 2622000"],
        accent="green",
    )
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 500


def test_poller_transitions_achievements_and_context_injection(tmp_path: Path) -> None:
    reset_hub()
    sent: list[tuple[str, str, Path | None]] = []

    async def fake_send(dest: str, text: str, card: Path | None) -> None:
        sent.append((dest, text, card))

    runtime = SteamMonitorRuntime(
        tmp_path,
        {
            "enabled": True,
            "steam_api_key": "TEST_KEY",
            "exit_debounce_seconds": 120,
            "enable_game_start_notify": True,
            "enable_game_end_notify": True,
            "enable_achievement_poll": True,
            "achievement_poll_interval_seconds": 30,
            "notify_send_image": True,
            "notify_send_text": True,
            "enable_context_injection": True,
        },
        send_callback=fake_send,
    )
    runtime.start(start_poller=False)

    sid = "76561198000000123"
    runtime.store.upsert_binding(
        sid,
        qq_id="12345",
        nickname="小黑",
        group_id="bot1:8888",
        notify_session="bot1:GroupMessage:8888",
    )

    state: dict[str, Any] = {"game_id": "2622000", "game_name": "吉星派对", "achs": {"ACH_1"}}

    async def fake_summaries(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        return (
            {
                s: PlayerStatus(
                    steam_id=s,
                    persona_name="XiaoHei",
                    personastate=1,
                    game_id=state["game_id"],
                    game_name=state["game_name"],
                )
                for s in sids
            },
            set(),
        )

    async def fake_game_name(appid: str, fallback: str = "") -> str:
        return "吉星派对" if appid == "2622000" else fallback

    async def fake_achs(s: str, appid: str) -> set[str]:
        _ = (s, appid)
        return set(state["achs"])

    async def fake_schema(appid: str, lang: str = "schinese") -> dict[str, dict[str, Any]]:
        _ = (appid, lang)
        return {
            "ACH_2": {
                "apiname": "ACH_2",
                "display_name": "首次胜利",
                "description": "赢得第一场对局",
                "icon": "https://cdn/ach2.jpg",
                "global_percent": 23.4,
            }
        }

    runtime.client.get_player_summaries = fake_summaries  # type: ignore[method-assign]
    runtime.client.get_game_name = fake_game_name  # type: ignore[method-assign]
    runtime.client.get_player_achievements = fake_achs  # type: ignore[method-assign]
    runtime.client.get_achievement_schema = fake_schema  # type: ignore[method-assign]

    async def _run() -> None:
        # Poll 1: Game start + silent achievement baseline
        r1 = await runtime.poller.poll_once(notify=True, now=1000.0)
        assert r1["playing_count"] == 1
        assert r1["achievements_unlocked"] == 0
        assert len(sent) == 1
        assert "开始游玩《吉星派对》" in sent[0][1]
        assert sent[0][2] is not None and sent[0][2].is_file()

        # Context injection via SDK middleware while playing
        ctx = ReplyContext(umo="bot1:GroupMessage:8888", group_id="8888", persona_id="p1", trigger_text="谁在玩游戏")
        assert runtime.handle is not None
        from unittest.mock import patch
        with patch("steam_monitor.services.poller.time.time", return_value=1000.0):
            out_ctx = await runtime.handle.bus.run_middleware("before_reply_context", ctx)
        assert any("[steam_playing]" in b and "吉星派对" in b for b in out_ctx.system_blocks)

        # Poll 2 (+60s): New achievement unlocked!
        state["achs"] = {"ACH_1", "ACH_2"}
        r2 = await runtime.poller.poll_once(notify=True, now=1060.0)
        assert r2["achievements_unlocked"] == 1
        assert any("首次胜利" in m[1] for m in sent)
        ach_rows = runtime.store.list_achievement_events(steam_id=sid)
        assert len(ach_rows) == 1 and ach_rows[0].display_name == "首次胜利"

        # Poll 3 (+100s): Player exits -> confirming_exit (no end notification yet)
        state["game_id"], state["game_name"] = None, None
        sent_before_exit = len(sent)
        await runtime.poller.poll_once(notify=True, now=1160.0)
        assert len(sent) == sent_before_exit

        # Poll 4 (+130s past exit > 120s debounce): Confirmed exit -> play_session recorded + notify
        await runtime.poller.poll_once(notify=True, now=1290.0)
        assert len(sent) == sent_before_exit + 1
        assert "结束了《吉星派对》" in sent[-1][1]
        sessions, total = runtime.store.list_play_sessions(steam_id=sid)
        assert total == 1 and sessions[0].duration_sec == 160.0

        # Background task starts and cancels cleanly
        assert runtime.poller.start() is True
        assert runtime.poller.is_polling is True
        await runtime.astop()
        assert runtime.poller.is_polling is False

    asyncio.run(_run())
