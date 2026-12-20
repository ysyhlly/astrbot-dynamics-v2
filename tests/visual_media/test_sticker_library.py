"""Tests for StickerLibraryService: dedup, hybrid search, policies, and lazy imports."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
from pathlib import Path

from chat_dynamics.sdk import reset_hub
from visual_media import VisualMediaRuntime


def _make_png(color: tuple[int, int, int], *, stripe: bool = False, size: tuple[int, int] = (48, 48)) -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(im)
    if stripe:
        for i in range(0, size[0], 6):
            draw.line([(i, 0), (i, size[1])], fill=(255 - color[0], 255 - color[1], 255 - color[2]), width=2)
    else:
        draw.rectangle([8, 8, size[0] - 8, size[1] - 8], fill=(240, 240, 240))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_lazy_imports_no_pil_or_numpy_on_import() -> None:
    """Importing visual_media must NOT eagerly import PIL, numpy, or cv2."""
    code = (
        "import sys, importlib.util; "
        "exec('import astrbot.api.event, astrbot.api.message_components, astrbot.api.star') "
        "if importlib.util.find_spec('astrbot') else None; "
        "before = set(sys.modules); import visual_media; "
        "loaded = [m for m in ('PIL', 'numpy', 'cv2') if m in sys.modules and m not in before]; "
        "assert not loaded, f'Eagerly imported heavy deps: {loaded}'"
    )
    env_path = str(Path(__file__).resolve().parents[2] / "packages")
    proc = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {env_path!r}); {code}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_collect_dedup_and_metadata_update(tmp_path: Path) -> None:
    async def _run() -> None:
        reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library is not None
            img1 = _make_png((220, 60, 60), stripe=True)
            img2 = _make_png((40, 180, 90), stripe=False)

            entry1, created1 = await rt.library.collect_sticker(
                image_bytes=img1,
                category="happy",
                description="smiling cat waving",
                overlay_text="早安贴贴",
                tags=["猫猫", "早安"],
                character="miko",
            )
            assert created1 is True
            assert entry1.width == 48 and entry1.height == 48
            assert await asyncio.to_thread(Path(entry1.file_path).is_file)

            # Exact SHA-256 duplicate returns existing
            dup_exact, created_dup = await rt.library.collect_sticker(image_bytes=img1)
            assert created_dup is False
            assert dup_exact.sticker_id == entry1.sticker_id

            # Different image gets stored cleanly
            entry2, created2 = await rt.library.collect_sticker(
                image_bytes=img2,
                category="sad",
                description="crying puppy",
                overlay_text="呜呜呜",
                tags=["难过"],
            )
            assert created2 is True
            assert entry2.sticker_id != entry1.sticker_id

            updated = await rt.library.update_sticker(entry1.sticker_id, {"is_favorite": True, "tags": ["猫猫", "开心"]})
            assert updated.is_favorite is True
            assert "开心" in updated.tags
        finally:
            rt.stop()

    asyncio.run(_run())


def test_hybrid_search_with_embeddings_and_receipt_cooldown(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()

        async def fake_embed(texts: list[str], **_kwargs):
            out = []
            for t in texts:
                if "早安" in t or "开心" in t or "morning" in t:
                    out.append([1.0, 0.0, 0.0])
                elif "生气" in t or "angry" in t:
                    out.append([0.0, 1.0, 0.0])
                else:
                    out.append([0.0, 0.0, 1.0])
            return out

        hub.llm.bind_embed(fake_embed)
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": True})
        rt.start()
        try:
            assert rt.library is not None
            s1, _ = await rt.library.collect_sticker(
                image_bytes=_make_png((200, 50, 50), stripe=True),
                category="happy",
                overlay_text="早安呀",
                tags=["开心"],
            )
            s2, _ = await rt.library.collect_sticker(
                image_bytes=_make_png((50, 50, 200), stripe=False),
                category="angry",
                overlay_text="气死我了",
                tags=["生气"],
            )

            # Pure semantic match ("morning" has no lexical overlap with Chinese tags, relies on embedding!)
            hits = await rt.library.search_stickers("morning", limit=5)
            assert hits and hits[0].sticker.sticker_id == s1.sticker_id
            assert hits[0].embedding_score > 0.9

            # Record send receipt -> cooldown should demote s1 on immediate repeat search
            rt.library.set_policy(scope_key="group:100", frequency="auto", cooldown_seconds=300.0)
            rt.library.record_sent(s1.sticker_id, scope_key="group:100")
            hits_after = await rt.library.search_stickers("morning", scope_key="group:100", limit=5)
            assert hits_after[0].score < hits[0].score

            # Lexical match finds angry sticker cleanly
            angry_hits = await rt.library.search_stickers("气死", limit=5)
            assert angry_hits and angry_hits[0].sticker.sticker_id == s2.sticker_id
        finally:
            rt.stop()

    asyncio.run(_run())
