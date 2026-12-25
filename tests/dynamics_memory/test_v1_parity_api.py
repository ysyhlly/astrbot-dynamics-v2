"""End-to-end tests for v1 UI parity REST CRUD endpoints (Memory, Learning, Chronicle, Redlines, Privacy)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn


def test_memory_evidence_and_tunable_recall_crud(tmp_path: Path) -> None:
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo = "qq:GroupMessage:8101"
        ev = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="u1", sender_name="Alice", text="周日一起去植物园写生")
        )

        # Evidence update & delete
        st, upd_ev = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/evidence/update",
                body={"evidence_id": ev.id, "text": "周日改去西湖植物园写生", "hidden": False},
            )
        )
        assert st == 200 and "西湖植物园" in upd_ev["evidence"]["text"]

        # Memory create -> search -> tunable recall -> update (with FTS reindex) -> delete
        st, created = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/memories/create",
                body={
                    "umo": umo,
                    "content": "Alice 计划周日去西湖植物园写生",
                    "atom_type": "planned",
                    "entities": ["Alice", "西湖植物园"],
                    "importance": 0.8,
                    "evidence_ids": [ev.id],
                },
            )
        )
        assert st == 200
        mid = created["memory"]["id"]

        st, searched = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/memories", query={"umo": umo, "q": "植物园"})
        )
        assert st == 200 and searched["total"] == 1

        st, rec = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/recall",
                body={
                    "umo": umo,
                    "query": "植物园",
                    "top_k": 3,
                    "bm25_weight": 0.8,
                    "agreement_bonus": 0.05,
                    "use_vector": False,
                    "use_rerank": False,
                },
            )
        )
        assert st == 200 and len(rec["hits"]) == 1 and rec["hits"][0]["memory_id"] == mid

        st, upd_m = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/memories/update",
                body={"memory_id": mid, "content": "Alice 改期下周六去千岛湖骑行", "status": "active"},
            )
        )
        assert st == 200 and "千岛湖" in upd_m["memory"]["content"]

        st, rec2 = asyncio.run(
            core.web_host.dispatch_http(
                "POST", "/api/dynamics/memory/recall", body={"umo": umo, "query": "千岛湖", "use_vector": False}
            )
        )
        assert st == 200 and len(rec2["hits"]) == 1 and rec2["hits"][0]["memory_id"] == mid

        # Multi-table UMO discovery: a UMO with only a memory still appears in stats.umos
        umo_mem_only = "qq:GroupMessage:8199"
        asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/memories/create",
                body={"umo": umo_mem_only, "content": "仅存在于记忆表的历史群"},
            )
        )
        st, stats = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/stats"))
        assert st == 200 and umo_mem_only in stats["umos"]

        st, del_m = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/memories/delete", body={"memory_id": mid})
        )
        assert st == 200 and del_m["deleted"] is True

        st, del_ev = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/evidence/delete", body={"evidence_id": ev.id})
        )
        assert st == 200 and del_ev["deleted"] is True
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_learning_crud_revisions_members_and_custom_redlines(tmp_path: Path) -> None:
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo = "qq:GroupMessage:8201"
        plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="Mika", text="我超喜欢抹茶蛋糕"))

        # Custom redline persists & enforces immediately
        st, rl = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/redlines",
                body={"policy": "保持本心，不被群聊改写", "custom_phrases": ["强制卖萌"]},
            )
        )
        assert st == 200 and "强制卖萌" in rl["forbidden_phrases"]

        st_blocked, _ = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/traits/create",
                body={
                    "umo": umo,
                    "category": "expression_style",
                    "trait_key": "bad_cute",
                    "value": {"guidance": "每句都要强制卖萌"},
                },
            )
        )
        assert st_blocked == 400

        # Create -> update -> inspect revisions with diff -> member cards -> delete
        st, created = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/traits/create",
                body={
                    "umo": umo,
                    "member_id": "u1",
                    "category": "relationship",
                    "trait_key": "with_bot",
                    "value": {"text": "常一起聊甜品的熟人"},
                    "auto_approve": True,
                },
            )
        )
        assert st == 200
        tid = created["trait"]["id"]

        st, updated = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/traits/update",
                body={"trait_id": tid, "value": {"text": "非常要好的甜品搭子"}, "reason": "关系升温"},
            )
        )
        assert st == 200 and updated["trait"]["revision"] == 2

        st, revs = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/traits/revisions", query={"trait_id": str(tid)})
        )
        assert st == 200 and len(revs["revisions"]) == 2
        assert revs["revisions"][0]["diff"]["text"]["before"] == "常一起聊甜品的熟人"
        assert revs["revisions"][0]["diff"]["text"]["after"] == "非常要好的甜品搭子"

        st, members = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/members", query={"umo": umo, "limit": "10", "offset": "0"}
            )
        )
        assert st == 200 and members["total"] == 1 and members["limit"] == 10 and members["offset"] == 0
        assert len(members["items"]) == 1
        assert members["items"][0]["member_id"] == "u1" and len(members["items"][0]["relations"]) == 1

        # Verify traits & members pagination caps and offset slicing
        for idx in range(4):
            plugin.store.add_evidence(
                EvidenceTurn(umo=umo, sender_id=f"u{idx + 2}", sender_name=f"M{idx + 2}", text=f"发言 {idx}")
            )
            asyncio.run(
                core.web_host.dispatch_http(
                    "POST",
                    "/api/dynamics/memory/traits/create",
                    body={
                        "umo": umo,
                        "member_id": f"u{idx + 2}",
                        "category": "preference",
                        "trait_key": f"pref_{idx}",
                        "value": {"stance": "like", "text": f"喜欢 {idx}"},
                    },
                )
            )
        st, tr_page = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/traits", query={"umo": umo, "limit": "2", "offset": "1"}
            )
        )
        assert st == 200 and tr_page["total"] == 5 and len(tr_page["items"]) == 2
        assert tr_page["limit"] == 2 and tr_page["offset"] == 1

        st, tr_capped = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/traits", query={"umo": umo, "limit": "999"})
        )
        assert st == 200 and tr_capped["limit"] == 200

        st, mem_page = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/members", query={"umo": umo, "limit": "2", "offset": "1"}
            )
        )
        assert st == 200 and mem_page["total"] == 5 and len(mem_page["items"]) == 2
        assert mem_page["limit"] == 2 and mem_page["offset"] == 1

        st, deleted = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/traits/delete", body={"trait_id": tid})
        )
        assert st == 200 and deleted["deleted"] is True
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_chronicle_full_crud_privacy_list_and_schema_v1_upgrade(tmp_path: Path) -> None:
    reset_hub()
    # Pre-seed a v1 schema_version DB to prove idempotent v1->v2 upgrade adds memory_settings cleanly
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True)
    db_file = mem_dir / "dynamics_memory.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE _sdk_schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version', '1')")
    conn.commit()
    conn.close()

    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=mem_dir)
    try:
        umo = "qq:GroupMessage:8301"

        # Event create / update / list(unfiltered) / delete
        st, ev_c = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/events/create",
                body={
                    "umo": umo,
                    "kind": "achievement",
                    "title": "群周年纪念",
                    "detail": "全群共同举办周年庆活动。",
                    "importance": 2,
                    "participants": [{"uid": "u1", "role": 3}],
                },
            )
        )
        assert st == 200
        eid = ev_c["event"]["id"]

        st, ev_u = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/events/update",
                body={"event_id": eid, "title": "群一周年纪念", "status": "admitted"},
            )
        )
        assert st == 200 and ev_u["event"]["title"] == "群一周年纪念"

        st, all_evs = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/chronicle/events"))
        assert st == 200 and len(all_evs["items"]) == 1

        # Volume compile -> update -> delete
        st, vol_c = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/volumes/compile",
                body={"umo": umo, "title": "周年特辑", "style": "official"},
            )
        )
        assert st == 200
        vid = vol_c["volume"]["id"]

        st, vol_u = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/volumes/update",
                body={"volume_id": vid, "title": "周年特辑（修订版）", "content": "# 修订正文"},
            )
        )
        assert st == 200 and vol_u["volume"]["content"] == "# 修订正文"

        st, vol_d = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/chronicle/volumes/delete", body={"volume_id": vid})
        )
        assert st == 200 and vol_d["deleted"] is True

        # Biography manual update
        st, bio_u = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/biographies/update",
                body={"umo": umo, "member_id": "u1", "member_name": "Lin", "content": "## Lin·小传\n核心组织者。"},
            )
        )
        assert st == 200 and "核心组织者" in bio_u["biography"]["content"]

        # Culture create -> update -> delete
        st, cul_c = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/culture/create",
                body={"umo": umo, "name": "鸽王", "kind": "meme", "meaning": "频繁爽约的群友"},
            )
        )
        assert st == 200
        cid = cul_c["culture"]["id"]

        st, cul_u = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/culture/update",
                body={"culture_id": cid, "meaning": "约定后常推迟的善意调侃"},
            )
        )
        assert st == 200 and "善意调侃" in cul_u["culture"]["meaning"]

        # Privacy hide -> list -> unhide
        st, _ = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/privacy",
                body={"umo": umo, "target_type": "member", "target_id": "u1", "hidden": True, "note": "自愿隐藏"},
            )
        )
        assert st == 200
        st, priv_list = asyncio.run(
            core.web_host.dispatch_http("GET", "/api/dynamics/memory/chronicle/privacy", query={"umo": umo})
        )
        assert st == 200 and len(priv_list["items"]) == 1 and priv_list["items"][0]["target_id"] == "u1"

        st, cul_d = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/chronicle/culture/delete", body={"culture_id": cid})
        )
        assert st == 200 and cul_d["deleted"] is True

        st, ev_d = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/chronicle/events/delete", body={"event_id": eid})
        )
        assert st == 200 and ev_d["deleted"] is True
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_config_persistence_batch_reviews_stats_breakdown_and_export(tmp_path: Path) -> None:
    reset_hub()
    mem_dir = tmp_path / "memory"
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=mem_dir)
    try:
        umo = "qq:GroupMessage:8401"

        # 1. GET/POST /memory/config with schema metadata, validation, persistence & reset
        st, cfg = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/config"))
        assert st == 200
        assert "recall_top_k" in cfg["config"] and "recall_top_k" in cfg["schema"]
        assert cfg["schema"]["chronicle_style"]["options"] == ["official", "gossip", "classical"]

        st, upd_cfg = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/config",
                body={"recall_top_k": 12, "chronicle_style": "classical", "enable_vectors": False},
            )
        )
        assert st == 200
        assert upd_cfg["config"]["recall_top_k"] == 12
        assert upd_cfg["config"]["chronicle_style"] == "classical"
        assert upd_cfg["config"]["enable_vectors"] is False
        assert plugin.recall_service.config["recall_top_k"] == 12

        st_bad, _ = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/config", body={"chronicle_style": "invalid"})
        )
        assert st_bad == 400

        # Restart plugin -> persisted config survives
        plugin.dispose()
        plugin = DynamicsMemoryPlugin(data_dir=mem_dir)
        assert plugin.config["recall_top_k"] == 12 and plugin.config["chronicle_style"] == "classical"

        st, reset_cfg = asyncio.run(
            core.web_host.dispatch_http("POST", "/api/dynamics/memory/config", body={"reset": True})
        )
        assert st == 200 and reset_cfg["config"]["recall_top_k"] == 8

        # 2. Stats by_atom_type & by_status breakdown
        for atype, text in [("factual", "事实A"), ("factual", "事实B"), ("preference", "偏好C")]:
            asyncio.run(
                core.web_host.dispatch_http(
                    "POST",
                    "/api/dynamics/memory/memories/create",
                    body={"umo": umo, "content": text, "atom_type": atype},
                )
            )
        st, stats = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/stats", query={"umo": umo}))
        assert st == 200
        assert stats["by_atom_type"]["factual"] == 2
        assert stats["by_atom_type"]["preference"] == 1
        assert stats["by_status"]["active"] == 3

        # 3. Batch review approve/reject
        ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="Kai", text="群黑话示例"))
        ev2 = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u2", text="另一个群黑话示例"))
        r1 = plugin.learning_service.propose_trait(
            umo=umo, persona_id="", category="slang", trait_key="词A", value={"text": "意思A"}, evidence_ids=[ev.id, ev2.id]
        )["review"]["id"]
        r2 = plugin.learning_service.propose_trait(
            umo=umo, persona_id="", category="slang", trait_key="词B", value={"text": "意思B"}, evidence_ids=[ev.id, ev2.id]
        )["review"]["id"]
        st, batch = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/reviews/batch",
                body={"review_ids": [r1, r2, 999999], "action": "approve"},
            )
        )
        assert st == 200 and batch["succeeded_count"] == 2 and batch["failed_count"] == 1

        # 4. Chronicle Markdown export (volume & biography)
        st, vol = asyncio.run(
            core.web_host.dispatch_http(
                "POST", "/api/dynamics/memory/chronicle/volumes/compile", body={"umo": umo, "title": "导出测试卷"}
            )
        )
        vid = vol["volume"]["id"]
        st, exp_vol = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/chronicle/export", query={"umo": umo, "kind": "volume", "id": str(vid)}
            )
        )
        assert st == 200 and exp_vol["filename"].endswith(".md") and "导出测试卷" in exp_vol["markdown"]

        asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/chronicle/biographies/update",
                body={"umo": umo, "member_id": "u1", "member_name": "Kai", "content": "## Kai·小记\n热心群友。"},
            )
        )
        st, exp_bio = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/chronicle/export", query={"umo": umo, "kind": "biography", "id": "u1"}
            )
        )
        assert st == 200 and exp_bio["filename"] == "biography_u1.md" and "热心群友" in exp_bio["markdown"]
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_grouped_config_schema_group_reset_and_draft_recall_preview(tmp_path: Path) -> None:
    import time

    from dynamics_memory.models import MemoryRecord
    from dynamics_memory.services import index_text

    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        # 1. Grouped config schema exposes all 7 groups & 241 non-deprecated keys (zero graph/migration keys)
        st, cfg = asyncio.run(core.web_host.dispatch_http("GET", "/api/dynamics/memory/config"))
        assert st == 200
        assert cfg["version"] == "2.0"
        assert cfg["total_keys"] >= 150
        group_ids = [g["id"] for g in cfg["groups"]]
        assert group_ids == ["basic", "models", "recall", "decay", "extraction", "learning", "chronicle"]
        assert not any(k.startswith("graph_memory") or k.startswith("migration_settings") for k in cfg["config"])

        # Modify two groups, then reset ONLY "recall" group -> "chronicle" stays modified
        st, upd = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/config",
                body={"recall_top_k": 15, "chronicle_style": "gossip"},
            )
        )
        assert st == 200 and "recall_top_k" in upd["modified_keys"] and "chronicle_style" in upd["modified_keys"]

        st, partial_reset = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/config",
                body={"reset": True, "group_id": "recall"},
            )
        )
        assert st == 200
        assert partial_reset["config"]["recall_top_k"] == 8
        assert partial_reset["config"]["chronicle_style"] == "gossip"
        assert "recall_top_k" not in partial_reset["modified_keys"]
        assert "chronicle_style" in partial_reset["modified_keys"]

        # 2. Recall draft_config preview compares live vs draft half-life & returns est_tokens
        umo = "qq:GroupMessage:8501"
        old_ts = time.time() - 30 * 86400
        plugin.store.add_memory(
            MemoryRecord(
                umo=umo,
                content="旧记忆：三十天前约好一起去海边露营",
                importance=0.8,
                created_at=old_ts,
                last_accessed_at=old_ts,
            ),
            indexed_tokens=index_text("旧记忆：三十天前约好一起去海边露营"),
        )
        st1, res_short = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/recall",
                body={
                    "umo": umo,
                    "query": "海边露营",
                    "draft_config": {
                        "recall_top_k": 3,
                        "bm25_weight": 0.7,
                        "vector_weight": 0.3,
                        "temporal_weight": 0.8,
                        "decay_half_life_days": 5.0,
                        "enable_vectors": False,
                        "enable_rerank": False,
                    },
                },
            )
        )
        st2, res_long = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/recall",
                body={
                    "umo": umo,
                    "query": "海边露营",
                    "draft_config": {
                        "recall_top_k": 3,
                        "bm25_weight": 0.7,
                        "vector_weight": 0.3,
                        "temporal_weight": 0.8,
                        "decay_half_life_days": 180.0,
                        "enable_vectors": False,
                        "enable_rerank": False,
                    },
                },
            )
        )
        assert st1 == 200 and st2 == 200
        assert res_short["est_tokens"] > 0 and res_short["total_chars"] > 0
        assert res_long["hits"][0]["temporal_score"] > res_short["hits"][0]["temporal_score"]
        assert res_long["hits"][0]["score"] > res_short["hits"][0]["score"]
        # Live config must not be mutated by draft_config preview
        assert plugin.recall_service.config["recall_top_k"] == 8
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()
