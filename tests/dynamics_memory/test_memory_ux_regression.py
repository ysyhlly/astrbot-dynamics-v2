"""Regression tests for Memory & Chronicle UX audit fixes (MEM-01..12, WEB-07, XMOD-01/02)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import DynamicsHub, ReplyContext, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import ChronicleEvent, EvidenceTurn, LearningTrait, MemoryRecord
from dynamics_memory.services import index_text, tokenize
from dynamics_memory.services.avatar_cache import fetch_qq_avatars


class _MockAt:
    def __init__(self, qq: str) -> None:
        self.qq = qq


class _MockMsgObj:
    def __init__(self, self_id: str, segs: list[Any]) -> None:
        self.self_id = self_id
        self.message = segs


class _FakeEvent:
    def __init__(
        self,
        umo: str,
        sender_id: str,
        sender_name: str,
        *,
        is_admin: bool = True,
        persona_id: str = "",
        at_targets: list[str] | None = None,
    ) -> None:
        self.unified_msg_origin = umo
        self._sid = sender_id
        self._sname = sender_name
        self._is_admin = is_admin
        self.persona_id = persona_id
        self.message_obj = _MockMsgObj("bot999", [_MockAt(t) for t in (at_targets or [])])

    def get_sender_id(self) -> str:
        return self._sid

    def get_sender_name(self) -> str:
        return self._sname

    def is_admin(self) -> bool:
        return self._is_admin

    def plain_result(self, text: str) -> str:
        return text


async def _collect(gen: Any) -> list[str]:
    return [x async for x in gen]


def test_mem01_and_xmod02_hot_reload_syncs_runtime_and_persists_diff_only(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"chronicle_style": "official"})
    try:
        # MEM-01: Updating access_control & chronicle_style via API immediately affects runtime.config & commands.config
        asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/memory/config",
                body={
                    "config": {
                        "access_control_disabled_ids": "8888",
                        "chronicle_style": "gossip",
                        "agent_tools_enable_memorize_tool": True,
                    }
                },
            )
        )
        assert plugin.config["access_control_disabled_ids"] == "8888"
        assert plugin.runtime.config["chronicle_style"] == "gossip"
        assert plugin.commands.config["agent_tools_enable_memorize_tool"] is True
        assert plugin.runtime._is_umo_allowed("qq:GroupMessage:8888", "8888") is False

        # XMOD-02: Only explicitly modified diff keys + _diff_version are persisted to plugin_config (not all 241 defaults)
        saved = plugin.store.get_setting("plugin_config", {})
        assert saved.get("_diff_version") == 2
        assert {k for k in saved if k != "_diff_version"} == {
            "access_control_disabled_ids",
            "chronicle_style",
            "agent_tools_enable_memorize_tool",
        }

        # XMOD-02: <key>__clear: true explicitly clears field and strips __clear key
        asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/memory/config",
                body={"config": {"access_control_disabled_ids__clear": True}},
            )
        )
        assert plugin.config["access_control_disabled_ids"] == ""
        saved2 = plugin.store.get_setting("plugin_config", {})
        assert "access_control_disabled_ids__clear" not in saved2
        assert "access_control_disabled_ids" not in saved2
    finally:
        plugin.dispose()


def test_mem02_privacy_hide_invalidates_volumes_and_hides_learning_traits(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:5001"
        ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="隐身君", text="我喜欢深夜听爵士乐"))
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                member_id="u1",
                category="preference",
                trait_key="music",
                value={"text": "喜欢深夜听爵士乐", "stance": "like"},
                evidence_ids=[ev.id],
            )
        )
        plugin.chronicle_store.add_event(
            ChronicleEvent(
                umo=umo,
                kind="activity",
                title="爵士夜话",
                detail="隐身君主持深夜爵士电台",
                participants=[{"uid": "u1", "role": 3}],
                evidence_ids=[ev.id],
                status="admitted",
            )
        )
        vol = asyncio.run(plugin.chronicle_service.compile_volume(umo, title="第一卷"))
        assert vol.volume_no == 1
        assert len(plugin.chronicle_store.list_volumes(umo)) == 1

        # Hide member -> volumes invalidated, learning traits hidden, ReplyContext excludes member traits
        plugin.chronicle_service.hide_privacy_target(umo, "member", "u1", actor="u1")
        assert plugin.chronicle_store.list_volumes(umo) == []
        assert plugin.chronicle_store.list_events(umo, status="admitted") == []
        ctx = ReplyContext(umo=umo, group_id="5001", persona_id="", trigger_text="音乐", sender_id="u1")
        out = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        assert all("爵士乐" not in b for b in out.system_blocks)

        # Unhide restores learning trait
        plugin.chronicle_service.unhide_privacy_target(umo, "member", "u1")
        traits_after = plugin.store.list_traits(umo, member_id="u1", status="active")
        assert len(traits_after) == 1
    finally:
        plugin.dispose()


def test_mem03_mem08_mem09_stopwords_single_char_conflicts_rerank_and_embedding_update(tmp_path: Path) -> None:
    hub = DynamicsHub()
    embed_calls: list[list[str]] = []

    async def fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[1.0, 0.0] if "抹茶" in t else [0.0, 1.0] for t in texts]

    hub.llm.bind_embed(fake_embed)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        # MEM-03: Chinese stopword bigrams ("我们", "没有", "什么") must NOT leak back into tokenize()
        toks = tokenize("我们没有什么可以说的", remove_stopwords=True)
        for sw in ("我们", "没有", "什么", "可以"):
            assert sw not in toks

        umo = "qq:GroupMessage:5002"
        # Single-char CJK query matches inside long CJK run (>4 chars)
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="我家养了一只胖橘猫特别黏人", importance=0.8),
            indexed_tokens=index_text("我家养了一只胖橘猫特别黏人"),
        )
        single_hits = asyncio.run(plugin.recall_service.recall(umo, "猫", use_vector=False))
        assert len(single_hits) == 1 and "橘猫" in single_hits[0].content

        # MEM-08: Benign "不错" does NOT trigger false polarity conflict; format_context_block enforces char cap
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="小明喜欢抹茶蛋糕", importance=0.8),
            indexed_tokens=index_text("小明喜欢抹茶蛋糕"),
        )
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="小明觉得新开的店不错", importance=0.8),
            indexed_tokens=index_text("小明觉得新开的店不错"),
        )
        benign_hits = asyncio.run(plugin.recall_service.recall(umo, "小明", use_vector=False))
        assert all(not h.conflicts for h in benign_hits)
        long_block = plugin.recall_service.format_context_block(
            [MemoryRecord(umo=umo, content="A" * 1000).to_dict() and single_hits[0]] * 20, max_chars=300
        )
        assert len(long_block) <= 305

        # MEM-09: enable_rerank=False skips local rerank; update_memory refreshes embedding
        plugin.config["enable_rerank"] = False
        no_rerank = asyncio.run(plugin.recall_service.recall(umo, "小明", use_vector=False))
        assert all(h.rerank_score is None for h in no_rerank)

        created = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/memory/memories/create", body={"umo": umo, "content": "旧内容：抹茶"})
        )["memory"]
        before_calls = len(embed_calls)
        asyncio.run(
            hub.panel.dispatch(
                "POST",
                "/api/dynamics/memory/memories/update",
                body={"memory_id": created["id"], "content": "新内容：咖啡"},
            )
        )
        assert len(embed_calls) == before_calls + 1 and embed_calls[-1] == ["新内容：咖啡"]
    finally:
        plugin.dispose()


def test_mem05_mem06_mem07_mem10_mem11_web07_commands_permissions_and_recall_fallback(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        umo = "qq:GroupMessage:5003"

        # MEM-05: Transient LLM outage does NOT poison & drop unextracted turns
        plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="阿木", text="下周三一起去露营看星星"))

        async def _down_llm(*_a: Any, **_kw: Any) -> str:
            raise RuntimeError("provider temporarily down")

        hub.llm.bind_chat(_down_llm)
        r1 = asyncio.run(plugin.extraction_service.extract_pending_turns(umo, min_turns=1))
        r2 = asyncio.run(plugin.extraction_service.extract_pending_turns(umo, min_turns=1))
        assert r1["poisoned"] is False and r2["poisoned"] is False
        assert len(plugin.store.list_unextracted_evidence(umo)) == 1
        stats = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/memory/stats", params={"umo": umo}))
        assert "temporarily down" in stats["last_extraction_error"]

        # MEM-06: Cold-start /群史 does NOT save an empty volume; later events compile & style switch works
        admin_ev = _FakeEvent(umo, "admin1", "群主", is_admin=True, persona_id="p_alice")
        member_ev = _FakeEvent(umo, "u1", "阿木", is_admin=False, persona_id="p_alice", at_targets=["u2"])
        cold_out = asyncio.run(_collect(plugin.cmd_chronicle(admin_ev)))
        assert "暂无正式入史事件" in cold_out[0]
        assert plugin.chronicle_store.list_volumes(umo) == []

        plugin.chronicle_store.add_event(
            ChronicleEvent(umo=umo, kind="activity", title="星空露营", detail="大家一起看流星雨", status="admitted")
        )
        vol_official = asyncio.run(_collect(plugin.cmd_chronicle(admin_ev)))
        assert "第 1 卷" in vol_official[0] and "星空露营" in vol_official[0]
        vol_gossip = asyncio.run(_collect(plugin.cmd_chronicle(admin_ev, style="gossip")))
        assert "第 2 卷" in vol_gossip[0]

        # MEM-07 & XMOD-01 & MEM-24: Non-admin blocked from /遗忘 and viewing OTHERS via /小传, while allowed to view own bio
        mem = plugin.store.add_memory(MemoryRecord(umo=umo, persona_id="p_alice", content="Alice 专属秘密"), indexed_tokens=index_text("Alice 专属秘密"))
        denied_forget = asyncio.run(_collect(plugin.cmd_forget(member_ev, str(mem.id))))
        assert "仅管理员" in denied_forget[0] and plugin.store.get_memory(mem.id).status == "active"  # type: ignore[union-attr]
        denied_bio = asyncio.run(_collect(plugin.cmd_biography(member_ev, target_id="u2")))
        assert "管理员" in denied_bio[0]
        self_bio = asyncio.run(_collect(plugin.cmd_biography(_FakeEvent(umo, "u1", "阿木", is_admin=False, persona_id="p_alice"))))
        assert "阿木" in self_bio[0]

        # Admin /小传 gossip resolves style instead of treating "gossip" as member_id
        bio_style = asyncio.run(_collect(plugin.cmd_biography(admin_ev, target_id="gossip")))
        assert "群主" in bio_style[0]

        # MEM-10: persona_id isolation on /搜索记忆 and memory_recall
        bob_ev = _FakeEvent(umo, "u2", "Bob", is_admin=True, persona_id="p_bob")
        bob_search = asyncio.run(_collect(plugin.cmd_search_memory(bob_ev, "秘密")))
        assert "未找到" in bob_search[0]
        alice_search = asyncio.run(_collect(plugin.cmd_search_memory(admin_ev, "秘密")))
        assert "Alice 专属秘密" in alice_search[0]

        # WEB-07: POST /recall supports empty umo (auto-falls back to latest active UMO without 400)
        rec_empty_umo = asyncio.run(
            hub.panel.dispatch("POST", "/api/dynamics/memory/recall", body={"umo": "", "query": "秘密"})
        )
        assert rec_empty_umo["umo"] == umo and len(rec_empty_umo["hits"]) == 1

        # MEM-11: Live turn tone updates + non-QQ UMO skips QQ avatar fetch
        t0 = time.time()
        asyncio.run(hub.bus.emit("on_turn_ingested", TurnEvent(umo=umo, group_id="5003", sender_id="u1", sender_name="旧名", text="早上好", timestamp=t0)))
        asyncio.run(
            hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(umo=umo, group_id="5003", sender_id="u2", sender_name="新星", text="谢谢你太厉害了点赞", timestamp=t0 + 10, metadata={"reply_to_sender_id": "u1"}),
            )
        )
        rel_page = plugin.relation_store.paginate_relations(umo)
        assert rel_page["items"][0]["tone"] == "友好"
        called_tg: list[str] = []
        tg_avs = asyncio.run(fetch_qq_avatars(tmp_path / "av", ["12345678"], umo="telegram:GroupMessage:123", fetcher=lambda q: called_tg.append(q) or None))
        assert tg_avs == {} and called_tg == []

        # XMOD-01: config_schema marks unused keys with planned=True
        schema_data = json.loads((Path(__file__).resolve().parents[2] / "packages" / "dynamics_memory" / "config_schema.json").read_text(encoding="utf-8"))
        all_items = [it for g in schema_data["groups"] for it in g["items"]]
        assert any(it.get("planned") is True for it in all_items)
        assert next(it for it in all_items if it["key"] == "chronicle_bio_admin_only").get("planned") is None
    finally:
        plugin.dispose()
