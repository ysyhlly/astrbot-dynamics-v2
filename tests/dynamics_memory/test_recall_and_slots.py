"""High-signal tests for hybrid recall (BM25 + vector + rerank + evidence + conflicts) and SDK slots."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import BUILTIN_PROVIDER_ID, DynamicsHub, ReplyContext, TurnEvent
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, MemoryRecord
from dynamics_memory.services import index_text


def _make_plugin(tmp_path: Path) -> tuple[DynamicsHub, DynamicsMemoryPlugin]:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    return hub, plugin


def test_umo_isolation_hybrid_recall_evidence_and_conflicts(tmp_path: Path) -> None:
    hub, plugin = _make_plugin(tmp_path)
    try:
        # Bind deterministic embeddings and rerank on SDK LLMGateway
        async def fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
            vecs: list[list[float]] = []
            for t in texts:
                if "抹茶" in t or "绿茶" in t or "tea" in t.lower():
                    vecs.append([1.0, 0.0, 0.0])
                elif "咖啡" in t or "coffee" in t.lower():
                    vecs.append([0.0, 1.0, 0.0])
                else:
                    vecs.append([0.1, 0.1, 0.9])
            return vecs

        async def fake_rerank(query: str, docs: list[str], **_kw: Any) -> list[dict[str, Any]]:
            scored = [
                {"index": i, "score": 0.95 if ("绿茶" in d or "抹茶" in d) else 0.25}
                for i, d in enumerate(docs)
            ]
            scored.sort(key=lambda x: -x["score"])
            return scored

        hub.llm.bind_embed(fake_embed)
        hub.llm.bind_rerank(fake_rerank)

        umo_a = "qq:GroupMessage:1001"
        umo_b = "qq:GroupMessage:2002"

        ev1 = plugin.store.add_evidence(
            EvidenceTurn(umo=umo_a, sender_id="u1", sender_name="Alice", text="我最喜欢喝宇治抹茶和绿茶")
        )
        ev2 = plugin.store.add_evidence(
            EvidenceTurn(umo=umo_a, sender_id="u1", sender_name="Alice", text="不过我现在不喝抹茶了，改喝美式咖啡")
        )
        ev_b = plugin.store.add_evidence(
            EvidenceTurn(umo=umo_b, sender_id="u9", sender_name="Bob", text="Bob 也在讨论抹茶拿铁")
        )

        plugin.store.add_memory(
            MemoryRecord(umo=umo_a, content="Alice 喜欢喝宇治抹茶绿茶", evidence_ids=[ev1.id], importance=0.8),
            indexed_tokens=index_text("Alice 喜欢喝宇治抹茶绿茶"),
            embedding=[1.0, 0.0, 0.0],
        )
        plugin.store.add_memory(
            MemoryRecord(umo=umo_a, content="Alice 现在不再喝抹茶，改喝美式咖啡", evidence_ids=[ev2.id], importance=0.8),
            indexed_tokens=index_text("Alice 现在不再喝抹茶，改喝美式咖啡"),
            embedding=[0.7, 0.7, 0.0],
        )
        # Other UMO must never leak into umo_a recall
        plugin.store.add_memory(
            MemoryRecord(umo=umo_b, content="Bob 喜欢抹茶拿铁", evidence_ids=[ev_b.id], importance=0.9),
            indexed_tokens=index_text("Bob 喜欢抹茶拿铁"),
            embedding=[1.0, 0.0, 0.0],
        )

        hits = asyncio.run(plugin.recall_service.recall(umo_a, "Alice 喜欢喝抹茶吗", top_k=5))
        assert len(hits) == 2
        assert all("Bob" not in h.content for h in hits)
        # Evidence traceability attached
        assert hits[0].evidence and hits[0].evidence[0]["sender_name"] == "Alice"
        assert hits[0].bm25_score is not None and hits[0].vector_score is not None and hits[0].rerank_score is not None
        # Polarity conflict detected between positive & negated抹茶 facts
        assert any(h.conflicts for h in hits)

        # Conflicting hits stay available for review but are excluded from replies
        ctx = ReplyContext(umo=umo_a, group_id="1001", persona_id="", trigger_text="抹茶", sender_id="u1")
        out = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        assert not any(b.startswith("[memory]\n") for b in out.system_blocks)
        assert out.extra["memory_hits"] == []
    finally:
        plugin.dispose()


def test_memory_slots_explicit_opt_in_circuit_breaker_and_dispose(tmp_path: Path) -> None:
    hub, plugin = _make_plugin(tmp_path)
    try:
        umo = "qq:GroupMessage:3003"
        ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="Alice", text="周六去爬山"))
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="Alice 计划周六去爬山", evidence_ids=[ev.id]),
            indexed_tokens=index_text("Alice 计划周六去爬山"),
        )

        ext = hub.register_extension("third_party_mem", "1.0.0")
        ext.register_slot(
            "memory.retriever",
            "custom_ret",
            lambda _umo, _q, **_kw: [{"memory_id": 999, "content": "from-custom", "score": 0.99}],
            label="Custom Retriever",
        )
        ext.register_slot(
            "memory.reranker",
            "broken_rerank",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("rerank down")),
            label="Broken Reranker",
        )

        # Explicit opt-in invariant: builtin remains active until user opts in
        assert hub.slots.get_active("memory.retriever") == BUILTIN_PROVIDER_ID
        hits_default = asyncio.run(plugin.recall_service.recall(umo, "爬山"))
        assert hits_default and "爬山" in hits_default[0].content

        # Explicit opt-in switches retriever to custom_ret, while broken reranker fails open to builtin
        hub.update_slot("memory.retriever", "custom_ret")
        hub.update_slot("memory.reranker", "broken_rerank")
        hits_custom = asyncio.run(plugin.recall_service.recall(umo, "爬山"))
        assert len(hits_custom) == 1 and hits_custom[0].content == "from-custom"

        # Disposing third-party resets slots to builtin
        ext.dispose()
        assert hub.slots.get_active("memory.retriever") == BUILTIN_PROVIDER_ID
        assert hub.slots.get_active("memory.reranker") == BUILTIN_PROVIDER_ID

        # Turn ingestion event writes directly to unified evidence store
        asyncio.run(
            hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(umo=umo, group_id="3003", sender_id="u2", sender_name="Bob", text="我也去爬山"),
            )
        )
        page = plugin.store.list_evidence(umo=umo)
        assert page["total"] == 2
    finally:
        plugin.dispose()
        assert plugin.handle.disposed is True


def test_hidden_member_memories_are_excluded_from_recall_and_context(tmp_path: Path) -> None:
    hub = DynamicsHub()
    seen_embed_pids: list[str] = []

    async def fake_embed(texts: list[str], *, provider_id: str = "", **_kw: Any) -> list[list[float]]:
        seen_embed_pids.append(provider_id)
        return [[1.0, 0.0] for _ in texts]

    hub.llm.bind_embed(fake_embed)
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"embedding_provider_id": "emb-default"},
    )
    try:
        umo = "qq:GroupMessage:8888"
        ev_secret = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="u_hidden", sender_name="Secret", text="我的秘密代号是星辰")
        )
        ev_public = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="u_pub", sender_name="Public", text="公开讨论星辰天文台")
        )
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="Secret 的秘密代号是星辰", evidence_ids=[ev_secret.id], importance=0.9),
            indexed_tokens=index_text("Secret 的秘密代号是星辰"),
            embedding=[1.0, 0.0],
        )
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="Public 公开讨论星辰天文台", evidence_ids=[ev_public.id], importance=0.7),
            indexed_tokens=index_text("Public 公开讨论星辰天文台"),
            embedding=[1.0, 0.0],
        )

        # Hide member -> recall (BM25 + vector) & reply middleware must return zero hits for u_hidden
        plugin.chronicle_service.hide_privacy_target(umo, "member", "u_hidden", actor="u_hidden")
        hits = asyncio.run(plugin.recall_service.recall(umo, "星辰", top_k=5))
        assert len(hits) == 1
        assert "Secret" not in hits[0].content and "Public" in hits[0].content
        assert seen_embed_pids and seen_embed_pids[-1] == "emb-default"

        ctx = ReplyContext(umo=umo, group_id="8888", persona_id="", trigger_text="星辰")
        out = asyncio.run(hub.bus.run_middleware("before_reply_context", ctx))
        assert all("Secret" not in blk for blk in out.system_blocks)

        # Unhide restores memory recall cleanly
        plugin.chronicle_service.unhide_privacy_target(umo, "member", "u_hidden")
        restored = asyncio.run(plugin.recall_service.recall(umo, "星辰", top_k=5))
        assert len(restored) == 2
    finally:
        plugin.dispose()


def test_lazy_imports_keep_heavy_libs_unloaded() -> None:
    import importlib.util
    import os
    import subprocess
    import sys

    # AstrBot loads its own tokenizer (jieba) while importing the public plugin API.
    # Run independent processes so that cannot mask an eager import by Memory itself.
    code = """
