"""Lightweight lazy-Pillow PNG status card renderer (Botanical Paper palette, 2G RAM friendly)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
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

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)
_LATIN_FALLBACK_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
)
_RESOLVED_CJK_FONT: str | None = None
_CJK_FONT_PROBED = False


def _probe_cjk_font_path() -> str | None:
    global _RESOLVED_CJK_FONT, _CJK_FONT_PROBED
    if _CJK_FONT_PROBED:
        return _RESOLVED_CJK_FONT
    _CJK_FONT_PROBED = True
    for path in _CJK_FONT_CANDIDATES:
        if os.path.isfile(path):
            _RESOLVED_CJK_FONT = path
            return path
    if shutil.which("fc-match"):
        try:
            proc = subprocess.run(
                ["fc-match", "-f", "%{file}", ":lang=zh"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            found = (proc.stdout or "").strip()
            if found and os.path.isfile(found) and "dejavu" not in found.lower():
                _RESOLVED_CJK_FONT = found
                return found
        except Exception:
            pass
    return None


def has_cjk_font() -> bool:
    return _probe_cjk_font_path() is not None


def _load_font(size: int, *, require_cjk: bool = False) -> Any:
    from PIL import ImageFont

    cjk_path = _probe_cjk_font_path()
    if cjk_path:
        try:
            return ImageFont.truetype(cjk_path, size=size)
        except Exception:
            pass
    if require_cjk:
        raise RuntimeError("未检测到可用中文字体（如 NotoSansCJK / wqy-microhei / msyh），已跳过卡片渲染以避免乱码。")
    for path in _LATIN_FALLBACK_CANDIDATES:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _text_width(font: Any, text: str) -> float:
    if hasattr(font, "getlength"):
        try:
            return float(font.getlength(text))
        except Exception:
            pass
    if hasattr(font, "getbbox"):
        try:
            box = font.getbbox(text)
            return float(max(0, box[2] - box[0]))
        except Exception:
            pass
    return float(len(text) * 14)


def _truncate_px(text: str, font: Any, max_width: float) -> str:
    clean = str(text or "").strip()
    if not clean or _text_width(font, clean) <= max_width:
        return clean
    ellipsis = "…"
    lo, hi = 1, len(clean)
    best = ellipsis
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = clean[:mid] + ellipsis
        if _text_width(font, cand) <= max_width:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def render_status_card_bytes(
    *,
    badge: str,
    title: str,
    subtitle: str,
    lines: list[str] | None = None,
    accent: str = "green",
    max_lines: int = 20,
) -> bytes:
    """Render a crisp 680px Botanical Paper PNG status card via lazy-imported Pillow."""
    from PIL import Image, ImageDraw

    accent_rgb = {"green": _GREEN, "amber": _AMBER, "blue": _BLUE}.get(accent, _GREEN)
    limit = max(1, int(max_lines))
    extra_lines = [str(line).strip() for line in (lines or []) if str(line).strip()][:limit]
    needs_cjk = bool(_CJK_RE.search(" ".join([badge, title, subtitle, *extra_lines])))
    width = 680
    height = 188 + max(0, len(extra_lines)) * 30

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    # Outer card panel with subtle hairline border
    draw.rounded_rectangle([(18, 18), (width - 18, height - 18)], radius=16, fill=_CARD, outline=_BORDER, width=2)
    # Left accent bar
    draw.rounded_rectangle([(18, 18), (28, height - 18)], radius=6, fill=accent_rgb)

    font_badge = _load_font(15, require_cjk=needs_cjk)
    font_title = _load_font(26, require_cjk=needs_cjk)
    font_sub = _load_font(19, require_cjk=needs_cjk)
    font_body = _load_font(16, require_cjk=needs_cjk)
    usable_w = float(width - 46 - 38)

    # Badge pill sized by actual pixel width
    badge_text = _truncate_px(badge, font_badge, 240.0)
    badge_w = max(84, int(_text_width(font_badge, badge_text)) + 26)
    draw.rounded_rectangle([(46, 36), (46 + badge_w, 66)], radius=12, fill=accent_rgb)
    draw.text((59, 42), badge_text, fill=(255, 255, 255), font=font_badge)

    # Brand mark top-right
    brand_w = int(_text_width(font_badge, "STEAM MONITOR"))
    draw.text((width - 38 - brand_w, 42), "STEAM MONITOR", fill=_MUTED, font=font_badge)

    # Main title & subtitle truncated strictly by pixel width
    draw.text((46, 82), _truncate_px(title, font_title, usable_w), fill=_INK, font=font_title)
    draw.text((46, 122), _truncate_px(subtitle, font_sub, usable_w), fill=_MUTED, font=font_sub)

    if extra_lines:
        draw.line([(46, 158), (width - 42, 158)], fill=_BORDER, width=1)
        y = 172
        for line in extra_lines:
            draw.text((46, y), _truncate_px(line, font_body, usable_w), fill=_INK, font=font_body)
            y += 30

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def prune_old_cards(output_dir: Path, *, max_files: int = 50, max_age_seconds: float = 86400.0) -> int:
    """Remove stale PNG status cards to prevent unbounded disk accumulation."""
    if not output_dir.is_dir():
        return 0
    now = time.time()
    files = sorted(
        (p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for idx, p in enumerate(files):
        try:
            age = now - p.stat().st_mtime
            if idx >= max_files or (max_age_seconds > 0 and age > max_age_seconds and idx >= 5):
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def render_status_card_file(
    output_dir: Path,
    filename: str,
    *,
    badge: str,
    title: str,
    subtitle: str,
    lines: list[str] | None = None,
    accent: str = "green",
    max_lines: int = 20,
) -> Path:
    """Render card PNG and write it atomically inside ``output_dir``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw = render_status_card_bytes(
        badge=badge, title=title, subtitle=subtitle, lines=lines, accent=accent, max_lines=max_lines
    )
    target = output_dir / filename
    tmp_path = output_dir / f".{filename}.tmp"
    tmp_path.write_bytes(raw)
    os.replace(tmp_path, target)
    prune_old_cards(output_dir)
    return target
