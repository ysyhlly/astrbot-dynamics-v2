"""R2 regression tests for dynamics_memory (XMOD-01/02, WEB-04/09, PLUG-03/07/11/13)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import LearningTrait, MemoryRecord
from dynamics_memory.services.commands import extract_after_cmd, resolve_event_persona
from dynamics_memory.services.text_utils import index_text


class _FakeCmdEvent:
    def __init__(self, msg: str, *, umo: str = "qq:GroupMessage:100", sender: str = "u1", is_admin: bool = False) -> None:
        self.message_str = msg
        self.unified_msg_origin = umo
        self._sender = sender
        self._is_admin = is_admin
        self.llm_suppressed = False
        self.stopped = False
        self.message_obj = SimpleNamespace(message=[])

    def get_sender_id(self) -> str:
        return self._sender

    def get_sender_name(self) -> str:
        return "Tester"

    def is_admin(self) -> bool:
        return self._is_admin

    def should_call_llm(self, val: bool) -> None:
        self.llm_suppressed = bool(val)

    def stop_event(self) -> None:
        self.stopped = True

    def plain_result(self, text: str) -> str:
        return text


def test_r2_xmod02_memory_base_diff_legacy_migration_and_reset(tmp_path: Path) -> None:
    hub = DynamicsHub()
    base = {"chronicle_style": "gossip", "access_control_disabled_ids": "9999"}
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config=base)
    try:
        # Reverting chronicle_style from native "gossip" back to schema default "official" MUST persist
        asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/memory/config",
                body={"config": {"chronicle_style": "official"}},
            )
        )
        saved = plugin.store.get_setting("plugin_config", {})
        assert saved["_diff_version"] == 2
        assert saved["chronicle_style"] == "official"
    finally:
        plugin.dispose()

    # Reload with same native base -> stays "official"
    hub2 = DynamicsHub()
    plugin2 = DynamicsMemoryPlugin(hub=hub2, data_dir=tmp_path, config=base)
    try:
        assert plugin2.config["chronicle_style"] == "official"
        assert plugin2.config["access_control_disabled_ids"] == "9999"

        # Full reset writes diff against base_config so restart matches runtime
        asyncio.run(hub2.panel.dispatch("POST", "/api/dynamics/memory/config", body={"reset": True}))
        assert plugin2.config["access_control_disabled_ids"] == ""
    finally:
        plugin2.dispose()

    hub3 = DynamicsHub()
    plugin3 = DynamicsMemoryPlugin(hub=hub3, data_dir=tmp_path, config=base)
    try:
        assert plugin3.config["access_control_disabled_ids"] == ""
        assert plugin3.config["chronicle_style"] == "official"

        # Legacy unversioned full dump auto-migrates on startup
        plugin3.store.set_setting(
            "plugin_config",
            {"chronicle_style": "gossip", "access_control_disabled_ids": "1234", "extra_noise": 1},
        )
    finally:
        plugin3.dispose()

    hub4 = DynamicsHub()
    plugin4 = DynamicsMemoryPlugin(hub=hub4, data_dir=tmp_path, config=base)
    try:
        migrated = plugin4.store.get_setting("plugin_config", {})
        assert migrated["_diff_version"] == 2
        assert "chronicle_style" not in migrated  # equals base "gossip"
        assert migrated["access_control_disabled_ids"] == "1234"
        assert "extra_noise" not in migrated
    finally:
        plugin4.dispose()


def test_r2_web04_members_slimming_and_web09_graph_edge_umo(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:777"
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo, member_id="u1",
                category="relationship", trait_key="rel0", value={"text": "朋友"}, status="active",
            )
        )
        for i in range(10):
            plugin.store.upsert_trait(
                LearningTrait(
                    umo=umo, member_id="u1",
                    category="affection", trait_key=f"aff{i}", value={"text": f"好感度记录 {i}" * 20}, status="active",
                )
            )
            plugin.store.upsert_trait(
                LearningTrait(
                    umo=umo, member_id="u1",
                    category="preference", trait_key=f"pref{i}", value={"text": f"喜欢{i}"}, status="active",
                )
            )
        plugin.relation_store.upsert_member(umo, "u1", "Alice")
        plugin.relation_store.upsert_member(umo, "u2", "Bob")
        plugin.relation_store.upsert_relation(umo, "u1", "u2", score=5.0, hits=4, reasons="挚友")

        async def _run() -> None:
            slim = await hub.panel.dispatch("GET", "/api/dynamics/memory/members", query={"umo": umo})
            item = slim["items"][0]
            assert item["trait_count"] == 21
            assert "traits" not in item
            assert len(item["relations"]) == 1
            assert len(item["preferences"]) <= 6

            full = await hub.panel.dispatch(
                "GET", "/api/dynamics/memory/members", query={"umo": umo, "include_traits": "1"}
            )
            assert len(full["items"][0]["traits"]) == 21

            graph_single = await hub.panel.dispatch("GET", "/api/dynamics/memory/relations/graph", query={"umo": umo})
            assert graph_single["edges"][0]["umo"] == umo
            graph_global = await hub.panel.dispatch("GET", "/api/dynamics/memory/relations/graph", query={})
            assert graph_global["edges"][0]["umo"] == umo

        asyncio.run(_run())
    finally:
        plugin.dispose()


def test_r2_plug03_async_persona_resolution_and_alias(tmp_path: Path) -> None:
    _ = tmp_path

    class _ConvMgr:
        async def get_curr_conversation_id(self, umo: str) -> str:
            return "cid-1" if umo else ""

        async def get_conversation(self, umo: str, cid: str) -> Any:
            return SimpleNamespace(persona_id="LunaRaw") if cid == "cid-1" else None

    ctx = SimpleNamespace(conversation_manager=_ConvMgr())
    ev = _FakeCmdEvent("/搜索记忆 test", umo="qq:GroupMessage:42")
    pid = asyncio.run(
        resolve_event_persona(
            ctx, ev, {"filtering_settings_persona_aliases": {"LunaRaw": "LunaCanonical"}}
        )
    )
    assert pid == "LunaCanonical"


def test_r2_plug07_plug11_and_plug13_commands_zero_threshold_and_exception_stop(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={
            "importance_decay_protected_importance_threshold": 0,
            "recall_engine_min_similarity_for_retrieval": 0.0,
        },
    )
    try:
        # PLUG-11: explicit 0 preserved in recall config & retrieval path
        assert plugin.runtime.recall_service.config["importance_decay_protected_importance_threshold"] == 0
        assert plugin.runtime.recall_service.config["recall_engine_min_similarity_for_retrieval"] == 0.0
        plugin.store.add_memory(
            MemoryRecord(umo="qq:GroupMessage:100", content="咖啡豆烘焙记录", importance=0.1),
            indexed_tokens=index_text("咖啡豆烘焙记录"),
        )
        hits = asyncio.run(plugin.runtime.recall_service.recall("qq:GroupMessage:100", "咖啡豆", use_vector=False))
        assert len(hits) == 1

        # PLUG-07: multi-word query extraction & @ + top_n relation graph parsing
        ev_multi = _FakeCmdEvent("/搜索记忆 咖啡 拿铁 拿铁豆")
        assert extract_after_cmd(ev_multi, "咖啡") == "咖啡 拿铁 拿铁豆"

        plugin.relation_store.upsert_member("qq:GroupMessage:100", "u1", "张三")
        plugin.relation_store.upsert_member("qq:GroupMessage:100", "u2", "李四")
        plugin.relation_store.upsert_relation("qq:GroupMessage:100", "u1", "u2", score=4.0, hits=3, reasons="搭档")
        ev_graph = _FakeCmdEvent("/关系图 @张三 5", umo="qq:GroupMessage:100")
        res = asyncio.run(plugin.commands.cmd_relation_graph("qq:GroupMessage:100", target="@张三 5"))
        assert res["ok"] is True and "张三" in res["text"]
        assert ev_graph.message_str.startswith("/关系图")

        # PLUG-13: command exception still suppresses LLM and calls stop_event()
        async def _boom(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("simulated_crash")

        plugin.commands.cmd_search = _boom  # type: ignore[method-assign]
        ev_err = _FakeCmdEvent("/搜索记忆 crash")

        async def _consume() -> None:
            try:
                async for _ in plugin.cmd_search_memory(ev_err, "crash"):
                    pass
            except RuntimeError:
                pass

        asyncio.run(_consume())
        assert ev_err.llm_suppressed is True
        assert ev_err.stopped is True
    finally:
        plugin.dispose()
