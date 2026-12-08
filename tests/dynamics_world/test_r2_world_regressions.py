"""R2 regression tests for dynamics_world (XMOD-01/02, WEB-01/05, PLUG-03/05/08/11/12/13)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chat_dynamics.sdk import get_hub, reset_hub
from dynamics_world.adapters import HttpResponse
from dynamics_world.adapters.bilibili import BilibiliHorizonAdapter, parse_bilibili_video_ref
from dynamics_world.main import DynamicsWorldPlugin
from dynamics_world.models import HorizonCandidate
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.commands_tools import resolve_world_event_meta
from dynamics_world.services.config_service import WorldConfigService
from dynamics_world.services.schedule_rollover import build_daily_plan_items
from dynamics_world.store import WorldSQLiteStore


class _FakeWorldEvent:
    def __init__(self, msg: str, *, umo: str = "qq:GroupMessage:500") -> None:
        self.message_str = msg
        self.unified_msg_origin = umo
        self.llm_suppressed = False
        self.stopped = False

    def get_group_id(self) -> str:
        return "500"

    def should_call_llm(self, val: bool) -> None:
        self.llm_suppressed = bool(val)

    def stop_event(self) -> None:
        self.stopped = True

    def plain_result(self, text: str) -> str:
        return text


def test_r2_xmod01_xmod02_world_secret_clear_base_diff_and_migration(tmp_path: Path) -> None:
    store = WorldSQLiteStore(tmp_path / "world.sqlite3")
    base = {
        "bilibili_shared_cookie": "SESSDATA=native_cookie",
        "quiet_hours": "01:00-09:00",
    }
    svc = WorldConfigService(store, initial_config=base)
    assert svc.effective()["bilibili_shared_cookie"] == "SESSDATA=native_cookie"

    # R2-XMOD-01: clearing native secret stays empty in effective() and after reload
    svc.update({"bilibili_shared_cookie__clear": True})
    assert svc.effective()["bilibili_shared_cookie"] == ""

    # R2-XMOD-02: reverting quiet_hours back to schema default persists against base_config
    svc.update({"quiet_hours": "00:00-08:00"})
    svc2 = WorldConfigService(store, initial_config=base)
    assert svc2.effective()["bilibili_shared_cookie"] == ""
    assert svc2.effective()["quiet_hours"] == "00:00-08:00"
    assert store.get_internal_state("diff_version") == 2

    # Full reset matches across reload
    svc2.reset(None)
    svc3 = WorldConfigService(store, initial_config=base)
    assert svc3.effective()["bilibili_shared_cookie"] == ""
    assert svc3.effective()["quiet_hours"] == "00:00-08:00"

    # Legacy unversioned full dump migration preserves native secret and drops equal keys
    store.set_internal_state("diff_version", 0)
    store.save_config_overrides(
        {"bilibili_shared_cookie": "", "quiet_hours": "01:00-09:00", "timezone": "Asia/Tokyo"}
    )
    svc4 = WorldConfigService(store, initial_config=base)
    assert svc4.effective()["bilibili_shared_cookie"] == "SESSDATA=native_cookie"
    assert svc4.effective()["timezone"] == "Asia/Tokyo"
    migrated = store.get_config_overrides()
    assert store.get_internal_state("diff_version") == 2
    assert "quiet_hours" not in migrated
    store.close()


def test_r2_web01_save_card_partial_preserves_v2_and_web05_candidates_pagination(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    hub = get_hub()
    try:
        created = rt.worldbook.save_card(
            {
                "card_id": "card_v2_keep",
                "persona_id": "luna",
                "name": "Luna",
                "description": "Original desc",
                "system_prompt": "SYS_KEEP",
                "scenario": "SCENARIO_KEEP",
                "first_mes": "HELLO_KEEP",
                "mes_example": "EX_KEEP",
                "post_history_instructions": "POST_KEEP",
                "linked_book_id": "wb_99",
            }
        )
        assert created["system_prompt"] == "SYS_KEEP"

        # Partial update omitting V2 fields must NOT wipe them
        updated = rt.worldbook.save_card(
            {"card_id": "card_v2_keep", "name": "Luna Updated", "description": "New desc"}
        )
        assert updated["name"] == "Luna Updated"
        assert updated["system_prompt"] == "SYS_KEEP"
        assert updated["scenario"] == "SCENARIO_KEEP"
        assert updated["first_mes"] == "HELLO_KEEP"
        assert updated["mes_example"] == "EX_KEEP"
        assert updated["post_history_instructions"] == "POST_KEEP"
        assert updated["linked_book_id"] == "wb_99"

        # R2-WEB-05: candidates pagination returns offset slice + true total
        for i in range(5):
            rt.store.upsert_candidate(
                HorizonCandidate(
                    persona_id="luna",
                    source_id="src1",
                    source_kind="rss",
                    external_id=f"ext_{i}",
                    title=f"Item {i}",
                    url=f"https://example.com/{i}",
                    full_text="body",
                    status="new",
                )
            )

        page = asyncio.run(
            hub.panel.dispatch(
                "GET",
                "/api/dynamics/world/horizons/candidates",
                query={"persona_id": "luna", "status": "new", "limit": "2", "offset": "2"},
            )
        )
        assert page["data"]["total"] == 5
        assert page["data"]["offset"] == 2
        assert len(page["data"]["items"]) == 2
    finally:
        rt.dispose()


def test_r2_plug05_late_wake_schedule_monotonic_and_late_night_slot() -> None:
    for qh in ("02:00-10:30", "02:00-11:00", "02:00-08:00"):
        items = build_daily_plan_items("p1", "2026-06-01", quiet_hours=qh)
        assert items
        for prev, curr in zip(items, items[1:], strict=False):
            assert prev["start_label"] < prev["end_label"], f"invalid slot {prev} for {qh}"
            assert prev["end_label"] <= curr["start_label"], f"overlap {prev} vs {curr} for {qh}"
        if qh == "02:00-08:00":
            assert items[0]["start_label"] == "00:00"
            assert items[0]["end_label"] == "02:00"


def test_r2_plug08_ebook_chapter_advance_proposals_persist_and_persona_check(tmp_path: Path, monkeypatch: Any) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    try:
        # 1. Ebook chapter advances even when worth_recording=False
        book = rt.horizons.upload_book(
            "p1",
            filename="story.txt",
            raw_bytes=("第一章 开始\n" + "内容段落。" * 40 + "\n\n第二章 继续\n" + "第二章内容。" * 40).encode("utf-8"),
        )

        async def _fake_llm(*_a: Any, **_kw: Any) -> str:
            return '{"worth_recording": false, "title": "skip", "digest": "", "reflection": ""}'

        monkeypatch.setattr(get_hub().llm, "chat", _fake_llm)
        res = asyncio.run(rt.horizons.run_idle_reading_cycle("p1", force=True))
        assert res["status"] == "skipped"
        meta = rt.store.get_book_chapters_meta(book["book_id"])
        assert meta is not None and meta["chapter_index"] == 1

        # 2. Foreign persona candidate_id is rejected
        foreign_cand = rt.store.upsert_candidate(
            HorizonCandidate(
                persona_id="other_persona",
                source_id="src1",
                source_kind="rss",
                external_id="ext_secret",
                title="Secret",
                full_text="secret text",
                status="new",
            )
        )
        mismatch = asyncio.run(
            rt.horizons.run_idle_reading_cycle("p1", candidate_id=foreign_cand.candidate_id, force=True)
        )
        assert mismatch["status"] == "skipped"
        assert mismatch["reason"] == "candidate_persona_mismatch"

        # 3. Pending review proposal persists in SQLite internal_state across HorizonsService restart
        rt.horizons.review_mode = "human"

        async def _fake_llm_record(*_a: Any, **_kw: Any) -> str:
            return (
                '{"worth_recording": true, "title": "Ch2", "digest": "第二章摘要", "reflection": "很有意思",'
                ' "staged_interest": {"topic": "星辰航行", "summary": "继续关注"},'
                ' "discussion_questions": [{"topic": "星辰航行", "question": "你觉得船长会回头吗？"}]}'
            )

        monkeypatch.setattr(get_hub().llm, "chat", _fake_llm_record)
        rec = asyncio.run(rt.horizons.run_idle_reading_cycle("p1", group_id="g1", force=True))
        assert rec["status"] == "ok" and rec["note"]["review_state"] == "pending_review"
        note_id = rec["note"]["note_id"]
        # Simulate restart by instantiating a fresh HorizonsService against the same SQLite store
        from dynamics_world.services.horizons import HorizonsService

        restarted_horizons = HorizonsService(rt.store, rt.clock, rt.handle)
        approved = restarted_horizons.review_note("p1", note_id, state="approved")
        assert approved is not None and approved["review_state"] == "approved"
        assert any(i["topic"] == "星辰航行" for i in restarted_horizons.list_interests("p1"))
    finally:
        rt.dispose()


def test_r2_plug11_zero_configs_and_plug12_b23_short_link(tmp_path: Path, monkeypatch: Any) -> None:
    # PLUG-12: b23.tv short link parsing and redirect resolution
    ref = parse_bilibili_video_ref("看看这个 https://b23.tv/AbCd123 挺有趣")
    assert ref is not None and ref["short_url"] == "https://b23.tv/AbCd123"

    async def _fake_get(url: str, **_kw: Any) -> HttpResponse:
        if "b23.tv" in url:
            return HttpResponse(status=200, url="https://www.bilibili.com/video/BV1xx411c7mD?p=1", headers={}, body=b"")
        body = '{"code":0,"data":{"bvid":"BV1xx411c7mD","aid":123,"cid":456,"title":"Demo","desc":"Hello","duration":60,"owner":{"name":"UP"}}}'
        return HttpResponse(status=200, url=url, headers={}, body=body.encode("utf-8"))

    monkeypatch.setattr("dynamics_world.adapters.bilibili.safe_http_get", _fake_get)
    adapter = BilibiliHorizonAdapter()
    cand = HorizonCandidate(persona_id="p1", source_id="s1", source_kind="bilibili", url="https://b23.tv/AbCd123")
    content = asyncio.run(adapter.fetch_content({"config": {"danmaku_enabled": False}}, cand.to_dict()))
    assert "Demo" in str(content.get("full_text") or "")

    # PLUG-11: explicit 0 values respected (not overwritten by truthy `or default`)
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    try:
        rt.snapshot.apply_config({"snapshot_cooldown_seconds": 0, "snapshot_proactive_cooldown_seconds": 0})
        assert rt.snapshot.snapshot_cooldown_seconds == 0.0
        assert rt.snapshot.snapshot_proactive_cooldown_seconds == 0.0
        rt.clock.apply_config({"narrative_outreach_hourly_budget": 0})
        assert rt.clock.outreach_hourly_budget == 0
        rt.horizons.apply_config({"poll_interval_seconds": 0, "digest_interval_seconds": 0})
        assert rt.horizons.min_poll_interval_seconds == 0.0
        assert rt.horizons.min_read_interval_seconds == 0.0
    finally:
        rt.dispose()


def test_r2_plug03_and_plug13_world_persona_meta_and_exception_stop(tmp_path: Path) -> None:
    class _ConvMgr:
        async def get_curr_conversation_id(self, umo: str) -> str:
            return "c1" if umo else ""

        async def get_conversation(self, umo: str, cid: str) -> Any:
            return SimpleNamespace(persona_id="Aria") if cid == "c1" else None

    ctx = SimpleNamespace(conversation_manager=_ConvMgr())
    ev = _FakeWorldEvent("/世界状态")
    _, gid, _, _, _, pid, _ = asyncio.run(resolve_world_event_meta(ctx, ev, lambda umo: umo.split(":")[-1]))
    assert pid == "Aria" and gid == "500"

    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    try:
        plugin = DynamicsWorldPlugin.__new__(DynamicsWorldPlugin)
        plugin.context = ctx
        plugin.runtime = rt

        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("world_boom")

        rt.commands.cmd_world_journal = _boom  # type: ignore[method-assign]

        async def _consume() -> None:
            try:
                async for _ in plugin.world_journal_command(ev):
                    pass
            except RuntimeError:
                pass

        asyncio.run(_consume())
        assert ev.llm_suppressed is True
        assert ev.stopped is True
    finally:
        rt.dispose()
