"""Latency optimization tests for dynamics_world and steam_monitor (cache, arun offload, minimal tier)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from steam_monitor.runtime import SteamMonitorRuntime

from chat_dynamics.sdk import ReplyContext, reset_hub
from dynamics_world.models import ReadingNote, WorldBook, WorldEntry
from dynamics_world.runtime import DynamicsWorldRuntime


def test_worldbook_read_cache_hits_and_invalidates_on_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_cache.db")
    try:
        rt.worldbook.save_card(
            {
                "id": "card_a",
                "persona_id": "alice",
                "name": "Alice",
                "description": "守塔人",
                "character_book": {
                    "name": "Alice书",
                    "entries": [{"uid": "u_tower", "keys": ["灯塔"], "content": "老灯塔在海边"}],
                },
            }
        )
        rt.worldbook.save_worldbook(
            {
                "id": "wb_global",
                "name": "全局设定",
                "entries": [{"uid": "u_star", "keys": ["星辰"], "content": "星辰历法"}],
            }
        )

        counts = {"card": 0, "cards": 0, "books": 0}
        orig_get_card = rt.store.get_card_by_persona
        orig_list_cards = rt.store.list_cards
        orig_list_books = rt.store.list_worldbooks

        def _spy_get_card(pid: str) -> Any:
            counts["card"] += 1
            return orig_get_card(pid)

        def _spy_list_cards() -> Any:
            counts["cards"] += 1
            return orig_list_cards()

        def _spy_list_books() -> Any:
            counts["books"] += 1
            return orig_list_books()

        monkeypatch.setattr(rt.store, "get_card_by_persona", _spy_get_card)
        monkeypatch.setattr(rt.store, "list_cards", _spy_list_cards)
        monkeypatch.setattr(rt.store, "list_worldbooks", _spy_list_books)

        # Cold reads populate cache
        assert rt.worldbook.get_card_by_persona("alice") is not None
        book_ids = rt.worldbook.resolve_persona_book_ids("alice")
        m1 = rt.worldbook.match("灯塔与星辰", book_ids=book_ids)
        assert len(m1.matched) == 2
        assert counts == {"card": 1, "cards": 1, "books": 1}

        # Warm reads hit cache with ZERO additional SQLite reads
        assert rt.worldbook.get_card_by_persona("alice") is not None
        assert rt.worldbook.resolve_persona_book_ids("alice") == book_ids
        m2 = rt.worldbook.match("灯塔与星辰", book_ids=book_ids)
        assert len(m2.matched) == 2
        assert counts == {"card": 1, "cards": 1, "books": 1}

        # Direct store write invalidates cache immediately
        v0 = rt.worldbook.cache_version
        rt.store.save_worldbook(
            WorldBook(
                id="wb_direct",
                name="直写设定",
                entries=[WorldEntry(uid="u_dir", keys=["雪原"], content="北方雪原")],
            )
        )
        assert rt.worldbook.cache_version > v0
        m3 = rt.worldbook.match("去雪原")
        assert any("北方雪原" in item.entry.content for item in m3.matched)
        assert counts["books"] == 2

        # Mutate entry and delete_worldbook both invalidate cache
        v1 = rt.worldbook.cache_version
        rt.worldbook.mutate_worldbook_entry("wb_global", action="toggle", entry_data={"uid": "u_star", "enabled": False})
        assert rt.worldbook.cache_version > v1
        assert rt.worldbook.match("星辰", book_ids=["wb_global"]).matched == []

        v2 = rt.worldbook.cache_version
        assert rt.store.delete_card("card_a") is True
        assert rt.worldbook.cache_version > v2
        assert rt.worldbook.get_card_by_persona("alice") is None
    finally:
        rt.dispose()
        reset_hub()


def test_before_reply_context_runs_off_event_loop_via_arun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        reset_hub()
        rt = DynamicsWorldRuntime(db_path=tmp_path / "world_arun.db")
        try:
            rt.worldbook.save_worldbook(
                {
                    "id": "wb1",
                    "name": "设定",
                    "entries": [{"uid": "e1", "keys": ["钟楼"], "content": "钟楼整点报时"}],
                }
            )
            loop_tid = threading.get_ident()
            seen_tids: list[int] = []
            orig_match = rt.worldbook.match

            def _spy_match(*a: Any, **kw: Any) -> Any:
                seen_tids.append(threading.get_ident())
                return orig_match(*a, **kw)

            monkeypatch.setattr(rt.worldbook, "match", _spy_match)
            ctx = await rt.before_reply_context(
                ReplyContext(umo="qq:g1", group_id="g1", persona_id="alice", trigger_text="看看钟楼")
            )
            assert any("[worldbook]" in b for b in ctx.system_blocks)
            assert seen_tids and all(tid != loop_tid for tid in seen_tids)
        finally:
            rt.dispose()
            reset_hub()

    asyncio.run(_run())


def test_before_reply_context_minimal_tier_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        reset_hub()
        rt = DynamicsWorldRuntime(db_path=tmp_path / "world_min.db")
        try:
            pid = "alice"
            rt.worldbook.save_card(
                {
                    "id": "c_alice",
                    "persona_id": pid,
                    "name": "Alice",
                    "description": "温柔的图书管理员",
                }
            )
            rt.worldbook.save_worldbook(
                {
                    "id": "wb_m",
                    "name": "设定集",
                    "entries": [{"uid": "u1", "keys": ["深海"], "content": "深海图书馆位于海沟底部"}],
                }
            )
            rt.store.save_note(
                ReadingNote(
                    note_id="n1",
                    persona_id=pid,
                    title="深海生态志",
                    digest="关于深海发光水母与生态的观察笔记",
                    reflection="发光水母在海沟底部很迷人",
                    created_at=time.time(),
                )
            )

            wb_calls = 0
            hz_calls = 0
            orig_wb = rt.worldbook.match
            orig_hz = rt.horizons.build_context_block

            def _spy_wb(*a: Any, **kw: Any) -> Any:
                nonlocal wb_calls
                wb_calls += 1
                return orig_wb(*a, **kw)

            def _spy_hz(*a: Any, **kw: Any) -> Any:
                nonlocal hz_calls
                hz_calls += 1
                return orig_hz(*a, **kw)

            monkeypatch.setattr(rt.worldbook, "match", _spy_wb)
            monkeypatch.setattr(rt.horizons, "build_context_block", _spy_hz)

            # 1. inject_mode="extra" + minimal tier -> compact world_now only; skips worldbook & horizons & extra card
            rt.config_service.update({"inject_mode": "extra"})
            ctx_min_extra = await rt.before_reply_context(
                ReplyContext(
                    umo="qq:group:1", group_id="1", persona_id=pid,
                    trigger_text="深海发光水母", extra={"context_tier": "minimal"},
                )
            )
            tags_extra = [b.split("]", 1)[0].lstrip("[") for b in ctx_min_extra.system_blocks]
            assert tags_extra == ["world_now"]
            now_body = ctx_min_extra.system_blocks[0].split("\n", 1)[1]
            assert len(now_body) <= 120
            assert wb_calls == 0 and hz_calls == 0

            # 2. inject_mode="both" (static system placement) + minimal tier -> keeps world_card + compact world_now
            rt.config_service.update({"inject_mode": "both"})
            ctx_min_sys = await rt.before_reply_context(
                ReplyContext(
                    umo="qq:group:1", group_id="1", persona_id=pid,
                    trigger_text="深海发光水母", extra={"context_tier": "minimal"},
                )
            )
            tags_sys = [b.split("]", 1)[0].lstrip("[") for b in ctx_min_sys.system_blocks]
            assert tags_sys == ["world_card", "world_now"]
            assert wb_calls == 0 and hz_calls == 0

            # 3. full tier -> injects world_card, world_now, worldbook, world_horizons
            ctx_full = await rt.before_reply_context(
                ReplyContext(
                    umo="qq:group:1", group_id="1", persona_id=pid,
                    trigger_text="最近看了什么深海发光水母", extra={"context_tier": "full"},
                )
            )
            joined = "\n".join(ctx_full.system_blocks)
            assert "[world_card]" in joined and "[world_now]" in joined
            assert "[worldbook]" in joined and "[world_horizons]" in joined
            assert wb_calls == 1 and hz_calls == 1
        finally:
            rt.dispose()
            reset_hub()

    asyncio.run(_run())


def test_steam_monitor_before_reply_context_minimal_tier_fast_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        reset_hub()
        rt = SteamMonitorRuntime(tmp_path / "steam_min", config={"enabled": True, "enable_context_injection": True})
        rt.start(start_poller=False)
        try:
            calls = 0

            def _fake_players(umo: str, group_id: str) -> list[dict[str, Any]]:
                nonlocal calls
                calls += 1
                return [{"player_name": "Alex", "game_name": "CS2", "game_id": "730", "duration_text": "30分钟"}]

            monkeypatch.setattr(rt, "_active_players_for_group", _fake_players)

            # minimal tier returns immediately without querying active players
            ctx_min = await rt.before_reply_context(
                ReplyContext(
                    umo="qq:GroupMessage:100", group_id="100", persona_id="p1",
                    trigger_text="有人在玩steam吗", extra={"context_tier": "minimal"},
                )
            )
            assert not ctx_min.system_blocks
            assert calls == 0

            # full tier queries active players and injects steam_playing
            ctx_full = await rt.before_reply_context(
                ReplyContext(
                    umo="qq:GroupMessage:100", group_id="100", persona_id="p1",
                    trigger_text="有人在玩steam吗", extra={"context_tier": "full"},
                )
            )
            assert any("[steam_playing]" in b for b in ctx_full.system_blocks)
            assert calls == 1
        finally:
            await rt.astop()
            reset_hub()

    asyncio.run(_run())
