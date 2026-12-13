"""R3 regression tests for dynamics_memory: persona_aliases in runtime hooks, status=all, zero-config, stale persona."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from dynamics_memory.models import ChronicleEvent, CultureEntry, LearningTrait, MemoryRecord, ReviewItem
from dynamics_memory.services.commands import normalize_persona_id, resolve_event_persona
from dynamics_memory.services.runtime import DynamicsMemoryRuntime


def test_r3_plug02_runtime_hooks_normalize_persona_aliases(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(
        tmp_path / "mem.db",
        config={"filtering_settings_persona_aliases": "default=wb_natsuume_anan", "enable_vectors": False},
        hub=hub,
    )
    try:
        umo = "萨玛尔托利亚:GroupMessage:1001"
        from dynamics_memory.models import EvidenceTurn
        src = rt.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", text="安安最喜欢在雨天喝抹茶拿铁", persona_id="wb_natsuume_anan"))
        rt.store.add_memory(
            MemoryRecord(umo=umo, persona_id="wb_natsuume_anan", atom_type="factual", content="安安最喜欢在雨天喝抹茶拿铁", evidence_ids=[src.id]),
            indexed_tokens="安安 喜欢 雨天 抹茶 拿铁",
        )
        # 1. Ingest turn & reply with raw persona_id='default' -> persisted as 'wb_natsuume_anan'
        asyncio.run(
            rt._on_turn_ingested(
                TurnEvent(umo=umo, group_id="1001", persona_id="default", sender_id="u1", sender_name="Alice", text="今天喝抹茶拿铁")
            )
        )
        asyncio.run(
            rt._on_reply_sent(
                ReplySentEvent(umo=umo, group_id="1001", persona_id="default", reply_text="抹茶拿铁好喝！")
            )
        )
        ev_rows = rt.store.fetchall("SELECT persona_id FROM evidence WHERE umo = ? ORDER BY id ASC", (umo,))
        assert [r["persona_id"] for r in ev_rows] == ["wb_natsuume_anan"] * 3

        # 2. before_reply_context with ctx.persona_id='default' recalls wb_natsuume_anan memory
        ctx = ReplyContext(umo=umo, group_id="1001", persona_id="default", sender_id="u1", trigger_text="抹茶拿铁")
        asyncio.run(rt._before_reply_context(ctx))
        assert len(ctx.extra.get("memory_hits") or []) >= 1
        assert "抹茶拿铁" in ctx.extra["memory_hits"][0]["content"]
    finally:
        rt.dispose()


def test_r3_web02_memory_status_all_case_insensitive(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(tmp_path / "mem.db", config={"enable_vectors": False}, hub=hub)
    try:
        umo = "g:GroupMessage:2002"
        rt.store.add_memory(MemoryRecord(umo=umo, content="m1", status="active"))
        rt.store.add_memory(MemoryRecord(umo=umo, content="m2", status="dormant"))
        rt.store.enqueue_review(ReviewItem(umo=umo, domain="memory", kind="memory_conflict", target_id="1", title="r1", payload={}))
        r2 = rt.store.enqueue_review(ReviewItem(umo=umo, domain="memory", kind="memory_conflict", target_id="2", title="r2", payload={}))
        rt.store.set_review_status(r2.id, "rejected")
        rt.store.traits.upsert_trait(LearningTrait(umo=umo, category="slang", trait_key="k1", value={"text": "v1"}, status="active"))
        rt.store.traits.upsert_trait(LearningTrait(umo=umo, category="slang", trait_key="k2", value={"text": "v2"}, status="archived"))
        rt.chronicle_store.add_event(ChronicleEvent(umo=umo, kind="activity", title="e1", detail="d1", status="admitted"))
        rt.chronicle_store.add_event(ChronicleEvent(umo=umo, kind="activity", title="e2", detail="d2", status="pending"))
        rt.chronicle_store.upsert_culture(CultureEntry(umo=umo, name="c1", kind="slang", meaning="m1", status="approved"))
        rt.chronicle_store.upsert_culture(CultureEntry(umo=umo, name="c2", kind="slang", meaning="m2", status="pending"))

        for path, expected in (
            ("/api/dynamics/memory/memories", 2),
            ("/api/dynamics/memory/reviews", 2),
            ("/api/dynamics/memory/traits", 2),
            ("/api/dynamics/memory/chronicle/events", 2),
            ("/api/dynamics/memory/chronicle/culture", 2),
        ):
            res = asyncio.run(hub.panel.dispatch("GET", path, query={"umo": umo, "status": "ALL"}))
            assert len(res["items"]) == expected, f"{path} failed for status=ALL: {res}"
    finally:
        rt.dispose()


def test_r3_plug05_memory_zero_config_values_respected(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rt = DynamicsMemoryRuntime(
        tmp_path / "mem.db",
        config={
            "forgetting_agent_cleanup_days_threshold": 1,
            "forgetting_agent_cleanup_importance_threshold": 0.0,
            "learning_max_jargon_per_turn": 0,
            "learning_relation_adjacency_weight": 0.0,
            "learning_relation_reply_weight": 0.0,
            "learning_relation_at_weight": 0.0,
        },
        hub=hub,
    )
    try:
        umo = "g:GroupMessage:3003"
        old_ts = time.time() - 5 * 86400.0
        rec = rt.store.add_memory(MemoryRecord(umo=umo, content="low imp", importance=0.1, last_accessed_at=old_ts))
        rt.store.execute("UPDATE memories SET last_accessed_at = ? WHERE id = ?", (old_ts, rec.id))
        # importance_threshold=0.0 means importance < 0.0 never archives anything
        maint = rt.extraction_service.run_maintenance(umo)
        assert maint["archived"] == 0

        # learning_max_jargon_per_turn=0 suppresses all slang injection
        rt.store.traits.upsert_trait(
            LearningTrait(umo=umo, category="slang", trait_key="梗1", value={"text": "测试黑话"}, status="active")
        )
        block = rt.learning_service.build_reply_context_block(umo, config=rt.config)
        assert "梗1" not in block

        # Zero weights do not fall back to defaults (1.5 / 8.0 / 5.0)
        now = time.time()
        asyncio.run(
            rt._on_turn_ingested(TurnEvent(umo=umo, group_id="3003", sender_id="u1", sender_name="A", text="hi", timestamp=now))
        )
        asyncio.run(
            rt._on_turn_ingested(
                TurnEvent(
                    umo=umo,
                    group_id="3003",
                    sender_id="u2",
                    sender_name="B",
                    text="yo",
                    timestamp=now + 5.0,
                    metadata={"reply_to_sender_id": "u1", "mentioned_ids": ["u1"]},
                )
            )
        )
        rel = rt.store.fetchone("SELECT score FROM social_relations WHERE umo = ?", (umo,))
        assert rel is None or float(rel["score"]) == 0.0
    finally:
        rt.dispose()


def test_r3_plug03_memory_stale_conv_persona_falls_back() -> None:
    assert normalize_persona_id("[%None]", {"filtering_settings_persona_aliases": "default=anan"}) == ""

    class _FakeConvMgr:
        async def get_curr_conversation_id(self, umo: str) -> str:
            return "cid_1"

        async def get_conversation(self, umo: str, cid: str):
            return SimpleNamespace(persona_id="stale_deleted_persona")

    class _FakePersonaMgr:
        def get_persona_v3_by_id(self, pid: str):
            return {"name": "wb_natsuume_anan"} if pid == "wb_natsuume_anan" else None

        async def get_default_persona_v3(self, umo: str = ""):
            return {"name": "wb_natsuume_anan"}

    ctx = SimpleNamespace(conversation_manager=_FakeConvMgr(), persona_manager=_FakePersonaMgr())
    ev = SimpleNamespace(unified_msg_origin="雪团:GroupMessage:185472488")
    pid = asyncio.run(resolve_event_persona(ctx, ev, {"filtering_settings_use_persona_filtering": True}))
    assert pid == "wb_natsuume_anan"
