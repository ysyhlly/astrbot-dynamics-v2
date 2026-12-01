"""Tests for unified lightweight StickerSplitter (grid, contour, and auto modes)."""

from __future__ import annotations

import io
from pathlib import Path

from visual_media.services.sticker_splitter import StickerSplitter


def _make_grid_sheet(rows: int, cols: int, cell: int = 80, pad: int = 12) -> bytes:
    from PIL import Image, ImageDraw

    w = cols * cell
    h = rows * cell
    im = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    palette = [
        (220, 70, 70),
        (70, 170, 220),
        (80, 190, 100),
        (230, 170, 60),
        (170, 90, 210),
        (230, 110, 160),
    ]
    idx = 0
    for r in range(rows):
        for c in range(cols):
            x0 = c * cell + pad
            y0 = r * cell + pad
            x1 = (c + 1) * cell - pad
            y1 = (r + 1) * cell - pad
            draw.ellipse([x0, y0, x1, y1], fill=palette[idx % len(palette)], outline=(20, 20, 20), width=3)
            idx += 1
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_split_explicit_grid(tmp_path: Path) -> None:
    splitter = StickerSplitter()
    sheet = _make_grid_sheet(rows=2, cols=2)
    pieces = splitter.split(image_bytes=sheet, mode="grid", rows=2, cols=2, output_dir=tmp_path)
    assert len(pieces) == 4
    for piece in pieces:
        assert piece.width >= 60 and piece.height >= 60
        assert Path(piece.file_path).is_file()
        assert piece.image_bytes.startswith(b"\x89PNG")


def test_split_contour_and_transparent_rgba() -> None:
    from PIL import Image

    splitter = StickerSplitter()
    sheet = _make_grid_sheet(rows=2, cols=3, cell=90, pad=14)
    pieces = splitter.split(image_bytes=sheet, mode="contour", transparent=True)
    assert len(pieces) == 6
    # Verify reading order (top row y < bottom row y) and RGBA alpha channel
    assert pieces[0].box[1] < pieces[3].box[1]
    assert pieces[0].box[0] < pieces[1].box[0] < pieces[2].box[0]
    with Image.open(io.BytesIO(pieces[0].image_bytes)) as first:
        assert first.mode == "RGBA"
        # Corner of transparent sticker should have alpha == 0
        assert first.getpixel((0, 0))[3] == 0


def test_split_auto_mode_detects_stickers() -> None:
    splitter = StickerSplitter()
    sheet = _make_grid_sheet(rows=2, cols=2, cell=100, pad=16)
    pieces = splitter.split(image_bytes=sheet, mode="auto")
    assert len(pieces) == 4


def test_split_api_saves_to_library(tmp_path: Path) -> None:
    import asyncio
    import base64

    from chat_dynamics.sdk import reset_hub
    from visual_media import VisualMediaRuntime

    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            sheet_b64 = base64.b64encode(_make_grid_sheet(rows=2, cols=2, cell=80, pad=12)).decode("ascii")
            res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers/split",
                body={
                    "image_base64": sheet_b64,
                    "mode": "grid",
                    "rows": 2,
                    "cols": 2,
                    "transparent": True,
                    "save_to_library": True,
                    "character": "miko",
                    "category": "happy",
                },
            )
            assert res["status"] == "ok" and res["count"] == 4
            assert all(item["sticker_id"].startswith("stk_") for item in res["items"])
            listed = await hub.panel.dispatch("GET", "/api/dynamics/visual/stickers", query={"character": "miko"})
            assert listed["total"] == 4
        finally:
            rt.stop()

    asyncio.run(_run())