import sys
heavy = {"numpy", "jieba", "faiss"}
if sys.argv[1] == "headless":
    sys.modules["astrbot"] = None
    baseline = set()
else:
    import astrbot.api.event
    import astrbot.api.star
    baseline = heavy.intersection(sys.modules)
assert "dynamics_memory" not in sys.modules
import dynamics_memory
assert heavy.intersection(sys.modules) == baseline, heavy.intersection(sys.modules) - baseline
"""

    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "packages")}
    modes = ["headless"]
    if importlib.util.find_spec("astrbot") is not None:
        modes.append("host")
    for mode in modes:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code, mode],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=45,
        )
        assert proc.returncode == 0, (mode, proc.stderr)


def test_astrbot_load_order_bootstrap_and_data_dir(tmp_path: Path, monkeypatch: Any) -> None:
    import os
    import shutil
    import subprocess
    import sys

    from dynamics_memory import main as mem_main

    # 1. StarTools.get_data_dir must receive the full AstrBot plugin name
    seen_names: list[str] = []

    class _FakeStarTools:
        @staticmethod
        def get_data_dir(name: str) -> Path:
            seen_names.append(name)
            return tmp_path / "plugin_data" / name

    monkeypatch.setattr(mem_main, "StarTools", _FakeStarTools)
    db_path = mem_main._resolve_db_path({})
    assert seen_names == ["astrbot_plugin_dynamics_memory"]
    assert db_path == tmp_path / "plugin_data" / "astrbot_plugin_dynamics_memory" / "dynamics_memory.db"

    # 2. Companion import succeeds when Core is ONLY under data.plugins.astrbot_plugin_chat_dynamics
    #    and `chat_dynamics` is NOT on sys.path or in sys.modules yet.
    repo_root = Path(__file__).resolve().parents[2]
    fake_root = tmp_path / "astrbot_root"
    plugins_dir = fake_root / "data" / "plugins"
    plugins_dir.mkdir(parents=True)
    (fake_root / "data" / "__init__.py").write_text("", encoding="utf-8")
    (plugins_dir / "__init__.py").write_text("", encoding="utf-8")
    shutil.copytree(
        repo_root / "packages" / "chat_dynamics" / "sdk",
        plugins_dir / "astrbot_plugin_chat_dynamics" / "sdk",
    )
    (plugins_dir / "astrbot_plugin_chat_dynamics" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copytree(
        repo_root / "packages" / "dynamics_memory",
        plugins_dir / "astrbot_plugin_dynamics_memory",
        ignore=shutil.ignore_patterns("__pycache__"),
    )

    code = (
        "import sys; "
        "assert 'chat_dynamics' not in sys.modules and 'chat_dynamics.sdk' not in sys.modules; "
        "import data.plugins.astrbot_plugin_dynamics_memory.main as m; "
        "assert 'chat_dynamics.sdk' in sys.modules; "
        "assert hasattr(m, 'DynamicsMemoryPlugin')"
    )
    env = {**os.environ, "PYTHONPATH": str(fake_root)}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(fake_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
