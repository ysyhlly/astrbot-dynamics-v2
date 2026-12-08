"""Regression tests for WORLD-1..25 and WEB-7/8/9/17 backend audit fixes."""

from __future__ import annotations

import asyncio
import base64
import time
from pathlib import Path
from typing import Any

import pytest

from chat_dynamics.sdk import ReplyContext, get_hub, register_extension, reset_hub
from dynamics_world.adapters.clippings import ClippingsHorizonAdapter
from dynamics_world.adapters.ebook import EbookHorizonAdapter
from dynamics_world.adapters.ssrf import HttpResponse, set_http_transport_for_testing
from dynamics_world.defaults import ACTIVITIES
from dynamics_world.runtime import DynamicsWorldRuntime


def _make_runtime(tmp_path: Path, *, name: str = "world.db", config: dict[str, Any] | None = None) -> tuple[DynamicsWorldRuntime, Any]:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / name, config=config)
    return rt, get_hub()


def test_world01_idle_reading_preserves_concurrent_clock_updates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WORLD-1: async idle reading must not overwrite concurrent clock transitions with a stale snapshot."""
    rt, hub = _make_runtime(tmp_path)
    try:
        pid = "anan"
        rt.clock.transition(pid, state="idle", mood="平静", location="书房")
        rt.horizons.add_clipping(pid, title="星际漫游", text="这是一篇关于行星环的科普文章。")

        async def _slow_llm(prompt: str, **_kw: Any) -> str:
            # Simulate concurrent user chat waking the persona while LLM is running
            rt.clock.note_interaction(pid, now=2_000_000.0)
            rt.clock.transition(pid, state="awake", mood="开心", location="客厅", now=2_000_001.0)
            if "stage3" in prompt.lower() or "proposal" in prompt.lower():
                return '{"verdict": "approve", "reason": "ok", "risks": []}'
            return '{"worth_recording": true, "digest": "行星环科普", "reflection": "好浪漫", "staged_interest": {"topic": "天文", "summary": "有趣"}, "discussion_questions": []}'

        monkeypatch.setattr(hub.llm, "chat", _slow_llm)
        res = asyncio.run(rt.horizons.run_idle_reading_cycle(pid, force=True, now=2_000_002.0))
        assert res["status"] == "ok"
        st = rt.clock.get_state(pid)
        assert st.state == "awake"
        assert st.mood == "开心"
        assert st.location == "客厅"
        assert st.last_interaction_at == 2_000_000.0
        assert st.last_idle_read_at == 2_000_002.0
    finally:
        rt.dispose()
        reset_hub()


def test_world02_chinese_room_names_tool_error_handling_and_manual_lease(tmp_path: Path) -> None:
    """WORLD-2: Chinese room names work in enter/return_home, invalid targets return friendly text, manual moves survive ticks."""
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        ts = 1_800_000_000.0
        msg = rt.commands.tool_manage_home_or_hobby(action="enter", target="卧室", persona_id=pid)
        assert "卧室" in msg
        assert rt.scenes.get_scene(pid)["current_room"] == "bedroom"

        # Invalid room returns friendly message instead of raising ValueError
        bad = rt.commands.tool_manage_home_or_hobby(action="enter", target="火星基地", persona_id=pid)
        assert "无法执行" in bad and "房间不存在" in bad

        # Manual depart sets override lease so next sync_with_clock_slot does not revert immediately
        sc_dep = rt.scenes.perform_action(pid, kind="depart", target="蓝瓶咖啡", now=ts)
        assert sc_dep["location_mode"] == "outing"
        sc_synced = rt.scenes.sync_with_clock_slot(pid, location_label="书房", activity_code="writing", is_outing=False, now=ts + 60.0)
        assert sc_synced["location_mode"] == "outing" and sc_synced["active_place_name"] == "蓝瓶咖啡"

        # After lease expires (1800s), sync_with_clock_slot resumes normally
        sc_after = rt.scenes.sync_with_clock_slot(pid, location_label="书房", activity_code="writing", is_outing=False, now=ts + 2000.0)
        assert sc_after["location_mode"] == "home" and sc_after["current_room"] == "study"

        # return_home supports Chinese room name
        rt.scenes.perform_action(pid, kind="return_home", target="厨房", now=ts + 2100.0)
        assert rt.scenes.get_scene(pid)["current_room"] == "kitchen"
    finally:
        rt.dispose()
        reset_hub()


def test_world03_co_reading_progress_titles_with_digits(tmp_path: Path) -> None:
    """WORLD-3: /共读进度 handles titles with digits without mutating on queries or picking wrong book."""
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        rt.horizons.store.save_book(pid, {"book_id": "b1", "title": "三体2", "chapter_index": 1, "total_chapters": 20})
        rt.horizons.store.save_book(pid, {"book_id": "b2", "title": "1984", "chapter_index": 0, "total_chapters": 30})

        # Querying 三体2 must NOT mutate chapter_index to 2
        q1 = rt.commands.cmd_co_reading_progress(text="三体2", persona_id=pid)
        assert "当前共读进度" in q1 and "1 / 20" in q1
        assert next(b for b in rt.store.list_books(pid) if b["book_id"] == "b1")["chapter_index"] == 1

        # Updating 1984 第5章 must update 《1984》 to chapter 5 (NOT books[0] to finished!)
        u1 = rt.commands.cmd_co_reading_progress(text="1984 第5章", persona_id=pid)
        assert "《1984》" in u1 and "第 5 章" in u1
        books = {b["book_id"]: b for b in rt.store.list_books(pid)}
        assert books["b2"]["chapter_index"] == 5 and books["b2"]["status"] == "reading"
        assert books["b1"]["chapter_index"] == 1
    finally:
        rt.dispose()
        reset_hub()


def test_world04_world05_world18_weather_cache_geo_provider_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WORLD-4, WORLD-5, WORLD-18, WORLD-25: weather cache invalidation, amap provider truth, error redaction, home_label separation."""
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        # WORLD-4: switching to open_meteo must immediately need refresh (not wait 30 min on simulated cache)
        rt.geo_weather.configure_weather(pid, mode="open_meteo", climate="temperate", latitude=31.22, longitude=121.44)
        _, needs_refresh = rt.geo_weather.get_weather_cached(pid)
        assert needs_refresh is True

        calls = 0

        async def _fake_om(lat: float, lon: float, tz_name: str, now: float) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"mode": "open_meteo", "timezone": tz_name, "forecast": [], "updated_at": now, "current": {"label": "晴", "effect": "clear", "temperature": 22.0}}

        monkeypatch.setattr(rt.geo_weather, "_fetch_open_meteo", _fake_om)
        live = asyncio.run(rt.geo_weather.get_weather(pid))
        assert calls == 1 and live["mode"] == "open_meteo"

        # Moving cities invalidates open_meteo weather cache immediately
        rt.geo_weather.configure_real_map(pid, city="东京", district="涩谷", home_label="小公寓", latitude=35.66, longitude=139.70, tz_name="Asia/Tokyo")
        doc = rt.geo_weather.get_map(pid)
        assert doc["name"] == "东京·涩谷" and doc["home_label"] == "小公寓"
        _, needs_after_move = rt.geo_weather.get_weather_cached(pid)
        assert needs_after_move is True

        # WORLD-5: geo_provider="amap" without key reports effective_provider="amap" and clear error
        rt.config_service.update({"geo_provider": "amap", "amap_api_key": ""})
        assert rt.geo_weather._effective_provider() == "amap"
        refreshed = asyncio.run(rt.geo_weather.refresh_nearby_pois(pid, force=True))
        assert refreshed["poi_cache_meta"]["provider"] == "amap"
        assert refreshed["poi_cache_meta"]["error"] == "amap_api_key_missing"

        # WORLD-18: amap key is redacted from stored error strings
        rt.config_service.update({"geo_provider": "amap", "amap_api_key": "SUPER_SECRET_KEY_999"})

        async def _boom_amap(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("GET https://restapi.amap.com/v3/place/around?key=SUPER_SECRET_KEY_999 failed")

        monkeypatch.setattr(rt.geo_weather, "_fetch_amap_pois", _boom_amap)
        err_doc = asyncio.run(rt.geo_weather.refresh_nearby_pois(pid, force=True))
        assert "SUPER_SECRET_KEY_999" not in err_doc["poi_cache_meta"]["error"]
        assert "[REDACTED]" in err_doc["poi_cache_meta"]["error"]
    finally:
        rt.dispose()
        reset_hub()


def test_world06_world07_keepsake_archive_head_and_legacy_delete(tmp_path: Path) -> None:
    """WORLD-6 & WORLD-7: archive keeps newest 120 items and legacy scene keepsakes can be archived/deleted."""
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        # Seed 121 archived items so newest is at index 0
        old_archive = [{"id": f"old_{i}", "title": f"旧物{i}", "archived_at": float(1000 - i)} for i in range(120)]
        rt.subsystems.repo.save_keepsakes(pid, 1, {"ks_new": {"id": "ks_new", "title": "最新礼物", "placed_at": 2000.0}}, old_archive)
        res = rt.subsystems.archive_keepsake(pid, item_id="ks_new")
        assert len(res["archive"]) == 120
        assert res["archive"][0]["id"] == "ks_new"

        # Legacy keepsake added via SceneService can be archived & deleted via subsystems
        rt.scenes.add_keepsake(pid, title="贝壳风铃", note="海边捡的")
        rt.scenes.add_keepsake(pid, title="玻璃珠", note="透明的")
        ks = rt.subsystems.get_keepsakes(pid)
        assert any(it["title"] == "贝壳风铃" for it in ks["items"])
        after_arch = rt.subsystems.archive_keepsake(pid, item_id="legacy_0")
        assert not any(it["title"] == "贝壳风铃" for it in after_arch["items"])
        assert any(a["title"] == "贝壳风铃" for a in after_arch["archive"])
        after_del = rt.subsystems.delete_keepsake(pid, item_id="legacy_0")
        assert not any(it["title"] == "玻璃珠" for it in after_del["items"])
    finally:
        rt.dispose()
        reset_hub()


def test_world08_world09_web09_horizons_session_gate_ebook_retry_and_targeted_book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WORLD-8, WORLD-9, WEB-9: whitelist rejects empty umo, failed ebook LLM avoids duplicate held notes, book_id targets specific book."""
    rt, hub = _make_runtime(tmp_path, config={"horizons_sessions": ["qq:GroupMessage:100"]})
    try:
        pid = "anan"
        # WORLD-8: empty UMO must NOT bypass non-empty horizons_sessions whitelist
        assert rt.horizons.is_session_allowed("") is False
        assert rt.horizons.is_session_allowed("qq:GroupMessage:100") is True

        # WORLD-9: failed LLM on ebook must return retry_later without saving duplicate held notes
        b1 = rt.horizons.upload_book(pid, filename="book_a.txt", raw_bytes="第一章 起点\n内容一。".encode())
        b2 = rt.horizons.upload_book(pid, filename="book_b.txt", raw_bytes="第一章 航程\n内容二。".encode())

        async def _fail_llm(*_a: Any, **_kw: Any) -> str:
            raise RuntimeError("llm offline")

        monkeypatch.setattr(hub.llm, "chat", _fail_llm)
        r_fail = asyncio.run(rt.horizons.run_idle_reading_cycle(pid, book_id=b1["book_id"], force=True))
        assert r_fail["status"] == "retry_later"
        assert len(rt.store.list_notes(pid)) == 0

        # WEB-9: read_next with book_id reads specifically b2 even when a pending candidate & b1 exist
        rt.horizons.add_clipping(pid, title="其他剪报", text="一段无关剪报文本。")

        async def _ok_llm(prompt: str, **_kw: Any) -> str:
            if "proposal" in prompt.lower():
                return '{"verdict": "approve", "reason": "ok", "risks": []}'
            return '{"worth_recording": true, "digest": "航程摘要", "reflection": "很精彩", "staged_interest": {"topic": "航海", "summary": "有趣"}, "discussion_questions": []}'

        monkeypatch.setattr(hub.llm, "chat", _ok_llm)
        api_res = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/horizons/bookshelf", body={"persona_id": pid, "action": "read_next", "book_id": b2["book_id"]})
        )["data"]
        assert api_res["status"] == "ok" and "book_b" in api_res["note"]["title"]
        books = {b["book_id"]: b for b in rt.store.list_books(pid)}
        assert books[b2["book_id"]]["chapter_index"] == 1
        assert books[b1["book_id"]]["chapter_index"] == 0
    finally:
        rt.dispose()
        reset_hub()


def test_world10_world18_web08_ebook_html_opds_lang_and_clippings_url() -> None:
    """WORLD-10, WORLD-18, WEB-8: ebook strips remote HTML & resolves OPDS hrefs, rejects bad lang; clippings accepts single url."""
    adapter = EbookHorizonAdapter()
    with pytest.raises(ValueError, match="无效语言代码"):
        adapter.validate_config({"provider": "wikisource", "lang": "evil.co/#"})

    async def _fake_transport(url: str, _headers: Any, _timeout: float) -> HttpResponse:
        if url.endswith("/opds"):
            xml = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Demo</title><link href="/books/demo.html"/></entry></feed>'
            return HttpResponse(status=200, body=xml.encode(), headers={"Content-Type": "application/atom+xml"}, url=url)
        html = "<!DOCTYPE html><html><head><title>古典文集</title><script>evil()</script></head><body><article><p>山高月小，水落石出。</p></article></body></html>"
        return HttpResponse(status=200, body=html.encode(), headers={"Content-Type": "text/html; charset=utf-8"}, url=url)

    set_http_transport_for_testing(_fake_transport)
    try:
        polled = asyncio.run(adapter.poll({"config": {"provider": "opds", "url": "https://books.example.com/opds"}}))
        assert polled["items"][0]["url"] == "https://books.example.com/books/demo.html"
        fetched = asyncio.run(adapter.fetch_content({}, polled["items"][0]))
        assert "山高月小" in fetched["full_text"]
        assert "<script>" not in fetched["full_text"] and "<!DOCTYPE" not in fetched["full_text"]
    finally:
        set_http_transport_for_testing(None)

    # WEB-8: Clippings adapter accepts single config["url"] fallback and comma-separated urls string
    clip = ClippingsHorizonAdapter()
    c1 = clip.validate_config({"url": "https://example.com/article-1"})
    assert c1["urls"] == ["https://example.com/article-1"]
    c2 = clip.validate_config({"urls": "https://example.com/a, https://example.com/b"})
    assert c2["urls"] == ["https://example.com/a", "https://example.com/b"]


def test_world11_world12_world13_snapshot_reject_worldbook_inject_mode_and_roundtrip(tmp_path: Path) -> None:
    """WORLD-11, WORLD-12, WORLD-13: rejected core outreach doesn't burn cooldown, inject_mode propagates, V2 card preserves group_addendum."""
    rt, hub = _make_runtime(tmp_path, config={"inject_mode": "both"})
    try:
        pid = "anan"
        # WORLD-12: inject_mode="both" preserved and propagated to ReplyContext.extra
        assert rt.worldbook.inject_mode == "both"
        ctx = asyncio.run(rt.before_reply_context(ReplyContext(umo="g1", group_id="1", persona_id=pid, trigger_text="你好")))
        assert ctx.extra["worldbook_inject_mode"] == "both"
        assert ctx.extra["world_card_placement"] == "system"
        assert ctx.extra["worldbook_placement"] == "extra"

        # WORLD-13: Tavern V2 export -> import preserves group_addendum
        saved = rt.worldbook.save_card({"name": "安安", "persona_id": pid, "group_addendum": "在群里喜欢用颜文字"})
        exported = rt.worldbook.export_card_tavern_v2(saved["id"])
        reimported = rt.worldbook.save_card(exported)
        assert reimported["group_addendum"] == "在群里喜欢用颜文字"

        # WORLD-11: Core outreach returning sent=False must report dispatched=False and NOT lock 4h cooldown
        mock_core = register_extension("mock_core_reject", "1.0.0")
        sent_flag = {"sent": False}

        async def _mock_dispatch(**_kw: Any) -> dict[str, Any]:
            return {"sent": sent_flag["sent"], "reason": "cooldown" if not sent_flag["sent"] else "ok"}

        mock_core.register_api("POST", "/api/dynamics/core/outreach/dispatch", _mock_dispatch)
        try:
            t0 = 1_800_000_000.0
            r1 = asyncio.run(rt.snapshot.maybe_share_highlight(pid, highlight_kind="new_poi", highlight_text="发现新咖啡馆", target_umo="qq:GroupMessage:1", now=t0))
            assert r1 is not None and r1["dispatched"] is False
            # Cooldown was NOT burned, so retry 60s later succeeds when Core allows it
            sent_flag["sent"] = True
            r2 = asyncio.run(rt.snapshot.maybe_share_highlight(pid, highlight_kind="new_poi", highlight_text="发现新咖啡馆", target_umo="qq:GroupMessage:1", now=t0 + 60.0))
            assert r2 is not None and r2["dispatched"] is True
        finally:
            mock_core.dispose()
    finally:
        rt.dispose()
        reset_hub()


def test_world14_world15_world20_world22_world24_commands_security_and_tools(tmp_path: Path) -> None:
    """WORLD-14, WORLD-15, WORLD-20, WORLD-22, WORLD-24: permissions, enabled kill-switch, tool cooldown/path redaction, /安利, postcard storage."""
    rt, _ = _make_runtime(tmp_path, config={"admin_only_writes": True, "snapshot_cooldown_seconds": 120, "cabin_mailbox_cooldown_seconds": 120, "anli_daily_per_group": 1})
    try:
        pid = "anan"
        # WORLD-14: non-admin cannot /见闻退订 when admin_only_writes=True
        denied = rt.commands.cmd_horizons_opt_out(scope_key="qq:GroupMessage:1", is_admin=False)
        assert "仅限管理员" in denied
        assert not rt.commands.is_opted_out("qq:GroupMessage:1")
        ok_topic = rt.commands.cmd_horizons_opt_out(text="剧透", scope_key="qq:GroupMessage:1", is_admin=True)
        assert "本会话" in ok_topic

        # WORLD-22: /安利 trims Chinese punctuation, parses bare BV, rejects SSRF upfront
        bad_ssrf = rt.commands.cmd_anli(text="http://127.0.0.1:8080/secret", sender_id="u1", persona_id=pid)
        assert "安全校验" in bad_ssrf
        ok_bv = rt.commands.cmd_anli(text="BV1xx411c7mD 好视频", sender_id="u1", group_id="g1", persona_id=pid, now=1000.0)
        assert "已加入" in ok_bv
        cands = rt.store.list_candidates(pid, status="new")
        assert any(c.source_kind == "bilibili" and c.meta.get("bvid") == "BV1xx411c7mD" for c in cands)
        # WORLD-20: tool_recommend_horizon respects group quota (anli_daily_per_group=1 already used by g1)
        q_full = rt.commands.tool_recommend_horizon(content="另一篇", sender_name="小红", sender_id="u2", group_id="g1", persona_id=pid, now=1001.0)
        assert "名额" in q_full
        # Trailing punctuation stripped from URL
        rt.commands.cmd_anli(text="看这个（https://example.com/post）", sender_id="u2", group_id="g2", persona_id=pid, now=1002.0)
        assert any(c.url == "https://example.com/post" for c in rt.store.list_candidates(pid, status="new"))

        # WORLD-20: tool_receive_gift_or_item enforces cooldown
        assert "已收下" in rt.commands.tool_receive_gift_or_item(title="围巾", sender_name="小明", sender_id="u10", persona_id=pid, now=2000.0)
        assert "冷却中" in rt.commands.tool_receive_gift_or_item(title="手套", sender_name="小明", sender_id="u10", persona_id=pid, now=2010.0)

        # WORLD-20: tool_take_life_snapshot enforces cooldown & does not leak local file_path
        img = tmp_path / "secret_dir_snap.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
        vis = register_extension("mock_vis_world20", "1.0.0")
        vis.register_api("POST", "/api/dynamics/visual/generate", lambda **_kw: {"status": "ok", "job": {"job_id": "j1", "status": "succeeded", "output_paths": [str(img)]}})
        try:
            t1 = asyncio.run(rt.commands.tool_take_life_snapshot(persona_id=pid, umo="qq:GroupMessage:99", sender_id="u1", now=3000.0))
            assert "secret_dir_snap.png" not in t1
            assert "画廊" in t1
            t2 = asyncio.run(rt.commands.tool_take_life_snapshot(persona_id=pid, umo="qq:GroupMessage:99", sender_id="u1", now=3010.0))
            assert "冷却中" in t2
        finally:
            vis.dispose()

        # WORLD-24: oversized data_url with file_path is omitted in SQLite while preserving metadata
        big_b64 = base64.b64encode(b"x" * 250_000).decode("ascii")
        rt.store.save_postcard({
            "postcard_id": "snap_big", "persona_id": pid, "shot": "desk", "caption": "大图",
            "renderer": "visual_media", "mime": "image/jpeg", "data_url": f"data:image/jpeg;base64,{big_b64}",
            "file_path": str(img), "job_id": "job_big", "prompt": "书桌随手拍", "created_at": time.time(),
        })
        listed = [p for p in rt.store.list_postcards(pid) if p["postcard_id"] == "snap_big"][0]
        assert listed["data_url"] == ""
        assert listed["file_path"] == str(img) and listed["job_id"] == "job_big" and listed["prompt"] == "书桌随手拍"

        # WORLD-15: enabled=False disables primary commands & LLM tools
        rt.config_service.update({"enabled": False})
        assert "已停用" in rt.commands.cmd_world_journal(persona_id=pid)
        assert "已停用" in rt.commands.cmd_cabin_bookshelf(persona_id=pid)
        assert "已停用" in rt.commands.cmd_anli(text="测试", persona_id=pid)
        assert "已停用" in rt.commands.tool_get_world_state(persona_id=pid)
        assert "已停用" in rt.commands.tool_receive_gift_or_item(title="糖果", persona_id=pid)
        assert "已停用" in rt.commands.tool_manage_home_or_hobby(action="enter", target="书房", persona_id=pid)
    finally:
        rt.dispose()
        reset_hub()


def test_world16_world17_world18_world19_web07_web17_lifecycle_api_and_subsystems(tmp_path: Path) -> None:
    """WORLD-16/17/18/19 + WEB-7/17: dispose cancels bg jobs, API validation/400 tz, cross-persona guards, invitation time parsing, recent_encounters & napping."""
    rt, hub = _make_runtime(tmp_path)
    try:
        # WEB-17: napping is a valid activity
        assert "napping" in ACTIVITIES
        st_nap = rt.clock.transition("anan", activity_code="napping")
        assert st_nap.activity_code == "napping" and st_nap.activity_label == "午休小憩"

        # WORLD-17: invalid timezone raises ValueError (HTTP 400), not ZoneInfoNotFoundError/KeyError (HTTP 404)
        with pytest.raises(ValueError, match="未知时区"):
            rt.config_service.update({"timezone": "Invalid/No_Such_Zone"})
        with pytest.raises(ValueError, match="未知时区"):
            rt.clock.transition("anan", timezone="Invalid/No_Such_Zone")

        # WORLD-17: upsert_place rejects missing x/y instead of (0, 0), and forwards address; /weather accepts string coords; /activity handles non-int limit
        with pytest.raises(ValueError, match="经度"):
            asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/map", body={"persona_id": "anan", "action": "upsert_place", "name": "神秘点"}))
        up = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/map", body={"persona_id": "anan", "action": "upsert_place", "name": "街角书店", "x": 121.45, "y": 31.22, "address": "愚园路100号"})
        )["data"]
        assert any(p["name"] == "街角书店" and p.get("address") == "愚园路100号" for p in up["places"])
        wx = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/weather", body={"persona_id": "anan", "mode": "simulated", "climate": "warm", "latitude": "31.22", "longitude": "121.45"})
        )["data"]
        assert wx["settings"]["latitude"] == pytest.approx(31.22)
        act = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/activity", query={"persona_id": "anan", "limit": "bad", "offset": ""}))["data"]
        assert act["limit"] == 30 and act["offset"] == 0

        # WEB-7 & WEB-17 & WORLD-18: invitation ISO time parsing, recent_encounters, and cross-persona isolation
        rt.subsystems.upsert_resident("p_a", {"resident_id": "res_a", "name": "阿明", "relation": "朋友"})
        bundle = rt.subsystems.create_invitation("p_a", {"guest": "res_a", "scheduled_at": "2026-12-08 20:00", "reason": "喝茶"})
        assert "recent_encounters" in bundle and isinstance(bundle["recent_encounters"], list)
        assert bundle["invitations"][0]["scheduled_at"] > 1_700_000_000
        with pytest.raises(ValueError, match="约见时间格式无效"):
            rt.subsystems.create_invitation("p_a", {"guest": "res_a", "scheduled_at": "今晚八点半"})
        with pytest.raises(KeyError):
            rt.subsystems.toggle_resident("p_b", "res_a", False)
        with pytest.raises(KeyError):
            rt.subsystems.respond_invitation("p_b", bundle["invitations"][0]["id"], status="accepted")

        # WORLD-19: editing a schedule item on another date does not pollute today's daily_plan
        rt.clock.regenerate_today_plan("anan")
        today_date = rt.clock.get_state("anan").plan_date
        rt.works_schedule.mutate_schedule("anan", action="upsert", item={"date": "2020-01-01", "start_label": "09:00", "end_label": "10:00", "activity": "历史事件"})
        assert all(slot.get("date") == today_date for slot in rt.clock.get_state("anan").daily_plan)

        # WORLD-16: disposed runtime rejects scheduling & cancels queued background jobs cleanly
        async def _test_dispose() -> None:
            rt.start_heartbeat(interval_seconds=60.0)
            rt.dispose()
            assert rt._schedule_weather_refresh("anan") is False
            assert "anan" not in rt._queued_weather

        asyncio.run(_test_dispose())
    finally:
        rt.dispose()
        reset_hub()
