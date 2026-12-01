"""Lazy-import Postcard renderer (Semaphore-guarded Playwright 3D + CJK Pillow 2D + SVG fallback + LRU cache)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

SHOT_ALIASES: dict[str, str] = {
    "全景": "garden", "花园": "garden", "garden": "garden", "wide": "garden",
    "近景": "room", "室内": "room", "房间": "room", "room": "room",
    "院门": "gate", "信箱": "gate", "gate": "gate",
    "纪念格": "keepsake", "书架": "keepsake", "keepsake": "keepsake",
    "旅途": "travel", "风景": "travel", "travel": "travel",
}

_CJK_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


def parse_shot_override(raw_text: str) -> tuple[str, str]:
    text = str(raw_text or "").strip()
    if not text:
        return "auto", ""
    parts = text.split(None, 1)
    head = parts[0].strip().lower()
    if head in SHOT_ALIASES:
        return SHOT_ALIASES[head], (parts[1].strip() if len(parts) > 1 else "")
    return "auto", text


def _load_cjk_font(size: int):
    from PIL import ImageFont

    for path in _CJK_FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


class PostcardRenderer:
    """Renders 3D cabin polaroids or 2D/SVG fallback postcards with bounded LRU cache & Semaphore(1)."""

    def __init__(
        self,
        *,
        cabin3d_dir: Path,
        cache_ttl_seconds: float = 45.0,
        max_cache_entries: int = 16,
        render_timeout: float = 20.0,
    ) -> None:
        self.cabin3d_dir = Path(cabin3d_dir)
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.max_cache_entries = max(1, int(max_cache_entries))
        self.render_timeout = max(2.0, float(render_timeout))
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None

    @property
    def bundle_path(self) -> Path:
        return self.cabin3d_dir / "cabin3d.min.js"

    def cabin3d_available(self) -> bool:
        return self.bundle_path.is_file()

    def _get_sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem, self._sem_loop = asyncio.Semaphore(1), loop
        return self._sem

    def _cache_get(self, sig: str, now: float) -> dict[str, Any] | None:
        # Prune expired entries opportunistically
        expired = [k for k, (ts, _) in self._cache.items() if (now - ts) >= self.cache_ttl_seconds]
        for k in expired:
            self._cache.pop(k, None)
        if sig in self._cache:
            self._cache.move_to_end(sig)
            return {**self._cache[sig][1], "cached": True}
        return None

    def _cache_put(self, sig: str, now: float, payload: dict[str, Any]) -> None:
        self._cache[sig] = (now, payload)
        self._cache.move_to_end(sig)
        while len(self._cache) > self.max_cache_entries:
            self._cache.popitem(last=False)

    def _signature(self, snapshot: dict[str, Any], shot: str, caption: str) -> str:
        wx = (snapshot.get("weather") or {}).get("current") or {}
        raw = f"{snapshot.get('persona_id')}|{shot}|{caption}|{snapshot.get('cabin_style')}|{wx.get('effect')}|{wx.get('is_day')}|{(snapshot.get('scene') or {}).get('revision')}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    async def render(
        self,
        snapshot: dict[str, Any],
        *,
        shot_hint: str = "",
        prefer_3d: bool = True,
    ) -> dict[str, Any]:
        shot, caption = parse_shot_override(shot_hint)
        sig = self._signature(snapshot, shot, caption)
        now = time.time()
        if hit := self._cache_get(sig, now):
            return hit

        if prefer_3d and self.cabin3d_available():
            async with self._get_sem():
                if hit := self._cache_get(sig, time.time()):
                    return hit
                png_3d = await self._try_playwright_3d(snapshot, shot)
            if png_3d is not None:
                res = {
                    "renderer": "playwright_3d",
                    "mime": "image/png",
                    "shot": shot,
                    "caption": caption,
                    "data_url": "data:image/png;base64," + base64.b64encode(png_3d).decode("ascii"),
                    "cached": False,
                }
                self._cache_put(sig, time.time(), res)
                return res

        png_2d = await asyncio.to_thread(self._try_pillow_2d, snapshot, shot, caption)
        if png_2d is not None:
            res = {
                "renderer": "pillow_2d",
                "mime": "image/png",
                "shot": shot,
                "caption": caption,
                "data_url": "data:image/png;base64," + base64.b64encode(png_2d).decode("ascii"),
                "cached": False,
            }
            self._cache_put(sig, time.time(), res)
            return res

        svg = self._render_svg_fallback(snapshot, shot, caption)
        res = {
            "renderer": "svg_fallback",
            "mime": "image/svg+xml",
            "shot": shot,
            "caption": caption,
            "data_url": "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii"),
            "cached": False,
        }
        self._cache_put(sig, time.time(), res)
        return res

    async def _try_playwright_3d(self, snapshot: dict[str, Any], shot: str) -> bytes | None:
        try:
            from playwright.async_api import async_playwright
        except Exception:
            return None

        async def _capture() -> bytes | None:
            bundle_js = await asyncio.to_thread(self.bundle_path.read_bytes)
            mod_url = "data:text/javascript;base64," + base64.b64encode(bundle_js).decode("ascii")
            wx = (snapshot.get("weather") or {}).get("current") or {}
            opts = json.dumps({
                "cabin_style": snapshot.get("cabin_style") or "cottage",
                "effect": str(wx.get("effect") or "clear"),
                "is_day": bool(wx.get("is_day", True)),
                "shot": shot,
            })
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                try:
                    page = await browser.new_page(viewport={"width": 720, "height": 460})

                    async def _block_network(route):
                        if route.request.url.startswith("data:"):
                            await route.continue_()
                        else:
                            await route.abort()

                    await page.route("**/*", _block_network)
                    await page.set_content("<!doctype html><html><body style='margin:0;background:#1b1714'><div id='stage' style='width:720px;height:460px'></div></body></html>")
                    ok = await page.evaluate(
                        """async ([url, cfgJson]) => {
                            const cfg = JSON.parse(cfgJson);
                            const mod = await import(url);
                            if (!mod || typeof mod.createCabin3D !== 'function') return false;
                            const cabin = mod.createCabin3D(document.getElementById('stage'), { reducedMotion: true });
                            cabin?.setQualityMode?.('low');
                            cabin?.setCabinStyle?.(cfg.cabin_style);
                            cabin?.setWeather?.(cfg.effect, cfg.is_day);
                            if (cfg.shot && cfg.shot !== 'auto') cabin?.focusShot?.(cfg.shot);
                            return Boolean(document.querySelector('#stage canvas'));
                        }""",
                        [mod_url, opts],
                    )
                    if not ok:
                        return None
                    return await page.locator("#stage").screenshot(timeout=12000)
                finally:
                    await browser.close()

        try:
            return await asyncio.wait_for(_capture(), timeout=self.render_timeout)
        except Exception:
            return None

    def _try_pillow_2d(self, snapshot: dict[str, Any], shot: str, caption: str) -> bytes | None:
        try:
            from PIL import Image, ImageDraw
        except Exception:
            return None
        w, h = 760, 480
        img = Image.new("RGB", (w, h), (247, 242, 232))
        draw = ImageDraw.Draw(img)
        font_lg = _load_cjk_font(20)
        font_sm = _load_cjk_font(15)
        draw.rectangle((16, 16, w - 16, h - 16), outline=(182, 166, 142), width=3)
        draw.rectangle((32, 32, w - 32, 336), fill=(230, 222, 206), outline=(168, 152, 128), width=2)
        clock = snapshot.get("clock") or {}
        wx = (snapshot.get("weather") or {}).get("current") or {}
        scene = snapshot.get("scene") or {}
        title = f"{snapshot.get('persona_id', 'Persona')} · {clock.get('location', '小屋')} ({shot})"
        meta = f"状态: {clock.get('state', 'awake')} | 天气: {wx.get('label', '晴')} {wx.get('temperature', '--')}°C | 风格: {scene.get('cabin_style', 'cottage')}"
        draw.text((48, 352), title[:64], fill=(48, 38, 28), font=font_lg)
        draw.text((48, 388), meta[:80], fill=(96, 82, 66), font=font_sm)
        if caption:
            draw.text((48, 422), caption[:70], fill=(72, 60, 48), font=font_sm)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def _render_svg_fallback(self, snapshot: dict[str, Any], shot: str, caption: str) -> str:
        clock = snapshot.get("clock") or {}
        wx = (snapshot.get("weather") or {}).get("current") or {}
        scene = snapshot.get("scene") or {}
        t1 = html.escape(f"{snapshot.get('persona_id', 'Persona')} · {clock.get('location', '小屋')} ({shot})")
        t2 = html.escape(f"{clock.get('state', 'awake')} · {wx.get('label', '晴')} · {scene.get('cabin_style', 'cottage')}")
        t3 = html.escape(caption or clock.get("summary") or "群间世界明信片")
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" width="760" height="480" viewBox="0 0 760 480">'
            '<rect width="760" height="480" fill="#f7f2e8"/>'
            '<rect x="20" y="20" width="720" height="440" rx="14" fill="#efe7d7" stroke="#b6a68e" stroke-width="3"/>'
            '<rect x="44" y="44" width="672" height="280" rx="10" fill="#2c3e35"/>'
            f'<text x="64" y="190" fill="#f4efe6" font-size="24" font-family="sans-serif">{t1}</text>'
            f'<text x="48" y="366" fill="#3a2e24" font-size="18" font-family="sans-serif">{t2}</text>'
            f'<text x="48" y="406" fill="#6b5c4d" font-size="15" font-family="sans-serif">{t3}</text>'
            "</svg>"
        )
