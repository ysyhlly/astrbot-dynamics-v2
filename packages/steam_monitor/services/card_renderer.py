"""Lightweight lazy-Pillow PNG status card renderer (Botanical Paper palette, 2G RAM friendly)."""

from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path
from typing import Any

# Botanical Paper palette matching Dynamics v2 UI
_BG = (250, 248, 244)
_CARD = (255, 255, 255)
_BORDER = (229, 224, 214)
_INK = (31, 41, 51)
_MUTED = (107, 114, 128)
_GREEN = (45, 138, 94)
_AMBER = (180, 108, 42)
_BLUE = (47, 111, 168)

_CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/arial.ttf",
)


def _load_font(size: int) -> Any:
    from PIL import ImageFont

    for path in _CJK_FONT_CANDIDATES:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _truncate(text: str, max_chars: int) -> str:
    clean = str(text or "").strip()
    return clean if len(clean) <= max_chars else clean[: max(1, max_chars - 1)] + "…"


def render_status_card_bytes(
    *,
    badge: str,
    title: str,
    subtitle: str,
    lines: list[str] | None = None,
    accent: str = "green",
) -> bytes:
    """Render a crisp 680px Botanical Paper PNG status card via lazy-imported Pillow."""
    from PIL import Image, ImageDraw

    accent_rgb = {"green": _GREEN, "amber": _AMBER, "blue": _BLUE}.get(accent, _GREEN)
    extra_lines = [str(line).strip() for line in (lines or []) if str(line).strip()][:8]
    width = 680
    height = 188 + max(0, len(extra_lines)) * 30

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    # Outer card panel with subtle hairline border
    draw.rounded_rectangle([(18, 18), (width - 18, height - 18)], radius=16, fill=_CARD, outline=_BORDER, width=2)
    # Left accent bar
    draw.rounded_rectangle([(18, 18), (28, height - 18)], radius=6, fill=accent_rgb)

    font_badge = _load_font(15)
    font_title = _load_font(26)
    font_sub = _load_font(19)
    font_body = _load_font(16)

    # Badge pill
    badge_text = _truncate(badge, 24)
    draw.rounded_rectangle([(46, 36), (46 + max(96, len(badge_text) * 14 + 24), 66)], radius=12, fill=accent_rgb)
    draw.text((58, 42), badge_text, fill=(255, 255, 255), font=font_badge)

    # Brand mark top-right
    draw.text((width - 178, 42), "STEAM MONITOR", fill=_MUTED, font=font_badge)

    # Main title & subtitle
    draw.text((46, 82), _truncate(title, 32), fill=_INK, font=font_title)
    draw.text((46, 122), _truncate(subtitle, 44), fill=_MUTED, font=font_sub)

    if extra_lines:
        draw.line([(46, 158), (width - 42, 158)], fill=_BORDER, width=1)
        y = 172
        for line in extra_lines:
            draw.text((46, y), _truncate(line, 52), fill=_INK, font=font_body)
            y += 30

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_status_card_file(
    output_dir: Path,
    filename: str,
    *,
    badge: str,
    title: str,
    subtitle: str,
    lines: list[str] | None = None,
    accent: str = "green",
) -> Path:
    """Render card PNG and write it atomically inside ``output_dir``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw = render_status_card_bytes(badge=badge, title=title, subtitle=subtitle, lines=lines, accent=accent)
    target = output_dir / filename
    target.write_bytes(raw)
    return target
