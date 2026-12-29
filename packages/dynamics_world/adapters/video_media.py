"""Video & media Horizons adapter (`builtin:video_media`): videoshot/frames, subtitles, danmaku & optional STT."""

from __future__ import annotations

import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .ssrf import (
    clean_external_text,
    clean_inline_field,
    normalize_candidate_dict,
    safe_http_get,
    validate_url_sync,
)

BILI_VIDEOSHOT_URL = "https://api.bilibili.com/x/player/videoshot"
_XML_ENTITY_RE = re.compile(r"<!ENTITY\b", re.IGNORECASE)
_LOW_SIGNAL_DANMAKU_RE = re.compile(
    r"^(?:[623]+|h+|w+|？+|\?+|！+|!+|\.+|。+|…+|啊+|哈+|卧槽|牛逼|nb|awsl|草+|好家伙|确实|笑死)+$",
    re.IGNORECASE,
)


def select_watch_mode(
    *,
    duration_sec: int,
    has_subtitle: bool = False,
    has_frames: bool = False,
    has_videoshot: bool = False,
    has_transcript: bool = False,
    prefer_native_video: bool = False,
) -> str:
    """Choose bounded watch_mode based on duration and available media signals."""
    if prefer_native_video and 0 < duration_sec <= 480:
        return "native_video"
    if has_frames and has_subtitle:
        return "keyframes_subtitle"
    if has_frames:
        return "keyframes_only"
    if has_videoshot and has_subtitle:
        return "videoshot_subtitle"
    if has_videoshot:
        return "videoshot_only"
    if has_subtitle:
        return "subtitle_only"
    if has_transcript:
        return "audio_transcript"
    return "metadata_only"


def parse_danmaku_xml(xml_text: str) -> list[str]:
    """Safely extract `<d>` danmaku text items from Bilibili XML without XXE."""
    if not xml_text or _XML_ENTITY_RE.search(xml_text):
        return []
    try:
        root = ET.fromstring(xml_text.lstrip("\ufeff \t\r\n"))
    except ET.ParseError:
        return []
    return ["".join(el.itertext()).strip() for el in root.iter("d") if "".join(el.itertext()).strip()]


def filter_danmaku(comments: list[str], *, max_items: int = 15) -> list[str]:
    """Deduplicate and strip low-signal danmaku chatter."""
    seen: set[str] = set()
    kept: list[str] = []
    for raw in comments:
        line = clean_inline_field(raw, max_chars=80)
        if len(line) < 3 or _LOW_SIGNAL_DANMAKU_RE.match(line) or line in seen:
            continue
        seen.add(line)
        kept.append(line)
        if len(kept) >= max_items:
            break
    return kept


