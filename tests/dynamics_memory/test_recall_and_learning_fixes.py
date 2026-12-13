"""Regression tests for vector scan limit, speaker-aware recall, private shared recall, and learning projection."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import CultureEntry, EvidenceTurn, LearningTrait, MemoryRecord
from dynamics_memory.services import index_text


class _FakeToolEvent:
    def __init__(self, umo: str, sender_id: str, sender_name: str, *, persona_id: str = "") -> None:
        self.unified_msg_origin = umo
        self._sid = sender_id
        self._sname = sender_name
        self.persona_id = persona_id

    def get_sender_id(self) -> str:
        return self._sid

    def get_sender_name(self) -> str:
        return self._sname


def test_vector_scan_not_truncated_at_500(tmp_path: Path) -> None:
    hub = DynamicsHub()

    async def fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
        return [[1.0, 0.0, 0.0] for _ in texts]

    hub.llm.bind_embed(fake_embed)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_rerank": False})
    try:
        umo = "夏目安安:GroupMessage:620537488"
        base_ts = time.time() - 10000.0
        # Target memory is the OLDEST row (rank 650 by last_accessed_at DESC), previously cut off by LIMIT 500
        target = plugin.store.add_memory(
            MemoryRecord(
                umo=umo,
                persona_id="wb_natsuume_anan",
                content="遥远的历史记忆：永环千织曾在雨夜陪安安看星星",
                importance=0.8,
                created_at=base_ts,
                last_accessed_at=base_ts,
            ),
            indexed_tokens=index_text("遥远的历史记忆：永环千织曾在雨夜陪安安看星星"),
            embedding=[1.0, 0.0, 0.0],
        )
        # Insert 600 newer unrelated memories with orthogonal embeddings
        with plugin.store.transaction() as conn:
            from dynamics_memory.store.memory_store import pack_vector

            noise_blob = pack_vector([0.0, 1.0, 0.0])
            for idx in range(600):
                ts = base_ts + 10.0 + idx
                conn.execute(
                    """
                    INSERT INTO memories(
                        umo, persona_id, atom_type, content, entities_json, evidence_ids_json,
                        importance, confidence, decay_type, ttl_days, reinforcement_count,
                        status, superseded_by, embedding, created_at, last_accessed_at, metadata_json
                    ) VALUES (?, 'wb_natsuume_anan', 'factual', ?, '[]', '[]', 0.5, 0.7,
                              'exponential', 60.0, 0, 'active', NULL, ?, ?, ?, '{}')
                    """,
                    (umo, f"普通日常闲聊记录编号 {idx}", noise_blob, ts, ts),
                )

        all_vecs = plugin.store.fetch_memories_with_vectors(umo, persona_id="wb_natsuume_anan")
        assert len(all_vecs) == 601
        assert len(plugin.store.fetch_memories_with_vectors(umo, persona_id="wb_natsuume_anan", limit=None)) == 601
        assert len(plugin.store.fetch_memories_with_vectors(umo, persona_id="wb_natsuume_anan", limit=100)) == 100

        # Vector-only query (zero BM25 lexical overlap with target) must still recall oldest target memory!
        hits = asyncio.run(
            plugin.recall_service.recall(umo, "星夜陪伴", persona_id="wb_natsuume_anan", top_k=5, use_vector=True)
        )
        assert hits and hits[0].memory_id == target.id
    finally:
        plugin.dispose()


def test_speaker_aware_auto_recall_and_memory_recall_tool(tmp_path: Path) -> None:
    hub = DynamicsHub()
    seen_rerank_queries: list[str] = []

    async def fake_rerank(query: str, docs: list[str], **_kw: Any) -> list[dict[str, Any]]:
        seen_rerank_queries.append(query)
        scored: list[dict[str, Any]] = []
        for idx, doc in enumerate(docs):
            s = 0.2
            if any(k in query for k in ("千织", "ChatGPT", "2239861749")) and any(
                k in doc for k in ("千织", "ChatGPT", "2239861749")
            ):
                s = 0.92
            elif "魔裁" in query and "魔裁" in doc:
                s = 0.90
            elif "小明" in query and "小明" in doc:
                s = 0.91
            scored.append({"index": idx, "score": s})
        scored.sort(key=lambda x: -x["score"])
        return scored

    hub.llm.bind_rerank(fake_rerank)
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"enable_vectors": False, "recall_top_k": 5, "filtering_settings_persona_aliases": "default=wb_natsuume_anan"},
    )
    try:
        umo = "夏目安安:GroupMessage:620537488"
        # Seed nickname culture mapping ChatGPT -> 千织 (matching production DB)
        plugin.chronicle_store.upsert_culture(
            CultureEntry(
                umo=umo,
                name="千织",
                kind="nickname",
                meaning="佐伯伯对ChatGPT的昵称/称呼",
                subjects=["ChatGPT"],
                status="approved",
            )
        )
        # Seed 10 noisy memories about 安安 + 抱抱 + 印象 + 千万 (single-char CJK trap)
        for i in range(10):
            txt = f"路人{i}在群里找安安抱抱并讨论安安对大家的印象，说千万别熬夜"
            plugin.store.add_memory(
                MemoryRecord(umo=umo, persona_id="wb_natsuume_anan", content=txt, importance=0.8),
                indexed_tokens=index_text(txt),
            )
        # Seed target speaker memories under 千织 / 2239861749 / ChatGPT
        ev_spk = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, persona_id="wb_natsuume_anan", sender_id="2239861749", sender_name="ChatGPT", text="抱抱安安")
        )
        m_id = plugin.store.add_memory(
            MemoryRecord(
                umo=umo,
                persona_id="wb_natsuume_anan",
                content="2026-10-14，2239861749投喂夏目安安蛋糕并抱抱揉脸，夏目安安坦承与2239861749相处很安心",
                evidence_ids=[ev_spk.id],
                importance=0.85,
            ),
            indexed_tokens=index_text("2026-10-14，2239861749投喂夏目安安蛋糕并抱抱揉脸，夏目安安坦承与2239861749相处很安心"),
        )
        alias_ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="2239861749", text="我喜欢安安，聊聊魔裁吧"))
        other_ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="other", sender_name="小明", text="分享手冲咖啡配方"))
        m_alias = plugin.store.add_memory(
            MemoryRecord(
                umo=umo,
                persona_id="wb_natsuume_anan",
                content="永环千织向夏目安安表达好感并讨论《魔裁》角色设定", evidence_ids=[alias_ev.id],
                importance=0.85,
            ),
            indexed_tokens=index_text("永环千织向夏目安安表达好感并讨论《魔裁》角色设定"),
        )
        m_other = plugin.store.add_memory(
            MemoryRecord(
                umo=umo,
                persona_id="wb_natsuume_anan",
                content="小明昨天在群里分享了手冲咖啡配方", evidence_ids=[other_ev.id],
                importance=0.8,
            ),
            indexed_tokens=index_text("小明昨天在群里分享了手冲咖啡配方"),
        )

        # 1. Strong self-recall: "抱抱，安安记得我吗"
        ctx1 = ReplyContext(
            umo=umo, group_id="620537488", persona_id="default",
            sender_id="2239861749", sender_name="ChatGPT", trigger_text="抱抱，安安记得我吗",
        )
        out1 = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx1))
        top_ids1 = [h["memory_id"] for h in out1.extra["memory_hits"][:3]]
        assert m_id.id in top_ids1 or m_alias.id in top_ids1
        assert "千织" in seen_rerank_queries[-1] and "ChatGPT" in seen_rerank_queries[-1]

        # 2. Alias mention recall: "那安安记得千织吗" -> retrieves both 千织 and 2239861749 memories
        ctx2 = ReplyContext(
            umo=umo, group_id="620537488", persona_id="default",
            sender_id="2239861749", sender_name="ChatGPT", trigger_text="那安安记得千织吗",
        )
        out2 = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx2))
        ids2 = {h["memory_id"] for h in out2.extra["memory_hits"]}
        assert m_alias.id in ids2 and m_id.id in ids2

        # 3. Strong self-impression query: "我是说安安对我的印象啦(抱到怀里捏着手挥挥)"
        ctx3 = ReplyContext(
            umo=umo, group_id="620537488", persona_id="default",
            sender_id="2239861749", sender_name="ChatGPT", trigger_text="我是说安安对我的印象啦(抱到怀里捏着手挥挥)",
        )
        out3 = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx3))
        top_ids3 = [h["memory_id"] for h in out3.extra["memory_hits"][:3]]
        assert m_id.id in top_ids3 and m_alias.id in top_ids3

        # 4. Asking about SOMEONE ELSE ("那安安记得小明吗") must NOT pull speaker noise into top result
        ctx_other = ReplyContext(
            umo=umo, group_id="620537488", persona_id="default",
            sender_id="2239861749", sender_name="ChatGPT", trigger_text="那安安记得小明吗",
        )
        out_other = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx_other))
        assert out_other.extra["memory_hits"][0]["memory_id"] == m_other.id
        assert "ChatGPT" not in seen_rerank_queries[-1]

        # 5. LLM tool `memory_recall` also resolves speaker identity/aliases cleanly
        ev = _FakeToolEvent(umo, "2239861749", "ChatGPT", persona_id="default")
        tool_res = asyncio.run(plugin.memory_recall(ev, "安安对我的印象", top_k=5))
        assert tool_res["ok"] is True
        tool_ids = {h["memory_id"] for h in tool_res["hits"]}
        assert m_id.id in tool_ids or m_alias.id in tool_ids

        # 6. Works cleanly even when enable_rerank=False (no noise crowding out speaker hits)
        plugin.config["enable_rerank"] = False
        no_rr_hits = asyncio.run(
            plugin.recall_service.recall(
                umo, "抱抱，安安记得我吗", persona_id="wb_natsuume_anan", sender_id="2239861749", sender_name="ChatGPT", top_k=3
            )
        )
        assert any(h.memory_id in {m_id.id, m_alias.id} for h in no_rr_hits[:2])
    finally:
        plugin.dispose()


def test_private_shared_group_recall_preserves_group_isolation(tmp_path: Path) -> None:
    hub = DynamicsHub()

    async def fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
        return [[1.0, 0.0] if ("蛋糕" in t or "甜点" in t) else [0.0, 1.0] for t in texts]

    hub.llm.bind_embed(fake_embed)
    group_auth = "夏目安安:GroupMessage:620537488"
    group_other = "夏目安安:GroupMessage:999999999"
    priv_u1 = "夏目安安:FriendMessage:2239861749"
    priv_u2 = "夏目安安:FriendMessage:888888888"

    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={
            "enable_rerank": False,
            # Production has use_session_filtering=False; group isolation MUST still hold!
            "filtering_settings_use_session_filtering": False,
            "filtering_settings_persona_aliases": "default=wb_natsuume_anan",
            "filtering_settings_enable_group_to_private_recall": True,
            "filtering_settings_private_shared_group_sources": f"{group_auth},{priv_u2}",
            "filtering_settings_private_shared_group_instance_id": "wb_natsuume_anan",
        },
    )
    try:
        ev_auth = plugin.store.add_evidence(
            EvidenceTurn(umo=group_auth, persona_id="wb_natsuume_anan", sender_id="2239861749", sender_name="ChatGPT", text="群里投喂草莓蛋糕")
        )
        ev_hidden = plugin.store.add_evidence(
            EvidenceTurn(umo=group_auth, persona_id="wb_natsuume_anan", sender_id="u_secret", sender_name="Secret", text="秘密蛋糕")
        )
        m_auth = plugin.store.add_memory(
            MemoryRecord(
                umo=group_auth, persona_id="wb_natsuume_anan",
                content="授权群记忆：千织投喂了草莓蛋糕", evidence_ids=[ev_auth.id], importance=0.8,
            ),
            indexed_tokens=index_text("授权群记忆：千织投喂了草莓蛋糕"),
            embedding=[1.0, 0.0],
        )
        plugin.store.add_memory(
            MemoryRecord(
                umo=group_auth, persona_id="wb_natsuume_anan",
                content="隐藏成员秘密草莓蛋糕", evidence_ids=[ev_hidden.id], importance=0.9,
            ),
            indexed_tokens=index_text("隐藏成员秘密草莓蛋糕"),
            embedding=[1.0, 0.0],
        )
        plugin.chronicle_service.hide_privacy_target(group_auth, "member", "u_secret", actor="u_secret")

        plugin.store.add_memory(
            MemoryRecord(umo=group_other, persona_id="wb_natsuume_anan", content="未授权群的草莓蛋糕秘密", importance=0.9),
            indexed_tokens=index_text("未授权群的草莓蛋糕秘密"),
            embedding=[1.0, 0.0],
        )
        m_priv1 = plugin.store.add_memory(
            MemoryRecord(umo=priv_u1, persona_id="wb_natsuume_anan", content="私聊约定：周末一起做草莓蛋糕", importance=0.8),
            indexed_tokens=index_text("私聊约定：周末一起做草莓蛋糕"),
            embedding=[1.0, 0.0],
        )
        plugin.store.add_memory(
            MemoryRecord(umo=priv_u2, persona_id="wb_natsuume_anan", content="他人私聊绝密草莓蛋糕", importance=0.95),
            indexed_tokens=index_text("他人私聊绝密草莓蛋糕"),
            embedding=[1.0, 0.0],
        )

        # 1. Private chat with matching persona recalls own private memory + authorized group memory (excluding hidden & unauthorized & other private)
        priv_hits = asyncio.run(
            plugin.recall_service.recall(priv_u1, "草莓蛋糕", persona_id="wb_natsuume_anan", top_k=10)
        )
        priv_ids = {h.memory_id for h in priv_hits}
        assert priv_ids == {m_priv1.id, m_auth.id}
        auth_hit = next(h for h in priv_hits if h.memory_id == m_auth.id)
        assert auth_hit.metadata.get("source_umo") == group_auth
        assert auth_hit.evidence and auth_hit.evidence[0]["sender_name"] == "ChatGPT"

        # 2. Private chat with mismatched persona_id refuses shared group recall
        wrong_p_hits = asyncio.run(
            plugin.recall_service.recall(priv_u1, "草莓蛋糕", persona_id="other_persona", top_k=10)
        )
        assert all(h.memory_id != m_auth.id for h in wrong_p_hits)

        # 3. Group chats remain strictly isolated even with use_session_filtering=False & enable_group_to_private_recall=True
        grp_auth_hits = asyncio.run(
            plugin.recall_service.recall(group_auth, "草莓蛋糕", persona_id="wb_natsuume_anan", top_k=10)
        )
        assert {h.memory_id for h in grp_auth_hits} == {m_auth.id}
        grp_other_hits = asyncio.run(
            plugin.recall_service.recall(group_other, "草莓蛋糕", persona_id="wb_natsuume_anan", top_k=10)
        )
        assert len(grp_other_hits) == 1 and "未授权群" in grp_other_hits[0].content

        # 4. Disabling enable_group_to_private_recall restricts private chat back to private-only
        plugin.config["filtering_settings_enable_group_to_private_recall"] = False
        priv_only_hits = asyncio.run(
            plugin.recall_service.recall(priv_u1, "草莓蛋糕", persona_id="wb_natsuume_anan", top_k=10)
        )
        assert {h.memory_id for h in priv_only_hits} == {m_priv1.id}
    finally:
        plugin.dispose()


def test_learning_reply_context_projection_clean_and_speaker_prioritized(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "夏目安安:GroupMessage:620537488"
        pid = "wb_natsuume_anan"
        # Seed speaker's legacy-envelope traits FIRST (older updated_at)
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                persona_id=pid,
                member_id="2239861749",
                category="affection",
                trait_key="bot_affection",
                value={
                    "active": True,
                    "baseline": "49a513018214c4ab",
                    "category": "affection",
                    "proposal_id": "legacy:abc",
                    "provenance_complete": True,
                    "value": {
                        "affection_level": 118.74,
                        "reference_affection": 100,
                        "relationship_tone": 0.25,
                    },
                },
            )
        )
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                persona_id=pid,
                member_id="2239861749",
                category="style",
                trait_key="亲昵动作词",
                value={
                    "category": "style",
                    "proposal_id": "p1",
                    "value": "该成员习惯用“抱抱”“蹭蹭”这类亲昵动作词表达亲近。",
                },
            )
        )
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                persona_id=pid,
                member_id="2239861749",
                category="typing_habit",
                trait_key="observed_typing",
                value={
                    "category": "typing_habit",
                    "proposal_id": "p2",
                    "value": {
                        "mean_chars": 15.2,
                        "short_rate": 0.5,
                        "emoji_rate": 0.1,
                        "consecutive_rate": 0.1,
                        "definitions": "冗长定义不应输出",
                    },
                },
            )
        )
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                persona_id=pid,
                member_id="2239861749",
                category="preference",
                trait_key="pref:9e052c94be6ba759e58076623c57aac2",
                value={
                    "category": "preference",
                    "proposal_id": "p3",
                    "value": {
                        "stance": "like",
                        "topic": "草莓蛋糕与猫猫",
                        "condition": "闲聊投喂时",
                    },
                },
            )
        )
        # Seed 12 newer traits (expression_example noise + other members + jargon + expression_style)
        for i in range(6):
            plugin.store.upsert_trait(
                LearningTrait(
                    umo=umo,
                    persona_id=pid,
                    member_id="2239861749",
                    category="expression_example",
                    trait_key=f"d3c370c85e88f853bce45403a6f0735{i}",
                    value={"category": "expression_example", "proposal_id": f"ex{i}", "value": {"expression": f"噪声样例{i}"}},
                )
            )
        for i in range(4):
            plugin.store.upsert_trait(
                LearningTrait(
                    umo=umo,
                    persona_id=pid,
                    member_id=f"other_{i}",
                    category="style",
                    trait_key=f"其他成员风格{i}",
                    value={"text": f"不应混入当前发言人的风格{i}"},
                )
            )
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                persona_id=pid,
                member_id="",
                category="jargon",
                trait_key="构思",
                value={"category": "jargon", "imported": True, "value": "网络流行语，谐音调侃糟糕的事物"},
            )
        )
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                persona_id=pid,
                member_id="",
                category="expression_style",
                trait_key="group_expression_style",
                value={
                    "category": "expression_style",
                    "proposal_id": "es1",
                    "value": {
                        "traits": [
                            {"guidance": "仅在轻松闲聊且意思已说清楚时，可参考：回复短句收尾。"}
                        ]
                    },
                },
            )
        )

        block = plugin.learning_service.build_reply_context_block(
            umo, persona_id=pid, sender_id="2239861749", query="这真是构思的一天", config=plugin.config
        )
        assert "好感等级 118.7/基准100" in block
        assert "偏亲近(+0.25)" in block
        assert "亲昵动作词" in block
        assert "平均约15字/句" in block and "短句占比50%" in block
        assert "草莓蛋糕与猫猫" in block
        assert "群黑话「构思」" in block
        # learning_expression_style_enabled defaults to False in config_schema.json
        assert "群聊表达参考" not in block
        # Must NOT dump raw JSON envelopes, hashes, definitions, expression_example noise, or other members
        for forbidden in ("proposal_id", "baseline", "provenance", "冗长定义", "pref:9e052c94", "噪声样例", "other_0"):
            assert forbidden not in block

        # When learning_expression_style_enabled=True, legacy expression_style.traits guidance is cleanly projected
        block_with_expr = plugin.learning_service.build_reply_context_block(
            umo,
            persona_id=pid,
            sender_id="2239861749",
            query="这真是构思的一天",
            config={**plugin.config, "learning_expression_style_enabled": True},
        )
        assert "群聊表达参考" in block_with_expr and "回复短句收尾" in block_with_expr

        # Persona isolation: querying another persona_id excludes wb_natsuume_anan traits
        other_persona_block = plugin.learning_service.build_reply_context_block(
            umo, persona_id="other_persona", sender_id="2239861749", query="构思", config=plugin.config
        )
        assert other_persona_block == ""
    finally:
        plugin.dispose()
