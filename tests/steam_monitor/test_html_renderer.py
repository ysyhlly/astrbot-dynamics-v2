"""Tests for Steam Monitor v2 HTML/CSS card rendering, graceful fallback, and URL/path delivery."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from steam_monitor.main import _reply
from steam_monitor.models import PlayerStatus
from steam_monitor.runtime import SteamMonitorRuntime
from steam_monitor.services.card_renderer import render_status_card_bytes
from steam_monitor.services.html_renderer import SteamCardRenderer

from chat_dynamics.sdk import reset_hub


class _FakeCmdEvent:
    def __init__(self, umo: str, sender_id: str, sender_name: str = "测试群友") -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._sender_name = sender_name
        self.replies: list[tuple[str, Any]] = []

    def get_group_id(self) -> str:
        parts = self.unified_msg_origin.split(":")
        return parts[-1] if len(parts) == 3 else ""

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def image_result(self, ref: str) -> tuple[str, str]:
        out = ("image", ref)
        self.replies.append(out)
        return out

    def plain_result(self, text: str) -> tuple[str, str]:
        out = ("plain", text)
        self.replies.append(out)
        return out


def test_lazy_import_no_jinja2_pil_aiohttp_at_cold_import() -> None:
    code = (
        "import sys; "
        "import steam_monitor.runtime; "
        "import steam_monitor.services.html_renderer; "
        "assert 'PIL' not in sys.modules, 'PIL imported eagerly'; "
        "assert 'aiohttp' not in sys.modules, 'aiohttp imported eagerly'; "
        "assert 'jinja2' not in sys.modules, 'jinja2 imported eagerly'; "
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


def test_all_five_html_templates_render_with_rich_steam_elements() -> None:
    renderer = SteamCardRenderer()

    # 1. rank.html with 12 players (no truncation, medals, covers, avatars, progress bars)
    entries = [
        {
            "rank": i,
            "player_name": f"玩家{i:02d}",
            "steam_id": f"76561198000000{i:03d}",
            "avatar_url": f"https://avatars.steamstatic.com/p{i}.jpg",
            "total_seconds": (13 - i) * 3600,
            "top_game_id": str(730 + i),
            "top_game_name": f"测试游戏{i}",
            "games": [
                {"game_id": str(730 + i), "name": f"测试游戏{i}", "seconds": (13 - i) * 2400},
                {"game_id": "570", "name": "Dota 2", "seconds": (13 - i) * 1200},
            ],
        }
        for i in range(1, 13)
    ]
    rank_html = renderer.render_template_html(
        "rank.html",
        {"title": "昨日 Steam 游玩时长榜", "date_label": "2026/12/02", "group_label": "群 1001", "entries": entries},
    )
    assert "#12" in rank_html and "玩家12" in rank_html
    assert "m-1" in rank_html and "m-2" in rank_html and "m-3" in rank_html
    assert "rk-bar-seg" in rank_html and "rk-cover-col" in rank_html
    assert "Noto Sans CJK SC" in rank_html and "#1b2838" in rank_html

    # 2. player_list.html (multi & single)
    pl_html = renderer.render_template_html(
        "player_list.html",
        {
            "title": "本群 Steam 玩家实时状态",
            "group_label": "群 1001",
            "players": [
                {"player_name": "小红", "game_name": "黑神话：悟空", "game_id": "2358720", "duration_sec": 4200, "avatar_url": "https://img/a.jpg"},
                {"player_name": "小明", "personastate": 1},
                {"player_name": "小刚", "personastate": 0, "last_logoff": 1700000000},
            ],
        },
    )
    assert "正在游玩 (1)" in pl_html and "黑神话：悟空" in pl_html and "在线 / 离开 (1)" in pl_html and "离线 (1)" in pl_html

    single_html = renderer.render_template_html(
        "player_list.html",
        {
            "title": "小红 在干嘛？",
            "is_single": True,
            "players": [{"player_name": "小红", "steam_id": "76561198000000001", "game_name": "艾尔登法环", "game_id": "1245620"}],
        },
    )
    assert "pl-single-card" in single_html and "艾尔登法环" in single_html

    # 3. game_start.html (normal + switch)
    gs_html = renderer.render_template_html(
        "game_start.html",
        {
            "player_name": "阿强",
            "game_name": "赛博朋克 2077",
            "appid": "1091500",
            "status_badge": "切换游戏",
            "switch_note": "刚结束：《反恐精英2》（1小时20分）",
        },
    )
    assert "切换游戏" in gs_html and "刚结束：《反恐精英2》（1小时20分）" in gs_html and "赛博朋克 2077" in gs_html

    # 4. game_end.html
    ge_html = renderer.render_template_html(
        "game_end.html",
        {"player_name": "阿强", "game_name": "艾尔登法环", "appid": "1245620", "duration_sec": 5400, "tip": "酣畅淋漓！"},
    )
    assert "结束了游玩" in ge_html and "1小时30分" in ge_html and "酣畅淋漓！" in ge_html

    # 5. achievement.html (rare & normal)
    ach_html = renderer.render_template_html(
        "achievement.html",
        {
            "player_name": "阿强",
            "game_name": "只狼",
            "appid": "814380",
            "achievements": [
                {"display_name": "剑圣苇名一心", "description": "击败剑圣", "percent": 4.5, "icon": "https://img/a1.jpg"},
                {"display_name": "初次死亡", "description": "死了一次", "percent": 82.0},
            ],
        },
    )
    assert "★ 稀有 4.5%" in ach_html and "全球 82.0%" in ach_html and "ach-item rare" in ach_html


def test_html_render_invokes_return_url_false_escapes_braces_and_supports_bytes(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_html_render(tmpl: str, data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> str:
        calls.append({"tmpl": tmpl, "data": data, "return_url": return_url, "options": options})
        out = tmp_path / "rendered_rank.png"
        out.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return str(out)

    renderer = SteamCardRenderer(html_render_fn=fake_html_render)
    img_ref, fb = asyncio.run(
        renderer.render_game_start({"player_name": "玩家{{evil}}{%bad%}", "game_name": "CS2", "appid": "730"})
    )
    assert img_ref is not None and Path(img_ref).is_file()
    assert "CS2" in fb
    assert len(calls) == 1
    assert calls[0]["return_url"] is False
    assert calls[0]["options"]["type"] == "png"
    assert "{{evil}}" not in calls[0]["tmpl"]
    assert "&#123;&#123;evil}}" in calls[0]["tmpl"]

    # Raw PNG bytes return value persisted to temp file
    async def bytes_render(_tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> bytes:
        _ = (return_url, options)
        return b"\x89PNG\r\n\x1a\nbytes_png"

    renderer_bytes = SteamCardRenderer(html_render_fn=bytes_render)
    b_ref, _ = asyncio.run(renderer_bytes.render_game_end({"player_name": "P", "game_name": "G", "duration_sec": 600}))
    assert b_ref is not None and Path(b_ref).is_file()
    Path(b_ref).unlink(missing_ok=True)


def test_daily_rank_push_html_image_only_and_fallback_chain(tmp_path: Path, monkeypatch: Any) -> None:
    reset_hub()
    sent: list[tuple[str, str, Path | str | None]] = []
    captured_html: list[str] = []
    html_mode = {"state": "ok"}  # ok | fail

    async def fake_send(dest: str, text: str, card: Path | str | None) -> None:
        sent.append((dest, text, card))

    async def fake_html_render(tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> str:
        _ = (return_url, options)
        captured_html.append(tmpl)
        if html_mode["state"] == "fail":
            raise RuntimeError("t2i_down")
        out = tmp_path / f"rank_{len(captured_html)}.png"
        out.write_bytes(b"\x89PNG\r\n\x1a\nrank")
        return str(out)

    rt = SteamMonitorRuntime(
        tmp_path,
        config={"steam_api_key": "K", "rank_push_hour": 8, "rank_push_minute": 0, "notify_send_text": True, "notify_send_image": True},
        send_callback=fake_send,
        html_render_fn=fake_html_render,
    )
    rt.start(start_poller=False)

    now_dt = datetime.now().astimezone().replace(hour=9, minute=0, second=0, microsecond=0)
    yday_ts = (now_dt - timedelta(days=1)).replace(hour=18, minute=0).timestamp()

    # Seed 12 players in group so we prove zero 6-row truncation!
    for i in range(1, 13):
        sid = f"76561198000001{i:03d}"
        rt.store.upsert_binding(sid, nickname=f"肝帝{i:02d}", last_avatar_url=f"https://img/u{i}.jpg", group_id="bot1:7001", notify_session="bot1:GroupMessage:7001")
        rt.store.record_play_session(
            steam_id=sid, game_id=str(730 + i), game_name=f"游戏{i:02d}",
            started_at=yday_ts, ended_at=yday_ts + (13 - i) * 1800,
        )
    rt.store.upsert_group_settings("bot1:7001", monitor_enabled=True, rank_push_enabled=True, notify_session="bot1:GroupMessage:7001")

    async def _run() -> None:
        # Case 1: HTML succeeds -> ONLY image sent (no redundant giant text!), all 12 players in HTML
        pushed = await rt.poller.maybe_push_daily_rank(now_dt=now_dt)
        assert pushed == 1
        assert len(sent) == 1
        assert sent[0][1] == ""  # MUST NOT prepend giant plain-text leaderboard above the card!
        assert isinstance(sent[0][2], Path) and sent[0][2].is_file()
        assert "肝帝12" in captured_html[0] and "#12" in captured_html[0]

        # Reset daily kv to test Case 2: HTML fails -> Pillow fallback with all 12 lines, still image-only
        rt.store.set_kv("rank_push_last_day:bot1:7001", "1970-01-01")
        html_mode["state"] = "fail"
        pillow_lines_seen: list[list[str]] = []
        import steam_monitor.services.html_renderer as hr_mod
        real_pillow = hr_mod.render_status_card_file

        def spy_pillow(*a: Any, **kw: Any) -> Path:
            pillow_lines_seen.append(list(kw.get("lines") or []))
            return real_pillow(*a, **kw)

        monkeypatch.setattr(hr_mod, "render_status_card_file", spy_pillow)
        pushed2 = await rt.poller.maybe_push_daily_rank(now_dt=now_dt)
        assert pushed2 == 1
        assert sent[-1][1] == ""
        assert isinstance(sent[-1][2], Path) and sent[-1][2].is_file()
        assert len(pillow_lines_seen[-1]) == 12  # No 6-row truncation!

        # Case 3: Both HTML & Pillow fail -> degrades to full plain-text leaderboard
        rt.store.set_kv("rank_push_last_day:bot1:7001", "1970-01-01")

        def boom_pillow(*_a: Any, **_kw: Any) -> Path:
            raise RuntimeError("no_cjk_font")

        monkeypatch.setattr(hr_mod, "render_status_card_file", boom_pillow)
        pushed3 = await rt.poller.maybe_push_daily_rank(now_dt=now_dt)
        assert pushed3 == 1
        assert sent[-1][2] is None
        assert "昨日游玩时长榜" in sent[-1][1] and "肝帝12" in sent[-1][1]

    try:
        asyncio.run(_run())
    finally:
        rt.stop()


def test_realtime_notifications_prefer_html_then_pillow_then_text(tmp_path: Path, monkeypatch: Any) -> None:
    reset_hub()
    sent: list[tuple[str, str, Path | str | None]] = []
    rendered_htmls: list[str] = []
    html_fail = {"on": False}

    async def fake_send(dest: str, text: str, card: Path | str | None) -> None:
        sent.append((dest, text, card))

    async def fake_html_render(tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> str:
        _ = (return_url, options)
        rendered_htmls.append(tmpl)
        if html_fail["on"]:
            raise RuntimeError("render_service_error")
        return f"https://render.local/card_{len(rendered_htmls)}.png"

    rt = SteamMonitorRuntime(
        tmp_path,
        config={
            "steam_api_key": "K",
            "exit_debounce_seconds": 60,
            "enable_game_start_notify": True,
            "enable_game_end_notify": True,
            "enable_achievement_poll": True,
            "achievement_poll_interval_seconds": 30,
            "notify_send_image": True,
            "notify_send_text": True,
        },
        send_callback=fake_send,
        html_render_fn=fake_html_render,
    )
    rt.start(start_poller=False)
    sid = "76561198000000888"
    rt.store.upsert_binding(sid, nickname="老王", last_avatar_url="https://img/wang.jpg", group_id="bot1:888", notify_session="bot1:GroupMessage:888")

    st: dict[str, Any] = {"gid": "730", "gname": "反恐精英2", "achs": {"A1"}}

    async def _sums(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        return (
            {s: PlayerStatus(steam_id=s, persona_name="Wang", personastate=1, game_id=st["gid"], game_name=st["gname"], avatar_url="https://img/wang.jpg") for s in sids},
            set(),
        )

    async def _gname(gid: str, fallback: str = "") -> str:
        return fallback or gid

    async def _achs(_s: str, _g: str) -> set[str]:
        return set(st["achs"])

    async def _schema(_g: str, lang: str = "schinese") -> dict[str, dict[str, Any]]:
        _ = lang
        return {"A2": {"apiname": "A2", "display_name": "爆头大师", "description": "连续爆头", "icon": "https://img/a2.jpg", "global_percent": 3.2}}

    rt.client.get_player_summaries = _sums  # type: ignore[method-assign]
    rt.client.get_game_name = _gname  # type: ignore[method-assign]
    rt.client.get_player_achievements = _achs  # type: ignore[method-assign]
    rt.client.get_achievement_schema = _schema  # type: ignore[method-assign]

    async def _run() -> None:
        # 1. Start -> game_start.html (returns HTTP URL)
        await rt.poller.poll_once(notify=True, now=1000.0)
        assert sent[-1][2] == "https://render.local/card_1.png"
        assert "正在游玩" in rendered_htmls[-1] and "反恐精英2" in rendered_htmls[-1]

        # 2. Achievement unlock -> achievement.html
        st["achs"] = {"A1", "A2"}
        await rt.poller.poll_once(notify=True, now=1060.0)
        assert sent[-1][2] == "https://render.local/card_2.png"
        assert "爆头大师" in rendered_htmls[-1] and "★ 稀有 3.2%" in rendered_htmls[-1]

        # 3. Switch game -> game_start.html with 切换游戏 badge & switch_note
        st["gid"], st["gname"] = "570", "Dota 2"
        await rt.poller.poll_once(notify=True, now=1200.0)
        assert sent[-1][2] == "https://render.local/card_3.png"
        assert "切换游戏" in rendered_htmls[-1] and "反恐精英2" in rendered_htmls[-1] and "Dota 2" in rendered_htmls[-1]

        # 4. End game with HTML failure -> degrades to Pillow PNG file
        html_fail["on"] = True
        st["gid"], st["gname"] = None, None
        await rt.poller.poll_once(notify=True, now=1400.0)  # confirming_exit
        await rt.poller.poll_once(notify=True, now=1500.0)  # confirmed closed
        assert isinstance(sent[-1][2], Path) and sent[-1][2].is_file()
        assert "结束了游玩" in rendered_htmls[-1]  # HTML was tried first

        # 5. Start again with BOTH HTML & Pillow failing -> degrades to plain text
        import steam_monitor.services.html_renderer as hr_mod
        monkeypatch.setattr(hr_mod, "render_status_card_file", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("no_font")))
        st["gid"], st["gname"] = "1245620", "艾尔登法环"
        await rt.poller.poll_once(notify=True, now=1600.0)
        assert sent[-1][2] is None and "艾尔登法环" in sent[-1][1]

    try:
        asyncio.run(_run())
    finally:
        rt.stop()


def test_manual_commands_html_cards_reply_and_proactive_url_vs_local_path(tmp_path: Path, monkeypatch: Any) -> None:
    reset_hub()
    local_img = tmp_path / "cmd_card.png"
    local_img.write_bytes(b"\x89PNG\r\n\x1a\ncard")
    mode = {"ret": str(local_img)}

    async def fake_html_render(_tmpl: str, _data: dict[str, Any], return_url: bool = True, options: dict[str, Any] | None = None) -> str:
        _ = (return_url, options)
        if mode["ret"] == "FAIL":
            raise RuntimeError("boom")
        return mode["ret"]

    rt = SteamMonitorRuntime(tmp_path, config={"steam_api_key": "K"}, html_render_fn=fake_html_render)
    rt.start(start_poller=False)
    sid = "76561198000000777"
    rt.store.upsert_binding(sid, qq_id="100555", nickname="爱丽丝", last_avatar_url="https://img/a.jpg", group_id="bot1:1001")
    now_ts = datetime.now().astimezone().timestamp()
    rt.store.record_play_session(steam_id=sid, game_id="730", game_name="反恐精英2", started_at=now_ts - 3600, ended_at=now_ts - 600)
    rt.store.record_achievement_events(
        steam_id=sid, player_name="爱丽丝", game_id="730", game_name="反恐精英2",
        achievements=[{"apiname": "ACE", "display_name": "五杀", "description": "一回合击杀五名敌人", "percent": 4.2}],
    )

    async def _sums(sids: list[str]) -> tuple[dict[str, PlayerStatus], set[str]]:
        return (
            {s: PlayerStatus(steam_id=s, persona_name="Alice", personastate=1, game_id="730", game_name="CS2", avatar_url="https://img/a.jpg") for s in sids},
            set(),
        )

    async def _gname(gid: str, fallback: str = "") -> str:
        return "反恐精英2" if gid == "730" else fallback

    rt.client.get_player_summaries = _sums  # type: ignore[method-assign]
    rt.client.get_game_name = _gname  # type: ignore[method-assign]

    async def _run() -> None:
        ev = _FakeCmdEvent("bot1:GroupMessage:1001", "100555", "爱丽丝")

        # 1. /steam 排行 -> local path -> event.image_result
        r_rank = await rt.commands.dispatch(ev, "排行")
        assert r_rank["ok"] is True and r_rank["image_ref"] == str(local_img)
        assert _reply(ev, r_rank) == ("image", str(local_img))

        # 2. /steam list & alllist & 状态 & 成就 -> HTTP URL -> event.image_result
        mode["ret"] = "https://t2i.local/card.png"
        for cmd in ("list", "状态 @100555", "成就"):
            res = await rt.commands.dispatch(ev, cmd)
            assert res["ok"] is True and res["image_ref"] == "https://t2i.local/card.png"
            assert _reply(ev, res) == ("image", "https://t2i.local/card.png")
        r_all = await rt.commands.dispatch(ev, "alllist", is_admin=True)
        assert r_all["ok"] is True and r_all["image_ref"] == "https://t2i.local/card.png"

        # 3. HTML failure -> degrades gracefully to plain_result(text)
        mode["ret"] = "FAIL"
        r_fb = await rt.commands.dispatch(ev, "排行")
        assert r_fb["ok"] is True and "image_ref" not in r_fb
        kind, payload = _reply(ev, r_fb)
        assert kind == "plain" and "爱丽丝" in payload

        # 4. _send_notification handles BOTH Image.fromFileSystem (local) and Image.fromURL (http)
        import steam_monitor.main as main_mod
        sent_chains: list[tuple[str, Any]] = []

        class _FakeComp:
            def __init__(self, kind: str, val: str) -> None:
                self.kind, self.val = kind, val

        class _FakeImage:
            @staticmethod
            def fromFileSystem(path: str) -> _FakeComp:
                return _FakeComp("file", path)

            @staticmethod
            def fromURL(url: str) -> _FakeComp:
                return _FakeComp("url", url)

        class _FakeChain:
            def __init__(self, comps: list[Any]) -> None:
                self.comps = comps

        class _FakeCtx:
            async def send_message(self, umo: str, chain: Any) -> None:
                sent_chains.append((umo, chain))

        monkeypatch.setattr(main_mod, "Image", _FakeImage)
        monkeypatch.setattr(main_mod, "Plain", lambda s: _FakeComp("plain", s))
        monkeypatch.setattr(main_mod, "MessageChain", _FakeChain)

        plugin = main_mod.SteamMonitorPlugin.__new__(main_mod.SteamMonitorPlugin)
        plugin.context = _FakeCtx()  # type: ignore[assignment]
        await plugin._send_notification("bot1:GroupMessage:1001", "", local_img)
        await plugin._send_notification("bot1:GroupMessage:1001", "提示", "https://t2i.local/rank.png")
        assert len(sent_chains) == 2
        assert [(c.kind, c.val) for c in sent_chains[0][1].comps] == [("file", str(local_img))]
        assert [(c.kind, c.val) for c in sent_chains[1][1].comps] == [
            ("plain", "提示"),
            ("url", "https://t2i.local/rank.png"),
        ]

    try:
        asyncio.run(_run())
    finally:
        rt.stop()


def test_pillow_fallback_supports_more_than_eight_lines() -> None:
    lines = [f"{i}. 玩家{i:02d} — {i}小时（《测试游戏{i}》）" for i in range(1, 16)]
    png = render_status_card_bytes(
        badge="昨日时长榜",
        title="Steam 昨日排行（2026/12/02）",
        subtitle="本群共 15 位玩家上榜",
        lines=lines,
        accent="blue",
        max_lines=20,
    )
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    from io import BytesIO

    from PIL import Image

    img = Image.open(BytesIO(png))
    # 15 lines -> height = 188 + 15 * 30 = 638 (previously capped at 8 lines -> 428)
    assert img.height == 188 + 15 * 30
