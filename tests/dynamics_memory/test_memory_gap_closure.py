"""Tests for v1-vs-v2 gap closure: social relations API, chat commands, LLM tools, and runtime config wiring."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import TurnEvent, reset_hub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import ChronicleEvent, CultureEntry, MemoryRecord
from dynamics_memory.services import index_text


class _FakeEvent:
    def __init__(self, umo: str, sender_id: str, sender_name: str) -> None:
        self.unified_msg_origin = umo
        self._sid = sender_id
        self._sname = sender_name

    def get_sender_id(self) -> str:
        return self._sid

    def get_sender_name(self) -> str:
        return self._sname

    def plain_result(self, text: str) -> str:
        return text


async def _collect_gen(gen: Any) -> list[str]:
    return [item async for item in gen]


def test_social_relations_tracking_api_and_privacy_filtering(tmp_path: Path) -> None:
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo = "qq:GroupMessage:9101"
        t0 = time.time() - 30
        asyncio.run(
            plugin.handle.bus.emit(
                "on_turn_ingested",
                TurnEvent(umo=umo, group_id="9101", sender_id="u1", sender_name="阿岚", text="今晚开黑吗", timestamp=t0),
            )
        )
        asyncio.run(
            plugin.handle.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo=umo,
                    group_id="9101",
                    sender_id="u2",
                    sender_name="诺亚",
                    text="走起！",
                    timestamp=t0 + 15,
                    metadata={"reply_to_sender_id": "u1"},
                ),
            )
        )

        # Upsert a high-intimacy friendly pair to verify tiers, tones & pagination
        st, up = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/relations/upsert",
                body={
                    "umo": umo,
                    "member_a": "u1",
                    "member_b": "u3",
                    "score": 260.5,
                    "hits": 420,
                    "friendly_score": 4.2,
                    "hostile_score": 0.2,
                    "active_days": 25,
                    "reasons": "回复、@、同话题",
                },
            )
        )
        assert st == 200 and up["relation"]["intimacy_level"] == "挚友" and up["relation"]["tone"] == "友好"

        st, rels = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/relations", query={"umo": umo, "q": "阿岚", "limit": "5"}
            )
        )
        assert st == 200 and rels["total"] == 2 and len(rels["items"]) == 2
        assert rels["items"][0]["member_a_name"] == "阿岚"
        assert len(rels["top_members"]) >= 2

        st, stats = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/stats", query={"umo": umo}))
        assert st == 200 and stats["relations_total"] == 2

        # Privacy hiding u3 removes u1<->u3 from GET /relations
        plugin.chronicle_service.hide_privacy_target(umo, "member", "u3", actor="u3")
        st, after_hide = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/relations", query={"umo": umo})
        )
        assert st == 200 and all("u3" not in (r["member_a"], r["member_b"]) for r in after_hide["items"])
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_chat_commands_and_llm_tools_end_to_end(tmp_path: Path) -> None:
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo = "qq:GroupMessage:9201"
        ev = _FakeEvent(umo, "u1", "安安")
        from dynamics_memory.models import EvidenceTurn
        source = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", text="我喜欢在雨天画水彩画"))
        rec = plugin.store.add_memory(
            MemoryRecord(umo=umo, content="安安喜欢在雨天画水彩画", importance=0.85, evidence_ids=[source.id]),
            indexed_tokens=index_text("安安喜欢在雨天画水彩画"),
        )
        from datetime import datetime as _dt

        now_dt = _dt.now()
        last_year_ts = now_dt.replace(year=now_dt.year - 1, day=min(now_dt.day, 28) if (now_dt.month == 2 and now_dt.day == 29) else now_dt.day).timestamp()
        plugin.chronicle_store.add_event(
            ChronicleEvent(
                umo=umo,
                kind="activity",
                title="秋日画展",
                detail="全群举办线上画展",
                participants=[{"uid": "u1", "role": 3}],
                status="admitted",
                event_at=last_year_ts,
            )
        )
        plugin.chronicle_store.upsert_culture(
            CultureEntry(umo=umo, name="水彩大师", kind="nickname", meaning="擅长画水彩的群友", status="approved")
        )

        # Commands
        out_status = asyncio.run(_collect_gen(plugin.cmd_memory(ev)))
        assert "有效记忆：1" in out_status[0]

        out_search = asyncio.run(_collect_gen(plugin.cmd_search_memory(ev, "水彩画")))
        assert "水彩画" in out_search[0]

        out_culture = asyncio.run(_collect_gen(plugin.cmd_culture(ev, "水彩")))
        assert "水彩大师" in out_culture[0]

        out_otd = asyncio.run(_collect_gen(plugin.cmd_on_this_day(ev)))
        assert "秋日画展" in out_otd[0]

        out_bio = asyncio.run(_collect_gen(plugin.cmd_biography(ev)))
        assert "安安" in out_bio[0]

        out_chr = asyncio.run(_collect_gen(plugin.cmd_chronicle(ev)))
        assert "群史记" in out_chr[0]

        out_lrn = asyncio.run(_collect_gen(plugin.cmd_learning_status(ev)))
        assert "社交学习与群关系" in out_lrn[0]

        out_hide = asyncio.run(_collect_gen(plugin.cmd_privacy_hide(ev)))
        assert "已立即隐藏" in out_hide[0]
        out_restore = asyncio.run(_collect_gen(plugin.cmd_privacy_restore(ev)))
        assert "已恢复" in out_restore[0]

        # LLM tools
        recalled = asyncio.run(plugin.memory_recall(ev, "水彩画", top_k=3))
        assert recalled["ok"] is True and recalled["count"] == 1

        # memory_store defaults to disabled unless enabled in config
        denied = asyncio.run(plugin.memory_store(ev, "新事实"))
        assert denied["ok"] is False
        plugin.config["agent_tools_enable_memorize_tool"] = True
        stored = asyncio.run(plugin.memory_store(ev, "安安新买了颜料", atom_type="factual", importance=0.8))
        assert stored["ok"] is True and stored["memory_id"] > 0

        social = asyncio.run(plugin.query_group_social(ev))
        assert social["ok"] is True

        culture_tool = asyncio.run(plugin.query_group_chronicle(ev, "水彩", kind="culture"))
        assert culture_tool["ok"] is True and len(culture_tool["items"]) == 1

        # Forget command removes original memory
        out_forget = asyncio.run(_collect_gen(plugin.cmd_forget(ev, str(rec.id))))
        assert "已遗忘记忆" in out_forget[0]
        assert plugin.store.get_memory(rec.id).status == "forgotten"  # type: ignore[union-attr]

        # Commands catalog API
        st, cat = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/commands"))
        assert st == 200 and any(c["name"] == "memory_recall" for c in cat["items"])
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_runtime_config_wiring_and_maintenance_automation(tmp_path: Path) -> None:
    reset_hub()
    plugin = DynamicsMemoryPlugin(
        data_dir=tmp_path / "memory",
        config={
            "access_control_disabled_ids": "9999",
            "recall_engine_min_importance_for_retrieval": 0.5,
            "recall_engine_memory_type_filter": "event_only",
            "chronicle_history_bio_points": 4,
            "chronicle_history_bio_events": 1,
            "forgetting_agent_auto_cleanup_enabled": True,
            "forgetting_agent_cleanup_days_threshold": 30,
            "forgetting_agent_cleanup_importance_threshold": 0.3,
            "memory_dedup_enabled": True,
        },
    )
    try:
        # 1. Disabled group is skipped on turn ingestion
        asyncio.run(
            plugin.handle.bus.emit(
                "on_turn_ingested",
                TurnEvent(umo="qq:GroupMessage:9999", group_id="9999", sender_id="u1", sender_name="X", text="应忽略"),
            )
        )
        assert plugin.store.list_evidence(umo="qq:GroupMessage:9999")["total"] == 0

        # 2. Recall min_importance & memory_type_filter take effect at runtime
        umo = "qq:GroupMessage:9301"
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="高重要度事实：周三发版", atom_type="factual", importance=0.8),
            indexed_tokens=index_text("高重要度事实：周三发版"),
        )
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="低重要度事实：周三发版随口一提", atom_type="factual", importance=0.2),
            indexed_tokens=index_text("低重要度事实：周三发版随口一提"),
        )
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="非事实类型：周三发版偏好", atom_type="preference", importance=0.9),
            indexed_tokens=index_text("非事实类型：周三发版偏好"),
        )
        hits = asyncio.run(plugin.recall_service.recall(umo, "周三发版", top_k=5))
        assert len(hits) == 1 and "高重要度事实" in hits[0].content

        # 3. Custom chronicle bio thresholds take effect
        plugin.chronicle_store.add_event(
            ChronicleEvent(
                umo=umo,
                kind="help",
                title="协助排障",
                detail="帮忙修复问题",
                importance=2,
                participants=[{"uid": "u1", "role": 1}],
                status="admitted",
            )
        )
        assert plugin.chronicle_service.evaluate_member_tier(umo, "u1")["tier"] == "小传"

        # 4. Maintenance archives stale low-importance memories and deduplicates exact duplicates
        old_ts = time.time() - 60 * 86400
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="过期琐事", importance=0.1, created_at=old_ts, last_accessed_at=old_ts)
        )
        plugin.store.add_memory(MemoryRecord(umo=umo, content="完全重复的事实", importance=0.7))
        plugin.store.add_memory(MemoryRecord(umo=umo, content="完全重复的事实", importance=0.6))
        maint = plugin.extraction_service.run_maintenance(umo)
        assert maint["archived"] == 1 and maint["deduped"] == 1
    finally:
        plugin.dispose()
        reset_hub()
