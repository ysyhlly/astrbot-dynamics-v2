"""Latency optimization tests for visual_media (StickerSearchIndex, context tiers, async auto-collect)."""

from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from chat_dynamics.sdk import ReplyContext, TurnEvent, reset_hub
from visual_media.runtime import VisualMediaRuntime
from visual_media.services import sticker_index as sticker_index_mod
from visual_media.services.sticker_utils import cosine_similarity


def _make_png(color: tuple[int, int, int], *, pattern: int = 0) -> bytes:
    img = Image.new("RGB", (32, 32), color)
    for x in range(32):
        for y in range(32):
            if (x + y + pattern) % 5 == 0:
                img.putpixel((x, y), ((color[0] + 60) % 256, (color[1] + 90) % 256, (color[2] + 30) % 256))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_sticker_index_caches_snapshots_and_invalidates_on_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        hub = reset_hub()
        vec_map = {
            "早安": [1.0, 0.0, 0.0],
            "morning": [0.98, 0.2, 0.0],
            "生气": [0.0, 1.0, 0.0],
            "开心": [0.2, 0.0, 0.98],
        }

        async def _fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
            out: list[list[float]] = []
            for t in texts:
                for k, v in vec_map.items():
                    if k in t:
                        out.append(v)
                        break
                else:
                    out.append([0.1, 0.1, 0.1])
            return out

        hub.llm.bind_embed(_fake_embed)
        rt = VisualMediaRuntime(tmp_path / "vis", config={"enable_embedding_search": True})
        rt.start()
        try:
            assert rt.library is not None
            s1, _ = await rt.library.collect_sticker(
                image_bytes=_make_png((20, 120, 220), pattern=1),
                overlay_text="早安",
                tags=["早安", "问候"],
                category="greeting",
            )
            s2, _ = await rt.library.collect_sticker(
                image_bytes=_make_png((220, 40, 40), pattern=2),
                overlay_text="气死我了",
                tags=["生气"],
                category="angry",
            )

            all_calls = 0
            emb_calls = 0
            orig_all = rt.store.all_stickers
            orig_emb = rt.store.get_embeddings

            def _spy_all(*a: Any, **kw: Any) -> Any:
                nonlocal all_calls
                all_calls += 1
                return orig_all(*a, **kw)

            def _spy_emb(*a: Any, **kw: Any) -> Any:
                nonlocal emb_calls
                emb_calls += 1
                return orig_emb(*a, **kw)

            monkeypatch.setattr(rt.store, "all_stickers", _spy_all)
            monkeypatch.setattr(rt.store, "get_embeddings", _spy_emb)

            # Cold search populates snapshot (1 all_stickers + 1 get_embeddings)
            hits1 = await rt.library.search_stickers("morning", limit=5)
            assert hits1 and hits1[0].sticker.sticker_id == s1.sticker_id
            assert all_calls == 1 and emb_calls == 1

            # Verify embedding score accuracy against reference cosine_similarity
            ref_cos = cosine_similarity(vec_map["morning"], vec_map["早安"])
            assert abs(hits1[0].embedding_score - ref_cos) < 1e-4

            # Warm search reuses snapshot: ZERO DB calls for stickers/embeddings
            hits2 = await rt.library.search_stickers("morning", limit=5)
            assert hits2 and hits2[0].sticker.sticker_id == s1.sticker_id
            assert all_calls == 1 and emb_calls == 1

            # Pure-Python fallback (no numpy) produces matching scores after invalidation
            ver_before = rt.library.index.version
            monkeypatch.setattr(sticker_index_mod, "_NP_MOD", None)
            rt.library.index.invalidate()
            assert rt.library.index.version == ver_before + 1
            hits_py = await rt.library.search_stickers("morning", limit=5)
            assert hits_py and hits_py[0].sticker.sticker_id == s1.sticker_id
            assert abs(hits_py[0].embedding_score - ref_cos) < 1e-4
            assert all_calls == 2 and emb_calls == 2

            # Write invalidation: update_sticker bumps version and rebuilds on next search
            ver_u = rt.library.index.version
            await rt.library.update_sticker(s2.sticker_id, {"overlay_text": "早安开心"})
            assert rt.library.index.version > ver_u
            hits_after_update = await rt.library.search_stickers("开心", limit=5)
            assert any(h.sticker.sticker_id == s2.sticker_id for h in hits_after_update)
            assert all_calls == 3

            # Write invalidation: direct store.save_embedding & delete_sticker
            ver_e = rt.library.index.version
            rt.store.save_embedding(s2.sticker_id, [0.99, 0.01, 0.0])
            assert rt.library.index.version > ver_e

            ver_d = rt.library.index.version
            assert rt.library.delete_sticker(s2.sticker_id) is True
            assert rt.library.index.version > ver_d
            hits_after_del = await rt.library.search_stickers("生气", limit=5)
            assert all(h.sticker.sticker_id != s2.sticker_id for h in hits_after_del)
        finally:
            rt.stop()
            reset_hub()

    asyncio.run(_run())


