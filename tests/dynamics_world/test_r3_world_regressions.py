"""R3 regression tests for dynamics_world: entry merge, card.source, status=all, zero-config, diff_version, stale persona."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from chat_dynamics.sdk import get_hub, reset_hub
from dynamics_world.models import HorizonCandidate
from dynamics_world.runtime import DynamicsWorldRuntime, derive_group_id
from dynamics_world.services.commands_tools import resolve_world_event_meta


def test_r3_web01_worldbook_entry_upsert_preserves_advanced_fields(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    try:
        wb = rt.worldbook.save_worldbook(
            {
                "id": "wb_trial",
                "name": "魔女审判世界书",
                "entries": [
                    {
                        "uid": "ent_1",
                        "name": "牢屋敷",
                        "keys": ["牢屋敷"],
                        "secondary_keys": ["铁门", "庭院"],
                        "content": "旧内容",
                        "scenarios": ["牢屋敷日常", "魔女裁判"],
                        "behavior": "保持克制与笔谈口吻",
                        "constant": False,
                        "enabled": True,
                        "priority": 100,
                        "case_sensitive": True,
                        "match_whole_word": True,
                        "selective": True,
                    }
                ],
            }
        )
        assert wb["id"] == "wb_trial"
        # Simulate frontend editor sending only the 7 basic fields
        updated = rt.worldbook.mutate_worldbook_entry(
            "wb_trial",
            action="upsert",
            entry_data={
                "uid": "ent_1",
                "name": "牢屋敷（修订）",
                "keys": ["牢屋敷", "牢房"],
                "content": "新内容",
                "priority": 120,
                "constant": False,
                "enabled": True,
            },
        )
        ent = updated["entries"][0]
        assert ent["name"] == "牢屋敷（修订）"
        assert ent["content"] == "新内容"
        assert ent["priority"] == 120
        assert ent["behavior"] == "保持克制与笔谈口吻"
        assert ent["scenarios"] == ["牢屋敷日常", "魔女裁判"]
        assert ent["secondary_keys"] == ["铁门", "庭院"]
        assert ent["selective"] is True
        assert ent["case_sensitive"] is True
        assert ent["match_whole_word"] is True
    finally:
        rt.dispose()
        reset_hub()


def test_r3_plug01_save_card_partial_preserves_source(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    try:
        v2_card = rt.worldbook.save_card(
            {
                "spec": "chara_card_v2",
                "spec_version": "2.0",
                "data": {"name": "夏目安安", "description": "作家少女", "first_mes": "你好"},
            }
        )
        assert v2_card["source"] == "tavern_v2"
        edited_v2 = rt.worldbook.save_card({"id": v2_card["id"], "description": "修订后的简介"})
        assert edited_v2["source"] == "tavern_v2"
        assert edited_v2["first_mes"] == "你好"

        plugin_card = rt.worldbook.save_card({"id": "card_plg", "name": "原创卡", "description": "初版"})
        assert plugin_card["source"] == "plugin"
        edited_plg = rt.worldbook.save_card({"id": "card_plg", "description": "二版"})
        assert edited_plg["source"] == "plugin"
    finally:
        rt.dispose()
        reset_hub()


def test_r3_web02_candidates_status_all_case_insensitive(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    hub = get_hub()
    try:
        for idx, st in enumerate(("new", "read", "skipped")):
            rt.store.upsert_candidate(
                HorizonCandidate(
                    persona_id="anan",
                    source_id="src1",
                    provider_id="builtin:rss",
                    source_kind="rss",
                    external_id=f"ext_{idx}",
                    title=f"cand_{st}",
                    status=st,
                )
            )
        assert rt.store.count_candidates("anan", status="new") == 1
        assert rt.store.count_candidates("anan", status="all") == 3
        assert rt.store.count_candidates("anan", status="ALL") == 3
        assert len(rt.store.list_candidates("anan", status="ALL")) == 3

        res = asyncio.run(
            hub.panel.dispatch("GET", "/api/dynamics/world/horizons/candidates", query={"persona_id": "anan", "status": "ALL"})
        )
        assert res["ok"] is True
        assert res["data"]["total"] == 3
        assert len(res["data"]["items"]) == 3
    finally:
        rt.dispose()
        reset_hub()


def test_r3_plug05_worldbook_zero_config_respected(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world.sqlite3")
    try:
        rt.worldbook.apply_config({"max_constant_entries": 0, "scan_history_turns": 0})
        assert rt.worldbook.max_constant_entries == 0
        assert rt.worldbook.scan_history_turns == 0
    finally:
        rt.dispose()
        reset_hub()


def test_r3_plug06_world_config_no_redundant_write_after_diff_v2(tmp_path: Path) -> None:
    reset_hub()
    db_path = tmp_path / "world.sqlite3"
    rt1 = DynamicsWorldRuntime(db_path=db_path, config={"timezone": "Asia/Shanghai"})
    rt1.config_service.update({"persona_id": "wb_natsuume_anan"})
    rt1.dispose()
    reset_hub()

    # Reopening an already-v2 DB must NOT trigger save_config_overrides during init
    with patch("dynamics_world.store.world_store.WorldSQLiteStore.save_config_overrides") as mock_save:
        rt2 = DynamicsWorldRuntime(db_path=db_path, config={"timezone": "Asia/Shanghai"})
        try:
            assert mock_save.call_count == 0
            assert rt2.config_service.effective()["persona_id"] == "wb_natsuume_anan"
        finally:
            rt2.dispose()
            reset_hub()


def test_r3_plug03_world_stale_or_none_conv_persona_falls_back(tmp_path: Path) -> None:
    class _FakeConvMgr:
        async def get_curr_conversation_id(self, umo: str) -> str:
            return "cid_1"

        async def get_conversation(self, umo: str, cid: str):
            return SimpleNamespace(persona_id="deleted_legacy_persona")

    class _FakePersonaMgr:
        def get_persona_v3_by_id(self, pid: str):
            return {"name": "wb_natsuume_anan"} if pid == "wb_natsuume_anan" else None

        async def get_default_persona_v3(self, umo: str = ""):
            return {"name": "wb_natsuume_anan", "prompt": "anan"}

    ctx = SimpleNamespace(conversation_manager=_FakeConvMgr(), persona_manager=_FakePersonaMgr())
    ev = SimpleNamespace(unified_msg_origin="雪团:GroupMessage:185472488")
    _, _, _, _, _, pid, _ = asyncio.run(resolve_world_event_meta(ctx, ev, derive_group_id))
    assert pid == "wb_natsuume_anan"

    ev_none = SimpleNamespace(unified_msg_origin="雪团:GroupMessage:185472488", persona_id="[%None]")
    _, _, _, _, _, pid2, _ = asyncio.run(resolve_world_event_meta(ctx, ev_none, derive_group_id))
    assert pid2 == "wb_natsuume_anan"
