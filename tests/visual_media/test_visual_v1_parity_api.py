"""Tests for v1-parity Visual Workshop REST APIs (batch, dedup, split commit, refs, jobs, config)."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import reset_hub
from visual_media import VisualMediaRuntime


def _make_png(color: tuple[int, int, int], *, pattern: int = 0) -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (48, 48), color)
    draw = ImageDraw.Draw(im)
    if pattern == 1:
        for i in range(0, 48, 6):
            draw.line([(i, 0), (i, 48)], fill=(255, 255, 255), width=2)
    elif pattern == 2:
        draw.ellipse([6, 6, 42, 42], fill=(30, 30, 30), outline=(250, 210, 80), width=3)
    else:
        draw.rectangle([8, 8, 40, 40], fill=(240, 240, 240))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_2x2_sheet() -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (160, 160), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    colors = [(220, 60, 60), (60, 180, 220), (80, 190, 90), (230, 170, 50)]
    for idx, color in enumerate(colors):
        r, c = divmod(idx, 2)
        draw.ellipse([c * 80 + 12, r * 80 + 12, (c + 1) * 80 - 12, (r + 1) * 80 - 12], fill=color, outline=(10, 10, 10))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_sticker_batch_dedup_merge_and_reindex(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()

        async def fake_embed(texts: list[str], **_kwargs: Any) -> list[list[float]]:
            return [[1.0, 0.5, 0.25] for _ in texts]

        hub.llm.bind_embed(fake_embed)
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": True})
        rt.start()
        try:
            # Upload two visually identical stickers (allow_visual_dup=True) + one distinct sticker
            img_a = _make_png((200, 60, 60), pattern=1)
            img_a_near = _make_png((201, 60, 60), pattern=1)
            img_b = _make_png((40, 120, 200), pattern=2)

            r1 = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers",
                body={"image_base64": base64.b64encode(img_a).decode("ascii"), "tags": ["猫猫"], "category": "happy"},
            )
            r2 = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers",
                body={
                    "image_base64": base64.b64encode(img_a_near).decode("ascii"),
                    "tags": ["可爱"],
                    "category": "happy",
                    "allow_visual_dup": True,
                },
            )
            r3 = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers",
                body={"image_base64": base64.b64encode(img_b).decode("ascii"), "category": "general"},
            )
            s1, s2, s3 = r1["sticker"]["sticker_id"], r2["sticker"]["sticker_id"], r3["sticker"]["sticker_id"]

            # Duplicate clusters detect s1 + s2 with full comparison metadata and merge cleanly
            dups = await hub.panel.dispatch("GET", "/api/dynamics/visual/stickers/duplicates")
            assert dups["count"] == 1
            cluster = dups["clusters"][0]
            assert {m["sticker_id"] for m in cluster["members"]} == {s1, s2}
            for m in cluster["members"]:
                assert m["file_size"] > 0 and m["width"] == 48 and m["height"] == 48
                assert "use_count" in m and "category" in m and "description" in m

            merged = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/duplicates/merge",
                body={"keeper_id": s1, "remove_ids": [s2], "merge_tags": True},
            )
            assert merged["removed_count"] == 1
            assert set(merged["keeper"]["tags"]) >= {"猫猫", "可爱"}

            # Batch update add_tags + category, then batch delete
            batch_upd = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/batch",
                body={"sticker_ids": [s1, s3], "action": "update", "category": "troll", "add_tags": ["精选"]},
            )
            assert batch_upd["affected"] == 2
            reindexed = await hub.panel.dispatch("POST", "/api/dynamics/visual/stickers/reindex", body={"force": True})
            assert reindexed["indexed"] == 2

            overview = await hub.panel.dispatch("GET", "/api/dynamics/visual/overview")
            assert overview["facets"]["categories"]["troll"] == 2

            batch_del = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/batch",
                body={"sticker_ids": [s3], "action": "delete"},
            )
            assert batch_del["affected"] == 1
        finally:
            rt.stop()

    asyncio.run(_run())


def test_split_preview_commit_characters_jobs_and_config(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()

        async def fake_chat(prompt: str, **_kwargs: Any) -> str:
            _ = prompt
            return '{"status":"pass","issues":[],"reason":"appearance matches reference"}'

        hub.llm.bind_chat(fake_chat)
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            # 1. Interactive split returns per-piece preview_base64 by default; selective commit saves chosen subset
            sheet_b64 = base64.b64encode(_make_2x2_sheet()).decode("ascii")
            split_res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/split",
                body={"image_base64": sheet_b64, "mode": "grid", "rows": 2, "cols": 2, "transparent": True},
            )
            assert split_res["count"] == 4
            assert all(item.get("preview_base64") for item in split_res["items"])

            chosen = split_res["items"][:2]
            commit_res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/split/commit",
                body={"items": chosen, "character": "anan", "category": "happy"},
            )
            assert commit_res["saved_count"] == 2
            stk_id_1 = commit_res["items"][0]["sticker_id"]
            stk_id_2 = commit_res["items"][1]["sticker_id"]

            # 2. Character profile CRUD + attach/detach references + VLM consistency tester
            await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/characters",
                body={"key": "anan", "name": "夏目安安", "appearance": "dark hair", "references": [stk_id_1]},
            )
            attached = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/characters/references",
                body={"key": "anan", "action": "attach", "sticker_ids": [stk_id_2], "isolate_references": True},
            )
            assert len(attached["character"]["references"]) == 2
            assert len(attached["character"]["reference_stickers"]) == 2

            detached = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/characters/references",
                body={"key": "anan", "action": "detach", "sticker_ids": [stk_id_2]},
            )
            assert detached["character"]["references"] == [stk_id_1]

            # 3. Generate image + preview + VLM check + save to library + retry + delete
            gen = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/generate",
                body={"prompt": "reading in garden", "character_key": "anan"},
            )
            job_id = gen["job"]["job_id"]
            job_prev = await hub.panel.dispatch("GET", "/api/dynamics/visual/jobs/preview", query={"job_id": job_id})
            assert job_prev["data_base64"] and job_prev["total_outputs"] == 1

            chk = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/characters/check",
                body={"key": "anan", "job_id": job_id},
            )
            assert chk["check_result"]["status"] == "pass"

            saved = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/jobs/save",
                body={"job_id": job_id, "category": "comfort", "tags": ["生成收藏"]},
            )
            assert saved["sticker"]["sticker_id"].startswith("stk_")

            retried = await hub.panel.dispatch("POST", "/api/dynamics/visual/jobs/retry", body={"job_id": job_id})
            assert retried["job"]["status"] == "completed" and retried["job"]["job_id"] != job_id

            del_job = await hub.panel.dispatch(
                "POST", "/api/dynamics/visual/jobs/delete", body={"job_id": job_id, "remove_files": True}
            )
            assert del_job["deleted"] is True

            # 4. Preferences delete/reset & Visual Config editor (with API key masking & persistence)
            await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/preferences",
                body={"scope_key": "group:99", "frequency": "less"},
            )
            del_pref = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/preferences/delete",
                body={"scope_key": "group:99"},
            )
            assert del_pref["deleted"] is True

            cfg_res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={
                    "image_provider": "openai",
                    "image_api_key": "sk-secret-key-123456",
                    "image_model": "gpt-image-1",
                    "character_check_enabled": True,
                },
            )
            assert cfg_res["config"]["image_provider"] == "openai"
            assert cfg_res["config"]["image_api_key_set"] is True
            assert "secret" not in cfg_res["config"]["image_api_key_masked"]

            cfg_get = await hub.panel.dispatch("GET", "/api/dynamics/visual/config")
            assert "aspect_ratios" in cfg_get["options"]
            assert "image_provider" in cfg_get["schema"]
            assert len(cfg_get["schema"]) == 9
        finally:
            rt.stop()

        # Verify persisted visual_config.json survives runtime restart
        rt2 = VisualMediaRuntime(tmp_path)
        assert rt2.get_config_view()["image_model"] == "gpt-image-1"
        assert rt2.get_config_view()["character_check_enabled"] is True

    asyncio.run(_run())


def test_sticker_batch_upload_and_cap(tmp_path: Path) -> None:
    import pytest

    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            b1 = base64.b64encode(_make_png((180, 40, 40), pattern=1)).decode("ascii")
            b2 = base64.b64encode(_make_png((40, 180, 90), pattern=2)).decode("ascii")
            res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/batch_upload",
                body={
                    "category": "happy",
                    "tags": ["批量"],
                    "character": "miko",
                    "items": [
                        {"image_base64": b1, "description": "first"},
                        {"image_base64": b2, "description": "second", "category": "comfort"},
                        {"image_base64": b1, "description": "dup-of-first"},
                    ],
                },
            )
            assert res["status"] == "ok"
            assert res["created_count"] == 2
            assert res["duplicate_count"] == 1
            assert res["failed_count"] == 0
            assert res["items"][1]["sticker"]["category"] == "comfort"
            assert res["items"][0]["sticker"]["character"] == "miko"

            # Reject > 20 items in one batch_upload call
            with pytest.raises(ValueError):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/visual/stickers/batch_upload",
                    body={"items": [{"image_base64": b1} for _ in range(21)]},
                )
        finally:
            rt.stop()

    asyncio.run(_run())


def test_config_schema_console_groups_secret_and_group_reset(tmp_path: Path) -> None:
    from chat_dynamics.sdk import SECRET_MASK

    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock"})
        rt.start()
        try:
            payload = await hub.panel.dispatch("GET", "/api/dynamics/visual/config")
            assert payload["status"] == "ok"
            assert payload["total_keys"] >= 80
            assert len(payload["groups"]) == 6
            assert payload["total_keys"] == sum(len(g["items"]) for g in payload["groups"])
            assert "defaults" in payload and "modified_keys" in payload

            # Update fields across two groups + secret API key
            upd = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={
                    "split_bg_tolerance": 42,
                    "split_padding_px": 10,
                    "image_api_key": "sk-live-secret-999",
                    "total_timeout": 120,
                },
            )
            assert upd["config"]["split_bg_tolerance"] == 42
            assert upd["config"]["image_api_key"] == SECRET_MASK
            assert upd["config"]["image_api_key_set"] is True
            assert "split_bg_tolerance" in upd["modified_keys"]
            assert rt.generation is not None and rt.generation.backend.timeout == 120.0

            # Sending masked secret back preserves existing secret cleanly
            roundtrip = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={"image_api_key": SECRET_MASK, "default_aspect_ratio": "16:9"},
            )
            assert roundtrip["config"]["image_api_key_set"] is True
            assert rt.config["image_api_key"] == "sk-live-secret-999"
            assert roundtrip["config"]["default_aspect_ratio"] == "16:9"

            # Single-group reset resets ONLY splitter group, preserving generation group
            reset_one = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={"reset": True, "group_id": "splitter"},
            )
            assert reset_one["config"]["split_bg_tolerance"] == 24
            assert reset_one["config"]["default_aspect_ratio"] == "16:9"
            assert reset_one["config"]["image_api_key_set"] is True

            # Full reset restores all keys to defaults
            reset_all = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={"reset": True},
            )
            assert reset_all["modified_keys"] == []
            assert reset_all["config"]["default_aspect_ratio"] == "1:1"
        finally:
            rt.stop()

    asyncio.run(_run())


def test_preview_sniffs_real_mime_from_magic_bytes(tmp_path: Path) -> None:
    """Preview endpoints must sniff GIF/JPEG/WebP/PNG from magic bytes even if DB/ext says png."""
    from PIL import Image

    from visual_media.models import ImageJob, StickerEntry

    def _encode(fmt: str) -> bytes:
        im = Image.new("RGB", (16, 16), (120, 180, 90))
        buf = io.BytesIO()
        im.save(buf, format=fmt)
        return buf.getvalue()

    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library is not None
            samples = [
                ("stk_gif", _encode("GIF"), "image/gif"),
                ("stk_jpg", _encode("JPEG"), "image/jpeg"),
                ("stk_webp", _encode("WEBP"), "image/webp"),
                ("stk_png", _encode("PNG"), "image/png"),
            ]
            for idx, (sid, raw, expected_mime) in enumerate(samples):
                # Deliberately store with .png filename & img_format='png' to reproduce v1-migrated mismatch
                fp = rt.library.stickers_dir / f"{sid}.png"
                fp.write_bytes(raw)
                rt.store.upsert_sticker(
                    StickerEntry(
                        sticker_id=sid,
                        sha256=f"hash_{idx}",
                        file_path=str(fp),
                        img_format="png",
                        width=16,
                        height=16,
                    )
                )
                prev = await hub.panel.dispatch(
                    "GET", "/api/dynamics/visual/stickers/preview", query={"sticker_id": sid}
                )
                assert prev["mime_type"] == expected_mime
                assert base64.b64decode(prev["data_base64"]) == raw

            # Same check for job output preview with mismatched .png extension on JPEG bytes
            jpg_out = rt.data_dir / "generated" / "mismatched.png"
            jpg_raw = _encode("JPEG")
            jpg_out.write_bytes(jpg_raw)
            rt.store.upsert_job(
                ImageJob(
                    job_id="job_mime_test",
                    mode="generate",
                    status="completed",
                    prompt="test",
                    output_paths=[str(jpg_out)],
                )
            )
            jprev = await hub.panel.dispatch(
                "GET", "/api/dynamics/visual/jobs/preview", query={"job_id": "job_mime_test"}
            )
            assert jprev["mime_type"] == "image/jpeg"
        finally:
            rt.stop()

    asyncio.run(_run())
