"""Tests for Group Chronicle (tiers, multi-source verification, volumes, instant privacy) and REST API."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import ChronicleEvent, EvidenceTurn


def test_chronicle_tiers_multi_source_and_instant_privacy_hiding(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:6001"
        t0 = time.time() - 120 * 86400
        ev1 = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="u1", sender_name="Lin", text="完成了年度大活动组织", timestamp=t0)
        )
        ev2 = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="u2", sender_name="Kai", text="确认 Lin 主导了年度大活动", timestamp=t0 + 60)
        )

        # Single-author risky event must NOT be auto-admitted -> queued for review
        risky = plugin.chronicle_service.submit_event(
            umo,
            {
                "kind": "dispute",
                "title": "群内争执",
                "detail": "有人指控违规",
                "evidence_ids": [ev1.id],
                "corroborated": True,
            },
            [ev1, ev2],
        )
        assert risky["status"] == "pending_review"
        assert risky["event"]["risk"] is True

        # Multi-source corroborated safe event -> admitted directly
        safe = plugin.chronicle_service.submit_event(
            umo,
            {
                "kind": "activity",
                "title": "年度大活动",
                "detail": "Lin 组织并顺利完成全群年度活动。",
                "importance": 3,
                "positive": True,
                "corroborated": True,
                "participants": [{"uid": "u1", "role": 3}],
                "evidence_ids": [ev1.id, ev2.id],
            },
            [ev1, ev2],
        )
        assert safe["status"] == "admitted"

        # 1 major core event -> 小传
        grade_mid = plugin.chronicle_service.evaluate_member_tier(umo, "u1")
        assert grade_mid["tier"] == "小传"

        # Add 7 more positive events spanning >= 90 days with >= 2 major_core -> 列传
        for i in range(7):
            plugin.chronicle_store.add_event(
                ChronicleEvent(
                    umo=umo,
                    kind="project",
                    title=f"里程碑 #{i + 1}",
                    detail=f"核心贡献里程碑 {i + 1}",
                    importance=2 if i == 0 else 2,
                    positive=True,
                    corroborated=True,
                    participants=[{"uid": "u1", "role": 3 if i == 0 else 2}],
                    evidence_ids=[ev1.id],
                    status="admitted",
                    event_at=t0 + (i + 1) * 15 * 86400,
                )
            )
        grade_full = plugin.chronicle_service.evaluate_member_tier(umo, "u1")
        assert grade_full["tier"] == "列传" and grade_full["span_days"] >= 90.0

        # Compile biography (cached) & volume
        bio = asyncio.run(plugin.chronicle_service.compile_biography(umo, "u1", style="official"))
        assert bio.tier == "列传" and not bio.hidden and len(bio.content) <= 3000

        vol = asyncio.run(plugin.chronicle_service.compile_volume(umo, title="第一卷"))
        assert vol.volume_no == 1 and len(vol.event_ids) == 8

        # Instant privacy hiding immediately hides member's evidence, invalidates bio cache, and returns hidden message
        hide_res = plugin.chronicle_service.hide_privacy_target(umo, "member", "u1", actor="u1", note="self-hide")
        assert hide_res["hidden"] is True and hide_res["privacy_revision"] == 1
        assert plugin.store.list_evidence(umo=umo, sender_id="u1")["total"] == 0
        assert plugin.chronicle_store.list_biographies(umo) == []

        hidden_bio = asyncio.run(plugin.chronicle_service.compile_biography(umo, "u1"))
        assert hidden_bio.hidden is True and "已隐藏" in hidden_bio.content
    finally:
        plugin.dispose()


def test_rest_api_endpoints_and_official_tab_contract(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        caps = hub.get_capabilities_payload()
        mem_tabs = [t for t in caps["tabs"] if t["tab_id"] == "memory"]
        assert len(mem_tabs) == 1
        assert mem_tabs[0]["kind"] == "official"
        assert mem_tabs[0]["api_prefix"] == "/api/dynamics/memory"

        umo = "qq:GroupMessage:7001"
        ev = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="u1", sender_name="Momo", text="周末约好一起打羽毛球")
        )
        plugin.learning_service.propose_trait(
            umo=umo,
            persona_id="",
            category="preference",
            trait_key="badminton",
            value={"topic": "羽毛球", "stance": "like", "text": "喜欢周末打羽毛球"},
            evidence_ids=[ev.id],
            member_id="u1",
        )

        # Exercise PanelRouter dispatch across core memory/review/trait/chronicle routes
        stats = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/stats", params={"umo": umo}))
        assert stats["evidence_total"] == 1 and stats["reviews_pending"] == 1

        ev_list = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/evidence", params={"umo": umo, "q": "羽毛球"}))
        assert ev_list["total"] == 1

        rev_list = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/reviews", params={"umo": umo}))
        rid = rev_list["items"][0]["id"]
        approved = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/memory/reviews/action", body={"review_id": rid, "action": "approve"})
        )
        assert approved["status"] == "approved"

        traits = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/traits", params={"umo": umo}))
        assert len(traits["items"]) == 1
        tid = traits["items"][0]["id"]

        rb = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/memory/traits/rollback", body={"trait_id": tid}))
        assert rb["trait"]["status"] == "rolled_back"

        bio = asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/memory/chronicle/biographies/compile",
                body={"umo": umo, "member_id": "u1"},
            )
        )
        assert bio["biography"]["tier"] == "小记"

        vol = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/memory/chronicle/volumes/compile", body={"umo": umo, "title": "测试卷"})
        )
        assert vol["volume"]["volume_no"] == 1

        priv = asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/memory/chronicle/privacy",
                body={"umo": umo, "target_type": "member", "target_id": "u1", "hidden": True},
            )
        )
        assert priv["hidden"] is True
    finally:
        plugin.dispose()
        assert hub.panel.resolve_route("GET", "/api/dynamics/memory/stats") is None


def test_core_web_host_dispatch_http_query_params(tmp_path: Path) -> None:
    from chat_dynamics.main import ChatDynamicsPlugin
    from chat_dynamics.sdk import reset_hub
    from dynamics_memory.models import MemoryRecord
    from dynamics_memory.services import index_text

    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo_a = "qq:GroupMessage:7101"
        umo_b = "qq:GroupMessage:7102"
        for i in range(5):
            plugin.store.add_memory(
                MemoryRecord(umo=umo_a, content=f"A 记忆条目 #{i}"),
                indexed_tokens=index_text(f"A 记忆条目 #{i}"),
            )
        plugin.store.add_memory(
            MemoryRecord(umo=umo_b, content="B 专属记忆条目"),
            indexed_tokens=index_text("B 专属记忆条目"),
        )

        # CoreWebHost.dispatch_http passes query params under `query={...}`
        status, payload = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/memories", query={"limit": "2"})
        )
        assert status == 200
        assert payload["total"] == 6
        assert len(payload["items"]) == 2
        assert payload["limit"] == 2

        status_stats, stats_a = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/stats", query={"umo": umo_a})
        )
        assert status_stats == 200
        assert stats_a["memories_active"] == 5

        # POST recall with both empty query dict and body["query"] string still resolves query string
        status_rec, rec = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/recall",
                query={},
                body={"umo": umo_b, "query": "专属记忆"},
            )
        )
        assert status_rec == 200
        assert len(rec["hits"]) == 1 and "B 专属记忆条目" in rec["hits"][0]["content"]
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()
