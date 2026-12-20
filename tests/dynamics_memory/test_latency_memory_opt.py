"""Unit tests for dynamics_memory hot-path latency optimizations (W2/W5)."""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import DynamicsHub, ReplyContext
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, ExpressionLesson, LearningTrait, MemoryRecord, RecallHit
from dynamics_memory.services import index_text, vector_cache
from dynamics_memory.services.text_utils import cosine_similarities
from dynamics_memory.services.vector_cache import MemoryVectorCache


def _unit_vec(seed: int, dim: int = 32) -> list[float]:
    raw = [math.sin((seed + 1) * (i + 1) * 0.37) + math.cos((seed + 3) * (i + 2) * 0.19) for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in raw)) or 1.0
    return [x / norm for x in raw]


def test_vector_cache_accuracy_invalidation_lru_and_fallback(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_rerank": False})
    try:
        store = plugin.store
        umo_a = "qq:GroupMessage:7001"
        umo_b = "qq:GroupMessage:7002"
        ev_vis = store.add_evidence(EvidenceTurn(umo=umo_a, sender_id="u1", sender_name="Alice", text="可见证据"))
        ev_hid = store.add_evidence(EvidenceTurn(umo=umo_a, sender_id="u2", sender_name="Bob", text="隐藏证据"))

        mems: list[MemoryRecord] = []
        for idx in range(12):
            m = store.add_memory(
                MemoryRecord(
                    umo=umo_a,
                    content=f"记忆条目 {idx}",
                    evidence_ids=[ev_hid.id if idx == 11 else ev_vis.id],
                    importance=0.7,
                ),
                embedding=_unit_vec(idx, dim=32),
            )
            mems.append(m)
        # Also add a mismatched-dim vector (should be ignored cleanly for 32-dim query)
        store.add_memory(MemoryRecord(umo=umo_a, content="异维向量", importance=0.5), embedding=[1.0, 0.0, 0.0])

        q_vec = _unit_vec(3, dim=32)
        legacy_rows = store.fetch_memories_with_vectors(umo_a)
        legacy_sims = cosine_similarities(q_vec, [b for _, b in legacy_rows])
        legacy_top = sorted(
            ((r.id, max(0.0, float(s))) for (r, _), s in zip(legacy_rows, legacy_sims, strict=False) if s > 0.05),
            key=lambda p: (-p[1], p[0]),
        )[:6]

        cache = MemoryVectorCache(max_mb=64.0)
        v_cold = cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert cache.stats()["misses"] == 1 and cache.stats()["hits"] == 0
        v_warm = cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert cache.stats()["hits"] == 1 and cache.stats()["misses"] == 1
        assert [r.id for r, _ in v_cold] == [r.id for r, _ in v_warm]

        # Exact Top-K IDs & cosine error < 1e-3 against legacy float32 path
        assert [r.id for r, _ in v_warm] == [mid for mid, _ in legacy_top]
        for (rec, sim), (_, ref_sim) in zip(v_warm, legacy_top, strict=False):
            assert abs(sim - ref_sim) < 1e-3, f"id={rec.id} sim={sim} ref={ref_sim}"

        # Pure-Python non-numpy fallback matches identically
        fb_cache = MemoryVectorCache(max_mb=64.0, force_fallback=True)
        fb_res = fb_cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert [r.id for r, _ in fb_res] == [mid for mid, _ in legacy_top]
        for (_, sim), (_, ref_sim) in zip(fb_res, legacy_top, strict=False):
            assert abs(sim - ref_sim) < 1e-3

        # touch_memories must NOT bump vector_version or invalidate cache
        v_before_touch = store.vector_version
        store.touch_memories([mems[0].id])
        assert store.vector_version == v_before_touch
        cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert cache.stats()["hits"] == 2

        # Write mutations invalidate cache immediately
        v0 = store.vector_version
        m_extra = store.add_memory(MemoryRecord(umo=umo_a, content="新增匹配", importance=0.9), embedding=q_vec)
        assert store.vector_version > v0
        after_add = cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert any(r.id == m_extra.id for r, _ in after_add[:2]) and cache.stats()["misses"] == 2

        # update_memory invalidates
        v1 = store.vector_version
        store.update_memory(m_extra.id, embedding=[-x for x in q_vec])
        assert store.vector_version > v1
        after_upd = cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert all(r.id != m_extra.id for r, _ in after_upd)

        # delete_memory invalidates
        v2 = store.vector_version
        assert store.delete_memory(mems[3].id) is True
        assert store.vector_version > v2
        after_del = cache.search(store, umo_a, q_vec, limit=6, min_sim=0.05)
        assert all(r.id != mems[3].id for r, _ in after_del)

        # update_memory_status invalidates
        v3 = store.vector_version
        store.update_memory_status(mems[0].id, "superseded", superseded_by=mems[1].id)
        assert store.vector_version > v3

        # update_evidence(hidden=True) invalidates
        v4 = store.vector_version
        store.update_evidence(ev_hid.id, hidden=True)
        assert store.vector_version > v4
        after_ev_hide = cache.search(store, umo_a, _unit_vec(11, dim=32), limit=12, min_sim=0.05)
        assert all(r.id != mems[11].id for r, _ in after_ev_hide)

        # Privacy hide/unhide via chronicle_service invalidates cache even when already warm
        store.update_evidence(ev_hid.id, hidden=False)
        warm_before_priv = cache.search(store, umo_a, _unit_vec(11, dim=32), limit=12, min_sim=0.05)
        assert any(r.id == mems[11].id for r, _ in warm_before_priv)
        plugin.chronicle_service.hide_privacy_target(umo_a, "member", "u2")
        after_priv_hide = cache.search(store, umo_a, _unit_vec(11, dim=32), limit=12, min_sim=0.05)
        assert all(r.id != mems[11].id for r, _ in after_priv_hide)
        plugin.chronicle_service.unhide_privacy_target(umo_a, "member", "u2")
        after_priv_unhide = cache.search(store, umo_a, _unit_vec(11, dim=32), limit=12, min_sim=0.05)
        assert any(r.id == mems[11].id for r, _ in after_priv_unhide)

        # Strict LRU byte-cap eviction across multiple UMOs
        for idx in range(20):
            store.add_memory(MemoryRecord(umo=umo_b, content=f"B-{idx}"), embedding=_unit_vec(idx, dim=256))
        umo_c = "qq:GroupMessage:7003"
        for idx in range(20):
            store.add_memory(MemoryRecord(umo=umo_c, content=f"C-{idx}"), embedding=_unit_vec(idx, dim=256))
        q256 = _unit_vec(1, dim=256)
        # One 20x256 entry takes ~10.5 KiB as float16 or ~142 KiB as Python tuples.
        # Keep the same one-entry constraint with and without the optional accelerator.
        has_numpy = vector_cache._lazy_numpy() is not None
        for fallback in (False, True) if has_numpy else (False,):
            budget_kib = 15 if has_numpy and not fallback else 160
            tiny_cache = MemoryVectorCache(max_mb=budget_kib / 1024, force_fallback=fallback)
            for room in (umo_b, umo_c):
                tiny_cache.search(store, room, q256, limit=5)
                st = tiny_cache.stats()
                assert st["entries"] == 1
                assert st["max_bytes"] // 2 < st["total_bytes"] <= st["max_bytes"]
            assert st["evictions"] == 1
            tiny_cache.search(store, umo_c, q256, limit=5)
            assert tiny_cache.stats()["hits"] == 1
            tiny_cache.search(store, umo_b, q256, limit=5)
            assert tiny_cache.stats()["misses"] == 3 and tiny_cache.stats()["evictions"] == 2

            # Oversized entries still return results and never breach the byte cap.
            micro_cache = MemoryVectorCache(max_mb=1.0 / 1024, force_fallback=fallback)
            res_micro = micro_cache.search(store, umo_b, q256, limit=3)
            assert len(res_micro) >= 1 and res_micro[0][0].content == "B-1"
            assert micro_cache.stats()["entries"] == 0 and micro_cache.stats()["total_bytes"] == 0
    finally:
        plugin.dispose()


def test_parallel_retrieval_and_nonblocking_touch(tmp_path: Path, monkeypatch: Any) -> None:
    hub = DynamicsHub()

    async def slow_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
        await asyncio.sleep(0.12)
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    hub.llm.bind_embed(slow_embed)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_rerank": False})
    try:
        umo = "qq:GroupMessage:7101"
        m = plugin.store.add_memory(
            MemoryRecord(umo=umo, content="阿明周末去海边看日出", importance=0.8),
            indexed_tokens=index_text("阿明周末去海边看日出"),
            embedding=[1.0, 0.0, 0.0, 0.0],
        )

        orig_fts = plugin.store.search_memories_fts

        def slow_fts(*args: Any, **kwargs: Any) -> Any:
            time.sleep(0.12)
            return orig_fts(*args, **kwargs)

        monkeypatch.setattr(plugin.store, "search_memories_fts", slow_fts)

        # 1. FTS5 + vector search run concurrently (~0.12s, not ~0.24s)
        async def _check_parallel() -> float:
            t0 = time.perf_counter()
            hits = await plugin.recall_service.builtin_retrieve(umo, "海边日出", top_k=5)
            elapsed = time.perf_counter() - t0
            assert len(hits) == 1 and hits[0].memory_id == m.id
            return elapsed

        elapsed_ret = asyncio.run(_check_parallel())
        assert elapsed_ret < 0.21, f"Expected parallel BM25+vector (<0.21s), got {elapsed_ret:.3f}s"

        # 2. touch_memories runs non-blocking in background and updates access time only
        monkeypatch.setattr(plugin.store, "search_memories_fts", orig_fts)
        orig_touch = plugin.store.touch_memories

        def slow_touch(ids: list[int], now: float | None = None, *, reinforce=True) -> None:
            time.sleep(0.18)
            orig_touch(ids, now=now, reinforce=reinforce)

        monkeypatch.setattr(plugin.store, "touch_memories", slow_touch)

        async def _check_nonblocking_touch() -> None:
            t0 = time.perf_counter()
            hits = await plugin.recall_service.recall(umo, "海边日出", top_k=5, use_vector=False, touch=True)
            elapsed = time.perf_counter() - t0
            assert hits and elapsed < 0.12, f"recall() blocked on touch_memories: {elapsed:.3f}s"
            assert plugin.recall_service._bg_tasks
            await asyncio.gather(*list(plugin.recall_service._bg_tasks), return_exceptions=True)

        asyncio.run(_check_nonblocking_touch())
        refreshed = plugin.store.get_memory(m.id)
        assert refreshed is not None and refreshed.reinforcement_count == 0 and refreshed.last_accessed_at > m.last_accessed_at
    finally:
        plugin.dispose()


def test_smart_rerank_fast_skip_and_timeout_degradation(tmp_path: Path) -> None:
    hub = DynamicsHub()
    rerank_calls: list[tuple[str, int]] = []
    slow_mode = {"sleep": 0.0}

    async def fake_rerank(query: str, docs: list[str], **_kw: Any) -> list[dict[str, Any]]:
        rerank_calls.append((query, len(docs)))
        if slow_mode["sleep"] > 0:
            await asyncio.sleep(slow_mode["sleep"])
        return [{"index": i, "score": max(0.1, 0.9 - i * 0.1)} for i in range(len(docs))]

    hub.llm.bind_rerank(fake_rerank)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False})
    try:
        svc = plugin.recall_service
        h1 = RecallHit(memory_id=1, content="猫喜欢晒太阳", score=0.90)
        h2 = RecallHit(memory_id=2, content="狗喜欢跑步", score=0.70)
        h3 = RecallHit(memory_id=3, content="鸟喜欢唱歌", score=0.65)

        # 1. len(hits) <= 2 without conflicts -> fast-skips remote rerank
        res_two = asyncio.run(svc.builtin_rerank("猫", [h1, h2], top_k=5))
        assert len(res_two) == 2 and len(rerank_calls) == 0

        # 2. len(hits) >= 3 with fast_skip=True & margin >= 0.12 -> skips remote rerank
        res_margin = asyncio.run(svc.builtin_rerank("猫", [h1, h2, h3], top_k=5, fast_skip=True))
        assert len(res_margin) == 3 and len(rerank_calls) == 0

        # 3. len(hits) >= 3 with fast_skip=True & tight margin (< 0.12) -> runs remote rerank
        h_close = RecallHit(memory_id=4, content="猫喜欢午睡", score=0.85)
        asyncio.run(svc.builtin_rerank("猫", [h1, h_close, h3], top_k=5, fast_skip=True))
        assert len(rerank_calls) == 1

        # 4. Conflicting hits (even len == 2) -> ALWAYS runs remote rerank
        hc1 = RecallHit(memory_id=10, content="喜欢抹茶", score=0.90, conflicts=[{"reason": "polarity_conflict"}])
        hc2 = RecallHit(memory_id=11, content="不喝抹茶", score=0.50)
        asyncio.run(svc.builtin_rerank("抹茶", [hc1, hc2], top_k=5, fast_skip=True))
        assert len(rerank_calls) == 2

        # 5. Private chat & speaker recall -> ALWAYS keep full remote rerank even with 2 hits
        priv_umo = "qq:FriendMessage:9001"
        for txt in ("私聊记忆关于咖啡一", "私聊记忆关于咖啡二"):
            plugin.store.add_memory(
                MemoryRecord(umo=priv_umo, content=txt, importance=0.8),
                indexed_tokens=index_text(txt),
            )
        asyncio.run(svc.recall(priv_umo, "咖啡", top_k=5, touch=False))
        assert len(rerank_calls) == 3

        grp_umo = "qq:GroupMessage:9002"
        for txt in ("Alice 喜欢弹吉他", "Alice 养了两只仓鼠"):
            plugin.store.add_memory(
                MemoryRecord(umo=grp_umo, content=txt, importance=0.8),
                indexed_tokens=index_text(txt),
            )
        asyncio.run(svc.recall(grp_umo, "还记得我吗", sender_id="u_alice", sender_name="Alice", top_k=5, touch=False))
        assert len(rerank_calls) == 4

        # 6. Disabling memory_rerank_fast_skip_enabled restores remote rerank for len == 2
        plugin.config["memory_rerank_fast_skip_enabled"] = False
        asyncio.run(svc.builtin_rerank("猫", [h1, h2], top_k=5, fast_skip=True))
        assert len(rerank_calls) == 5

        # 7. Slow remote rerank > 1.2s times out cleanly and degrades to local fallback
        slow_mode["sleep"] = 1.6
        t0 = time.perf_counter()
        degraded = asyncio.run(svc.builtin_rerank("猫", [h1, h_close, h3], top_k=5))
        elapsed = time.perf_counter() - t0
        assert len(degraded) == 3 and elapsed < 1.5
    finally:
        plugin.dispose()


