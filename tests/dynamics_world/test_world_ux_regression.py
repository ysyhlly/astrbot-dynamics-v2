"""Regression tests for World & Horizons UX audit fixes (WORLD-01..11, WEB-02, XMOD-01/02)."""

from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from chat_dynamics.sdk import ReplyContext, get_hub, reset_hub
from dynamics_world.adapters import (
    HttpResponse,
    parse_local_ebook,
    set_http_transport_for_testing,
)
from dynamics_world.main import DynamicsWorldRuntime
from dynamics_world.models import DiscussionTopic, ReadingNote, WorldBook, WorldEntry
from dynamics_world.services.schedule_rollover import build_daily_plan_items


def _make_runtime(tmp_path: Path, *, config: dict | None = None) -> tuple[DynamicsWorldRuntime, object]:
    reset_hub()
    set_http_transport_for_testing(None)
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_reg.db", config=config or {})
    return rt, get_hub()


def test_world01_co_reading_progress_preserves_chapters_and_validates_title(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        raw = "第一章 开端\n船队从海港出发。\n第二章 航行\n风平浪静。\n第三章 归来\n满载而归。".encode()
        book = rt.horizons.upload_book(pid, filename="voyage.txt", raw_bytes=raw, author="作者")
        assert book["total_chapters"] == 3
        assert rt.store.get_book_chapter(book["book_id"], 0) is not None

        # Wrong title must NOT silently overwrite books[0]
        bad_msg = rt.commands.cmd_co_reading_progress(text="不存在的书 第2章", persona_id=pid)
        assert "未找到" in bad_msg
        assert rt.store.list_books(pid)[0]["chapter_index"] == 0

        # Valid update MUST preserve chapters_json and clamp to total_chapters
        ok_msg = rt.commands.cmd_co_reading_progress(text="voyage 第99章", persona_id=pid)
        assert "第 3 章" in ok_msg
        updated = rt.store.list_books(pid)[0]
        assert updated["chapter_index"] == 3 and updated["status"] == "finished"
        assert rt.store.get_book_chapter(book["book_id"], 0) is not None
        assert rt.store.get_book_chapter(book["book_id"], 2) is not None
    finally:
        rt.dispose()
        reset_hub()


def test_world02_world03_snapshot_no_future_timestamp_and_unified_location(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        rt.scenes.perform_action(pid, kind="enter", target="study")
        before = time.time()
        text = asyncio.run(rt.commands.tool_capture_postcard(shot_hint="书桌", persona_id=pid))
        after = time.time()
        assert "生活随手拍" in text

        # WORLD-02: created_at is real time (NOT +999999s in the future) and does NOT lock global cooldown
        pcs = rt.store.list_postcards(pid)
        assert len(pcs) == 1 and before - 5 <= pcs[0]["created_at"] <= after + 5
        pc2 = asyncio.run(rt.commands.cmd_life_snapshot(persona_id=pid, shot_hint="窗边", umo=""))
        assert pc2["ok"] is True

        # WORLD-03: SnapshotService prompt includes unified scene location
        prompt, caption = rt.snapshot.build_snapshot_prompt(
            {
                "persona_id": pid,
                "character": {"name": "安安"},
                "scene": {"location_mode": "outing", "active_place_name": "愚园路咖啡馆", "carrying": ["雨伞"]},
                "map": {"city": "上海", "district": "静安区"},
                "clock": {"activity_label": "喝咖啡", "mood": "松弛", "outfit": "风衣"},
                "weather": {"current": {"label": "小雨", "temperature": 18}},
            },
            shot_hint="窗外雨景",
        )
        assert "愚园路咖啡馆" in prompt and "小雨" in prompt and "窗外雨景" in caption
    finally:
        rt.dispose()
        reset_hub()


def test_world04_opt_out_persists_per_topic_and_proactive_gate(tmp_path: Path) -> None:
    db_file = tmp_path / "optout.db"
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=db_file, config={"proactive_enabled": False})
    try:
        pid = "anan"
        rt.store.save_note(ReadingNote(persona_id=pid, source_kind="rss", title="恐怖电影解析", digest="惊悚片分析", reflection="有点吓人", review_state="approved"))
        rt.store.save_note(ReadingNote(persona_id=pid, source_kind="rss", title="手冲咖啡指南", digest="水温控制", reflection="想试试", review_state="approved"))

        # Per-topic opt-out filters muted topic while keeping others on relevant media/topic cues
        rt.commands.cmd_horizons_opt_out(text="恐怖", scope_key="qq:GroupMessage:777")
        ctx = asyncio.run(rt.before_reply_context(ReplyContext(umo="qq:GroupMessage:777", group_id="777", persona_id=pid, trigger_text="最近看了什么咖啡和恐怖电影")))
        joined = "\n".join(ctx.system_blocks)
        assert "手冲咖啡指南" in joined and "恐怖电影解析" not in joined

        # proactive_enabled=False blocks outreach creation
        assert rt.horizons.is_proactive_allowed("qq:GroupMessage:777") is False
    finally:
        rt.dispose()

    # Restart runtime and verify opt-out persisted in SQLite
    reset_hub()
    rt2 = DynamicsWorldRuntime(db_path=db_file)
    try:
        assert "恐怖" in rt2.commands.muted_topics("qq:GroupMessage:777")
    finally:
        rt2.dispose()
        reset_hub()


def test_world05_quiet_hours_cross_midnight_timezone_sync_and_busy_preservation(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    try:
        pid = "anan"
        rt.clock.transition(pid, mood="平静")

        # Cross-midnight quiet hours (23:00-07:00) produce non-overlapping slots waking at 07:00
        slots = build_daily_plan_items(pid, "2026-12-02", quiet_hours="23:00-07:00")
        assert slots[0]["start_label"] == "00:00" and slots[0]["end_label"] == "07:00"
        assert slots[1]["start_label"] == "07:00"
        assert slots[-1]["start_label"] == "23:00" and slots[-1]["end_label"] == "23:59"
        for i in range(len(slots) - 1):
            assert slots[i]["end"] <= slots[i + 1]["start"]

        # Quiet hours "off" omits sleep slot
        off_slots = build_daily_plan_items(pid, "2026-12-02", quiet_hours="off")
        assert all(s["activity_code"] != "sleeping" for s in off_slots)

        # Late wake (00:00-09:30) does not overlap morning slots
        late_slots = build_daily_plan_items(pid, "2026-12-02", quiet_hours="00:00-09:30")
        assert late_slots[0]["end_label"] == "09:30" and late_slots[1]["start_label"] == "09:30"
        for i in range(len(late_slots) - 1):
            assert late_slots[i]["end"] <= late_slots[i + 1]["start"]

        # Global timezone/quiet_hours update propagates to existing persona using old defaults
        rt.config_service.update({"timezone": "America/New_York", "quiet_hours": "23:30-07:30"})
        clk_after = rt.clock.get_state(pid)
        assert clk_after.timezone == "America/New_York" and clk_after.quiet_hours == "23:30-07:30"

        # Manual busy state is NOT overwritten by daytime schedule slot during tick
        day_ts = datetime(2026, 12, 2, 14, 30, tzinfo=ZoneInfo("America/New_York")).timestamp()
        rt.clock.transition(pid, activity_code="writing", location="街角咖啡馆", mood="专注", summary="赶稿中", busy_seconds=3600, now=day_ts)
        rt.clock.advance_tick(pid, now=day_ts + 60, idle_seconds=0.0)
        busy_clk = rt.clock.get_state(pid)
        assert busy_clk.state == "busy" and busy_clk.location == "街角咖啡馆" and busy_clk.summary == "赶稿中"
    finally:
        rt.dispose()
        reset_hub()


def test_world06_world07_anli_rss_full_fetch_review_materialization_and_read_now(tmp_path: Path) -> None:
    rt, hub = _make_runtime(tmp_path, config={"horizons_daily_read_limit": 1, "horizons_review_mode": "human"})
    try:
        pid = "anan"

        async def _fake_http(url: str, headers: dict, timeout: float) -> HttpResponse:
            if url == "https://example.com/rss.xml":
                rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title>
                <item><guid>i1</guid><title>Short Excerpt Post</title><link>https://example.com/full-post</link>
                <description>Short 20 chars.</description></item></channel></rss>"""
                return HttpResponse(status=200, body=rss, url=url)
            if url == "https://example.com/full-post":
                return HttpResponse(status=200, body="<html><body><article>这是完整的深度文章正文内容，用于验证全文抓取生效。</article></body></html>".encode(), url=url)
            return HttpResponse(status=200, body="<html><body><article>安利网页完整正文</article></body></html>".encode(), url=url)

        set_http_transport_for_testing(_fake_http)

        # WORLD-06: /安利 URL sets builtin:clippings & content_ready=False so full HTML is fetched
        rt.commands.cmd_anli(text="https://example.com/anli-page 好文推荐", sender_id="u1", persona_id=pid)
        anli_cand = rt.store.list_candidates(pid, status="new")[0]
        assert anli_cand.provider_id == "builtin:clippings" and anli_cand.content_ready is False
        fetched_txt, _ = asyncio.run(rt.horizons._load_candidate_text(anli_cand))
        assert "安利网页完整正文" in fetched_txt

        # WORLD-06: RSS short summary fetches full article
        rt.horizons.add_source(pid, source_kind="rss", name="Blog", config={"url": "https://example.com/rss.xml", "fetch_full_article": True})
        asyncio.run(rt.horizons.poll_persona_sources(pid, force=True))
        rss_cand = next(c for c in rt.store.list_candidates(pid, status="new") if c.source_kind == "rss")
        rss_txt, _ = asyncio.run(rt.horizons._load_candidate_text(rss_cand))
        assert "完整" in rss_txt

        # WORLD-07: human review -> manual approve materializes StagedInterest + DiscussionTopic; force read_now targets candidate_id & bypasses daily limit
        async def _llm(_p: str, **_kw) -> str:
            return json.dumps({
                "worth_recording": True,
                "digest": "精彩文章摘要",
                "reflection": "读完很有启发",
                "staged_interest": {"topic": "天文摄影", "summary": "对长曝光拍星轨感兴趣"},
                "discussion_questions": [{"topic": "天文摄影", "question": "大家拍过星空吗？"}],
            })

        hub.llm.bind_chat(_llm)
        r1 = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/horizons/candidates", body={"persona_id": pid, "action": "read_now", "candidate_id": rss_cand.candidate_id})
        )["data"]
        assert r1["status"] == "ok" and r1["note"]["review_state"] == "pending_review"
        assert rt.store.list_interests(pid) == []

        # Manual approval materializes staged interest & discussion topic!
        asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/horizons/notes", body={"persona_id": pid, "action": "review", "note_id": r1["note"]["note_id"], "state": "approved"})
        )
        assert any(i.topic == "天文摄影" for i in rt.store.list_interests(pid))
        assert len(rt.store.list_discussions(pid)) == 1

        # Second forced read_now still succeeds despite daily_read_limit=1 and targets anli_cand specifically
        r2 = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/world/horizons/candidates", body={"persona_id": pid, "action": "read_now", "candidate_id": anli_cand.candidate_id})
        )["data"]
        assert r2["status"] == "ok" and r2["note"]["candidate_id"] == anli_cand.candidate_id
    finally:
        set_http_transport_for_testing(None)
        rt.dispose()
        reset_hub()


def test_world08_world09_world10_world11_web02_xmod01_xmod02(tmp_path: Path) -> None:
    rt, hub = _make_runtime(tmp_path, config={"admin_only_writes": True, "legacy_cabin_commands_enabled": True})
    try:
        pid = "wb_real_persona"
        rt.clock.transition(pid, mood="开心")

        # WORLD-09: API routes consistently auto-resolve to real persona when persona_id omitted
        clk_res = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/clock", query={}))["data"]
        assert clk_res["clock"]["persona_id"] == pid

        # WEB-02: update_discussion with empty topic/question preserves existing text
        disc = rt.store.save_discussion(DiscussionTopic(persona_id=pid, topic="原话题", question="原问题内容？", status="open"))
        upd = asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/world/horizons/discussions",
                body={"persona_id": pid, "action": "update", "topic_id": disc.topic_id, "topic": "", "question": "", "status": "used"},
            )
        )["data"]
        assert upd["topic"] == "原话题" and upd["question"] == "原问题内容？" and upd["status"] == "used"

        # WORLD-10: chapter_count shown properly in /世界手账 & /书架; /群间世界 角色卡 works; EPUB natural/spine order
        proj = rt.clock.start_project(pid, title="海风集")
        rt.clock.advance_project(proj.project_id, action="write", title="一", text="海风吹过。")
        assert "(1章)" in rt.commands.cmd_world_journal(persona_id=pid)
        assert "(1章/" in rt.commands.cmd_cabin_bookshelf(persona_id=pid)
        assert "尚未导入" in rt.commands.cmd_world_admin(text="角色卡", persona_id=pid)

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("ch10.xhtml", "<html><body><p>第十章终章内容很长很完整。</p></body></html>")
            zf.writestr("ch2.xhtml", "<html><body><p>第二章起航内容很长很完整。</p></body></html>")
            zf.writestr("ch1.xhtml", "<html><body><p>第一章序幕内容很长很完整。</p></body></html>")
        epub = parse_local_ebook("ordered.epub", buf.getvalue())
        assert "第一章" in epub["chapters"][0]["text"] and "第二章" in epub["chapters"][1]["text"] and "第十章" in epub["chapters"][2]["text"]

        # WORLD-11: WorldBook auto_scenario prunes conflicting scenario entries
        rt.store.save_worldbook(
            WorldBook(
                id="wb_sc",
                name="场景书",
                entries=[
                    WorldEntry(uid="a", name="海滩A", keys=["海"], scenarios=["海滩"], content="阳光沙滩", priority=200),
                    WorldEntry(uid="b", name="深渊B", keys=["海"], scenarios=["深渊"], content="漆黑深渊", priority=50),
                ],
            )
        )
        m_res = rt.worldbook.match("去看海")
        assert m_res.auto_scenario == "海滩"
        assert [m.entry.uid for m in m_res.matched] == ["a"]

        # XMOD-01: admin_only_writes blocks non-admin write command
        assert "仅限管理员" in rt.commands.cmd_cabin_deliver(text="苹果", sender_id="u1", persona_id=pid, is_admin=False)

        # XMOD-02: config_service persists ONLY diff keys & supports <key>__clear: true
        rt.config_service.update({"bilibili_shared_cookie": "SESSDATA=secret123", "horizons_daily_read_limit": 7})
        overrides = rt.store.get_config_overrides()
        assert set(overrides.keys()) == {"bilibili_shared_cookie", "horizons_daily_read_limit"}
        rt.config_service.update({"bilibili_shared_cookie": ""})
        assert rt.config_service.effective()["bilibili_shared_cookie"] == "SESSDATA=secret123"
        rt.config_service.update({"bilibili_shared_cookie__clear": True})
        assert rt.config_service.effective()["bilibili_shared_cookie"] == ""
        assert "bilibili_shared_cookie__clear" not in rt.store.get_config_overrides()

        # XMOD-01: config_schema marks unused keys with planned=True
        schema_data = json.loads((Path(__file__).resolve().parents[2] / "packages" / "dynamics_world" / "config_schema.json").read_text(encoding="utf-8"))
        all_items = [it for g in schema_data["groups"] for it in g["items"]]
        assert any(it.get("planned") is True for it in all_items)
        assert next(it for it in all_items if it["key"] == "admin_only_writes").get("planned") is None
    finally:
        rt.dispose()
        reset_hub()