def test_search_stickers_runs_db_and_scoring_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        reset_hub()
        rt = VisualMediaRuntime(tmp_path / "vis_thread", config={"enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library is not None
            await rt.library.collect_sticker(
                image_bytes=_make_png((50, 180, 90), pattern=3),
                overlay_text="加油",
                tags=["加油"],
            )
            loop_tid = threading.get_ident()
            seen_tids: list[int] = []
            orig_score = rt.library.index.score_snapshot

            def _spy_score(*a: Any, **kw: Any) -> Any:
                seen_tids.append(threading.get_ident())
                return orig_score(*a, **kw)

            monkeypatch.setattr(rt.library.index, "score_snapshot", _spy_score)
            hits = await rt.library.search_stickers("加油", limit=3)
            assert hits and seen_tids
            assert all(tid != loop_tid for tid in seen_tids)
        finally:
            rt.stop()
            reset_hub()

    asyncio.run(_run())


def test_before_reply_context_tier_and_decision_action_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        hub = reset_hub()
        embed_calls: list[list[str]] = []

        async def _fake_embed(texts: list[str], **_kw: Any) -> list[list[float]]:
            embed_calls.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

        hub.llm.bind_embed(_fake_embed)
        rt = VisualMediaRuntime(tmp_path / "vis_tiers", config={"enable_embedding_search": True})
        rt.start()
        try:
            assert rt.library is not None and rt.tools is not None
            await rt.library.collect_sticker(
                image_bytes=_make_png((100, 100, 240), pattern=4),
                overlay_text="收到啦",
                tags=["收到", "好的"],
            )
            embed_calls.clear()

            search_calls: list[dict[str, Any]] = []
            orig_search = rt.library.search_stickers

            async def _spy_search(*a: Any, **kw: Any) -> Any:
                search_calls.append(dict(kw))
                return await orig_search(*a, **kw)

            monkeypatch.setattr(rt.library, "search_stickers", _spy_search)

            # 1. decision_action == "close" -> skip sticker search completely
            ctx_close = ReplyContext(
                umo="qq:g1", group_id="g1", persona_id="p1", trigger_text="收到啦",
                extra={"context_tier": "standard", "decision": {"action": "close"}},
            )
            ctx_close = await rt.tools.before_reply_context(ctx_close)
            assert not ctx_close.system_blocks
            assert len(search_calls) == 0 and len(embed_calls) == 0

            # 2. context_tier == "minimal" -> skip sticker search completely
            ctx_min = ReplyContext(
                umo="qq:g1", group_id="g1", persona_id="p1", trigger_text="收到啦",
                extra={"context_tier": "minimal", "decision": {"action": "reply"}},
            )
            ctx_min = await rt.tools.before_reply_context(ctx_min)
            assert not ctx_min.system_blocks
            assert len(search_calls) == 0 and len(embed_calls) == 0

            # 3. decision_action == "acknowledge" -> lexical-only search (use_embeddings=False, zero embed calls!)
            ctx_ack = ReplyContext(
                umo="qq:g1", group_id="g1", persona_id="p1", trigger_text="收到啦",
                extra={"context_tier": "standard", "decision": {"action": "acknowledge"}},
            )
            ctx_ack = await rt.tools.before_reply_context(ctx_ack)
            assert any("[visual_stickers]" in b for b in ctx_ack.system_blocks)
            assert len(search_calls) == 1 and search_calls[0]["use_embeddings"] is False
            assert len(embed_calls) == 0

            # 4. full tier + reply -> hybrid search with embeddings
            ctx_full = ReplyContext(
                umo="qq:g1", group_id="g1", persona_id="p1", trigger_text="收到啦",
                extra={"context_tier": "full", "decision": {"action": "reply"}},
            )
            ctx_full = await rt.tools.before_reply_context(ctx_full)
            assert any("[visual_stickers]" in b for b in ctx_full.system_blocks)
            assert len(search_calls) == 2 and search_calls[1]["use_embeddings"] is True
            assert len(embed_calls) == 1
        finally:
            rt.stop()
            reset_hub()

    asyncio.run(_run())


def test_on_turn_ingested_auto_collect_is_non_blocking_and_supports_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(
            tmp_path / "vis_bg",
            config={"auto_collect_stickers": True, "enable_embedding_search": False},
        )
        rt.start()
        try:
            assert rt.tools is not None
            # This covers the original compatibility path on older hosts without IORunner.
            monkeypatch.setattr(rt.handle, "submit_io", None)
            img_1 = _make_png((200, 80, 120), pattern=5)
            img_2 = _make_png((30, 190, 210), pattern=6)
            bg_names: list[str] = []
            orig_submit = hub.llm.submit_background

            def _spy_submit(factory: Any, **kw: Any) -> bool:
                bg_names.append(str(kw.get("name") or ""))
                return orig_submit(factory, **kw)

            monkeypatch.setattr(hub.llm, "submit_background", _spy_submit)

            async def _slow_load(item: dict[str, Any], **_kw: Any) -> bytes | None:
                await asyncio.sleep(0.2)
                return item.get("bytes")

            monkeypatch.setattr(rt.tools, "_load_attachment_bytes", _slow_load)

            t0 = time.perf_counter()
            await hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo="qq:g:9", group_id="9", sender_id="u1", sender_name="Alice",
                    text="哈哈哈好可爱",
                    metadata={"image_attachments": [{"bytes": img_1, "overlay_text": "异步图1"}]},
                ),
            )
            elapsed = time.perf_counter() - t0
            assert elapsed < 0.12, f"on_turn_ingested blocked for {elapsed:.3f}s"
            assert any(n.startswith("visual:auto_collect:") for n in bg_names)

            await rt.tools.wait_pending_auto_collect(timeout=5.0)
            assert len(rt.store.all_stickers()) == 1

            # Fallback to tracked asyncio.create_task when submit_background is unavailable
            monkeypatch.setattr(hub.llm, "submit_background", None)
            t1 = time.perf_counter()
            await hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo="qq:g:9", group_id="9", sender_id="u2", sender_name="Bob",
                    text="look",
                    metadata={"image_attachments": [{"bytes": img_2, "overlay_text": "异步图2"}]},
                ),
            )
            assert (time.perf_counter() - t1) < 0.12
            await rt.tools.wait_pending_auto_collect(timeout=5.0)
            assert len(rt.store.all_stickers()) == 2
        finally:
            await hub.llm.shutdown()
            rt.stop()
            reset_hub()

    asyncio.run(_run())