def test_context_tier_minimal_concurrent_builders_and_bg_backfill(tmp_path: Path, monkeypatch: Any) -> None:
    hub = DynamicsHub()
    embed_calls: list[list[str]] = []

    async def fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
        embed_calls.append(list(texts))
        await asyncio.sleep(0.10)
        return [[1.0, 0.0] for _ in texts]

    hub.llm.bind_embed(fake_embed)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_rerank": False})
    try:
        umo = "qq:GroupMessage:7201"
        now = time.time()
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                member_id="u1",
                category="impression",
                trait_key="core_impression",
                value={
                    "member_name": "小明",
                    "summary": "活泼爱接梗的老群友，经常分享猫咪照片和咖啡配方。" * 3,
                    "highlights": [{"tag": "爱猫", "detail": "家里有两只橘猫"}],
                },
            )
        )
        plugin.store.upsert_trait(
            LearningTrait(
                umo=umo,
                member_id="",
                category="slang",
                trait_key="冲冲冲",
                value={"text": "冲冲冲表示立刻开黑"},
            )
        )
        ev = plugin.store.add_evidence(EvidenceTurn(umo=umo, sender_id="u1", sender_name="小明", text="昨天买了手冲咖啡豆"), indexed_tokens="咖啡豆")
        plugin.store.add_memory(
            MemoryRecord(umo=umo, content="小明昨天买了手冲咖啡豆", importance=0.85, evidence_ids=[ev.id]),
            indexed_tokens=index_text("小明昨天买了手冲咖啡豆"),
            embedding=[1.0, 0.0],
        )
        plugin.store.feedback.upsert_lesson(
            ExpressionLesson(
                umo=umo,
                scope_type="group",
                lesson_key="avoid_cliche",
                kind="avoid",
                situation="群聊日常闲聊",
                guidance="别用客服腔回复",
                confidence=0.9,
            )
        )
        cue_id = plugin.runtime.followup_queue.enqueue_cue(
            umo=umo,
            member_id="u1",
            member_name="小明",
            summary="小明下单了手冲咖啡豆",
            category="event",
            group_id="7201",
            now=now - 15 * 3600.0,
        )
        assert cue_id > 0
        plugin.store.execute(
            "UPDATE followup_cues SET due_at = ?, expires_at = ? WHERE id = ?",
            (now - 3600.0, now + 36000.0, cue_id),
        )

        # 1. Minimal tier: only compact member_impression (<=300 chars), skips recall/learning/feedback/followup
        ctx_min = ReplyContext(
            umo=umo,
            group_id="7201",
            persona_id="",
            sender_id="u1",
            sender_name="小明",
            trigger_text="晚安",
            extra={"context_tier": "minimal"},
        )
        out_min = asyncio.run(plugin.runtime._before_reply_context(ctx_min))
        assert len(embed_calls) == 0
        assert out_min.extra["memory_hits"] == [] and out_min.extra["memory_injected_ids"] == []
        assert all(not b.startswith(("[memory]", "[learning]", "[expression_feedback]", "[followup_cue]")) for b in out_min.system_blocks)
        imp_blocks_min = [b for b in out_min.system_blocks if b.startswith("[member_impression]")]
        assert len(imp_blocks_min) <= 1
        if imp_blocks_min:
            assert len(imp_blocks_min[0]) <= 340

        # 2. Full/Standard tier: batched local builders run concurrently with recall, preserving deterministic block order
        orig_fb = plugin.runtime.feedback_eval.build_reply_feedback_block

        def slow_fb(*args: Any, **kwargs: Any) -> Any:
            time.sleep(0.10)
            return orig_fb(*args, **kwargs)

        monkeypatch.setattr(plugin.runtime.feedback_eval, "build_reply_feedback_block", slow_fb)

        ctx_full = ReplyContext(
            umo=umo,
            group_id="7201",
            persona_id="",
            sender_id="u1",
            sender_name="小明",
            trigger_text="冲冲冲聊一下咖啡豆",
            extra={"context_tier": "standard"},
        )
        t0 = time.perf_counter()
        out_full = asyncio.run(plugin.runtime._before_reply_context(ctx_full))
        elapsed_full = time.perf_counter() - t0
        assert elapsed_full < 0.19, f"Expected local SQLite blocks + recall concurrency (<0.19s), got {elapsed_full:.3f}s"

        headers = [b.split("\n", 1)[0] for b in out_full.system_blocks]
        assert headers == ["[member_impression]", "[memory]", "[learning]", "[expression_feedback]", "[followup_cue]"]

        # 3. Interactive backfill check runs off hot path without blocking _before_reply_context
        monkeypatch.setattr(plugin.runtime.feedback_eval, "build_reply_feedback_block", orig_fb)
        plugin.relation_store.upsert_member(umo, "u_new", "新人阿青", message_count=30, last_seen=now)
        orig_elig = plugin.runtime.impression_service.check_member_eligibility
        backfill_checked = {"called": False}

        def slow_elig(*args: Any, **kwargs: Any) -> Any:
            time.sleep(0.16)
            backfill_checked["called"] = True
            return orig_elig(*args, **kwargs)

        monkeypatch.setattr(plugin.runtime.impression_service, "check_member_eligibility", slow_elig)

        async def _check_bg_backfill() -> None:
            ctx_bf = ReplyContext(
                umo=umo,
                group_id="7201",
                persona_id="",
                sender_id="u_new",
                sender_name="新人阿青",
                trigger_text="冲冲冲",
            )
            t_start = time.perf_counter()
            await plugin.runtime._before_reply_context(ctx_bf)
            dt = time.perf_counter() - t_start
            # embed sleeps 0.10s, backfill sleeps 0.16s -> if backfill ran inline, dt would be >= 0.26s
            assert dt < 0.18, f"Backfill check blocked hot path: {dt:.3f}s"
            await asyncio.gather(*list(plugin.runtime._bg_tasks), return_exceptions=True)

        asyncio.run(_check_bg_backfill())
        assert backfill_checked["called"] is True
    finally:
        plugin.dispose()


def test_vector_cache_import_keeps_numpy_lazy() -> None:
    code = (
        "import sys; "
        "import dynamics_memory; "
        "import dynamics_memory.services.vector_cache; "
        "assert 'numpy' not in sys.modules"
    )
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(repo_root / "packages")}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