async def fetch_videoshot_meta(bvid: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """Fetch Bilibili videoshot sprite sheet metadata for lightweight visual sampling."""
    if not bvid:
        return {}
    try:
        resp = await safe_http_get(f"{BILI_VIDEOSHOT_URL}?bvid={bvid}&index=1", timeout=timeout)
        if resp.status != 200:
            return {}
        data = (json.loads(resp.text() or "{}")).get("data") or {}
        images = [f"https:{u}" if str(u).startswith("//") else str(u) for u in (data.get("image") or []) if u]
        return {"images": images[:6], "pvdata": str(data.get("pvdata") or ""), "img_x_len": int(data.get("img_x_len") or 10)}
    except Exception:
        return {}


class VideoMediaHorizonAdapter:
    """Built-in Video/Media adapter registered on `world.horizon_source`."""

    provider_id = "builtin:video_media"
    source_kind = "video_media"
    label = "视频与多媒体管线"
    description = "按时长分级的视频理解管线，支持缩略图、关键帧线索、字幕、弹幕与可选音频转写。"

    def __init__(self, *, audio_transcriber: Callable[[str, int], Awaitable[str]] | None = None) -> None:
        self.audio_transcriber = audio_transcriber

    def validate_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        items = config.get("items") if isinstance(config.get("items"), list) else []
        if not items and str(config.get("url") or "").strip():
            items = [config]
        cleaned_items: list[dict[str, Any]] = []
        for row in items[:20]:
            if not isinstance(row, Mapping):
                continue
            if not any(row.get(k) for k in ("url", "bvid", "subtitle", "subtitle_url", "danmaku", "frames", "title")):
                continue
            url = str(row.get("url") or "").strip()
            if url:
                url = validate_url_sync(url, allow_private=False, require_dns=False)
            sub_url = str(row.get("subtitle_url") or "").strip()
            if sub_url:
                sub_url = validate_url_sync(sub_url, allow_private=False, require_dns=False)
            cleaned_items.append({
                "title": clean_inline_field(row.get("title") or "视频条目", max_chars=160),
                "url": url,
                "bvid": clean_inline_field(row.get("bvid") or "", max_chars=24),
                "creator": clean_inline_field(row.get("creator") or "", max_chars=80),
                "duration": max(0, int(row.get("duration") or 0)),
                "subtitle": clean_external_text(row.get("subtitle") or "", max_chars=3000),
                "subtitle_url": sub_url,
                "danmaku": list(row.get("danmaku") or [])[:50],
                "frames": list(row.get("frames") or [])[:12],
            })
        if not cleaned_items:
            raise ValueError("请先添加至少一条有效的视频或字幕资料。")
        return {
            "items": cleaned_items,
            "prefer_native_video": bool(config.get("prefer_native_video", False)),
            "danmaku_enabled": bool(config.get("danmaku_enabled", True)),
        }

    async def poll(self, source: Mapping[str, Any], cursor: Mapping[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        cfg = self.validate_config(source.get("config") or {})
        cur = dict(cursor or {})
        out: list[dict[str, Any]] = []
        for row in cfg["items"]:
            key = hashlib.sha256(f"{row['title']}:{row['url']}".encode()).hexdigest()[:16]
            # Always keep content_ready=False so stage-2 fetch_content enriches danmaku/videoshot/watch_mode!
            out.append(normalize_candidate_dict(
                external_id=f"media:{key}", source_kind="video_media", title=row["title"],
                creator=row["creator"], summary=row["subtitle"][:240] or f"视频时长 {row['duration']}s",
                url=row["url"], published_at=time.time(), content_ready=False,
                full_text=row["subtitle"],
                meta={
                    "bvid": row["bvid"], "duration": row["duration"], "subtitle_url": row["subtitle_url"],
                    "danmaku": row["danmaku"], "frames": row["frames"],
                    "prefer_native_video": cfg["prefer_native_video"], "danmaku_enabled": cfg["danmaku_enabled"],
                },
            ))
        return {"items": out, "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

    async def fetch_content(self, source: Mapping[str, Any], candidate: Mapping[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        meta = candidate.get("meta") if isinstance(candidate.get("meta"), Mapping) else {}
        subtitle = clean_external_text(candidate.get("full_text") or "", max_chars=2800)
        if not subtitle and meta.get("subtitle_url"):
            try:
                resp = await safe_http_get(str(meta["subtitle_url"]), timeout=min(timeout, 8.0))
                if resp.status == 200:
                    subtitle = clean_external_text(resp.text(), max_chars=2800)
            except Exception:
                pass

        frames = [str(f) for f in (meta.get("frames") or []) if f]
        videoshot = await fetch_videoshot_meta(str(meta.get("bvid") or ""), timeout=min(timeout, 6.0)) if meta.get("bvid") else {}
        transcript = ""
        if not subtitle and self.audio_transcriber is not None and candidate.get("url"):
            try:
                transcript = clean_external_text(await self.audio_transcriber(str(candidate["url"]), int(meta.get("duration") or 0)), max_chars=2500)
            except Exception:
                transcript = ""

        danmaku = filter_danmaku([str(x) for x in (meta.get("danmaku") or [])], max_items=15) if meta.get("danmaku_enabled", True) else []
        watch_mode = select_watch_mode(
            duration_sec=int(meta.get("duration") or 0),
            has_subtitle=bool(subtitle),
            has_frames=bool(frames),
            has_videoshot=bool(videoshot.get("images")),
            has_transcript=bool(transcript),
            prefer_native_video=bool(meta.get("prefer_native_video")),
        )
        sections = [f"标题：{candidate.get('title', '')}"]
        if subtitle:
            sections.append(f"字幕/内容：\n{subtitle}")
        elif transcript:
            sections.append(f"音频转写：\n{transcript}")
        if frames:
            sections.append(f"关键帧数：{len(frames)}")
        elif videoshot.get("images"):
            sections.append(f"视频缩略图雪碧图：{len(videoshot['images'])} 张")
        if danmaku:
            sections.append("精选弹幕：\n" + " | ".join(danmaku))
        return {
            "full_text": "\n\n".join(sections)[:4000],
            "content_origin": f"video_{watch_mode}",
            "watch_mode": watch_mode,
            "media_bundle": {"frames": frames, "videoshot": videoshot, "danmaku_count": len(danmaku)},
        }

    async def __call__(self, action: str = "poll", **kwargs: Any) -> dict[str, Any]:
        if action == "fetch":
            return await self.fetch_content(kwargs.get("source", {}), kwargs.get("candidate", {}), timeout=float(kwargs.get("timeout", 15.0)))
        return await self.poll(kwargs.get("source", {}), kwargs.get("cursor"), timeout=float(kwargs.get("timeout", 15.0)))
