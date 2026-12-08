"""Read-only Bilibili Horizons adapter (`builtin:bilibili`) with WBI signing, subtitles, danmaku & lazy `bilibili_api`."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from .ssrf import (
    AdapterRateLimitError,
    clean_external_text,
    clean_inline_field,
    normalize_candidate_dict,
    safe_http_get,
    sanitize_readonly_cookie,
)
from .video_media import filter_danmaku, parse_danmaku_xml, select_watch_mode

BILI_MODES = ("up", "popular", "recommend")
BILI_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
BILI_RCMD_URL = "https://api.bilibili.com/x/web-interface/index/top/feed/rcmd"
BILI_POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular"
BILI_UP_WBI_URL = "https://api.bilibili.com/x/space/wbi/arc/search"
BILI_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
BILI_PLAYER_WBI_URL = "https://api.bilibili.com/x/player/wbi/v2"
BILI_DM_XML_URL = "https://comment.bilibili.com/{cid}.xml"

_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AVID_RE = re.compile(r"(?<![0-9A-Za-z])av(\d{1,12})(?![0-9A-Za-z])", re.IGNORECASE)
_WBI_CLEAN_RE = re.compile(r"[!'()*]")
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
}


def compute_wbi_mixin_key(img_key: str, sub_key: str) -> str:
    orig = f"{img_key}{sub_key}"
    return "".join(orig[i] for i in _MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def sign_wbi_params(params: Mapping[str, Any], img_key: str, sub_key: str, *, now: int | None = None) -> dict[str, str]:
    """Sign Bilibili WBI query parameters (`wts` + `w_rid`)."""
    mixin_key = compute_wbi_mixin_key(img_key, sub_key)
    signed = {str(k): _WBI_CLEAN_RE.sub("", str(v)) for k, v in params.items()}
    signed["wts"] = str(int(time.time()) if now is None else int(now))
    ordered = sorted(signed.items())
    query = urlencode(ordered)
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


def parse_bilibili_video_ref(raw: Any) -> dict[str, Any] | None:
    """Parse a Bilibili video URL (`bilibili.com/video/BV...`, `av...`, `b23.tv/...`) or bare BV/av."""
    text = str(raw or "").strip()
    if not text:
        return None
    if url_m := re.search(r"https?://[^\s<>\"'\]）)]+", text):
        text = url_m.group(0).rstrip(".,;:!?，。；：！？")
    if "://" not in text and "/" not in text:
        if m := re.fullmatch(r"(BV[0-9A-Za-z]{10})", text):
            return {"bvid": m.group(1), "aid": None, "page": 1, "canonical_url": f"https://www.bilibili.com/video/{m.group(1)}"}
        if m := re.fullmatch(r"av(\d{1,12})", text, re.IGNORECASE):
            return {"bvid": "", "aid": int(m.group(1)), "page": 1, "canonical_url": f"https://www.bilibili.com/video/av{m.group(1)}"}
        return None
    sp = urlsplit(text)
    if sp.scheme.lower() not in {"http", "https"}:
        return None
    host = (sp.hostname or "").lower().rstrip(".")
    if host not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"}:
        return None
    p_vals = parse_qs(sp.query).get("p") or []
    page = int(p_vals[0]) if p_vals and str(p_vals[0]).isdigit() else 1
    if m := _BVID_RE.search(sp.path):
        return {"bvid": m.group(1), "aid": None, "page": max(1, page), "canonical_url": f"https://www.bilibili.com/video/{m.group(1)}"}
    if m := _AVID_RE.search(sp.path):
        return {"bvid": "", "aid": int(m.group(1)), "page": max(1, page), "canonical_url": f"https://www.bilibili.com/video/av{m.group(1)}"}
    if host == "b23.tv" and sp.path.strip("/"):
        return {"bvid": "", "aid": None, "page": max(1, page), "short_url": text, "canonical_url": text}
    return None


def _extract_raw_video_list(data: Mapping[str, Any]) -> list[Any]:
    """Handle `data.list.vlist` (UP dict), `data.list` (popular list), and `data.item` (recommend list)."""
    raw_list = data.get("list")
    if isinstance(raw_list, Mapping):
        vlist = raw_list.get("vlist")
        if isinstance(vlist, list):
            return vlist
    if isinstance(raw_list, list):
        return raw_list
    if isinstance(data.get("item"), list):
        return list(data["item"])
    return []


class BilibiliHorizonAdapter:
    """Built-in strictly read-only Bilibili adapter registered on `world.horizon_source`."""

    provider_id = "builtin:bilibili"
    source_kind = "bilibili"
    label = "B 站（只读）"
    description = "按角色隔离的只读 B 站信息源（UP 主 WBI / 热门 / 推荐），支持字幕、弹幕与写令牌剥离。"

    def __init__(self) -> None:
        self._wbi_keys: tuple[float, str, str] | None = None

    def validate_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        mode = str(config.get("mode") or "popular").strip().lower()
        if mode not in BILI_MODES:
            raise ValueError(f"不支持的 B 站模式：{mode}（可选：up / popular / recommend）")
        uid = str(config.get("uid") or config.get("mid") or "").strip()
        if mode == "up" and not uid.isdigit():
            raise ValueError("UP 主模式需要纯数字 UID")
        limit = max(1, min(int(config.get("limit", 10)), 30))
        cookie = sanitize_readonly_cookie(str(config.get("cookie") or ""), str(config.get("sessdata") or ""))
        return {
            "mode": mode, "uid": uid, "limit": limit, "cookie": cookie,
            "danmaku_enabled": bool(config.get("danmaku_enabled", True)),
        }

    async def _get_wbi_keys(self, headers: Mapping[str, str], *, timeout: float) -> tuple[str, str]:
        now = time.time()
        if self._wbi_keys and (now - self._wbi_keys[0]) < 3600:
            return self._wbi_keys[1], self._wbi_keys[2]
        try:
            resp = await safe_http_get(BILI_NAV_URL, headers=headers, timeout=min(timeout, 8.0))
            if resp.status == 200:
                wbi = ((json.loads(resp.text() or "{}")).get("data") or {}).get("wbi_img") or {}
                img_key = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".", 1)[0]
                sub_key = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".", 1)[0]
                if img_key and sub_key:
                    self._wbi_keys = (now, img_key, sub_key)
                    return img_key, sub_key
        except Exception:
            pass
        return "", ""

    async def poll(self, source: Mapping[str, Any], cursor: Mapping[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        cfg = self.validate_config(source.get("config") or {})
        cur = dict(cursor or {})
        headers = dict(_HEADERS)
        if cfg["cookie"]:
            headers["Cookie"] = cfg["cookie"]
        if cfg["mode"] == "recommend":
            url = f"{BILI_RCMD_URL}?ps={cfg['limit']}"
        elif cfg["mode"] == "popular":
            url = f"{BILI_POPULAR_URL}?ps={cfg['limit']}&pn=1"
        else:
            params: dict[str, Any] = {"mid": cfg["uid"], "ps": cfg["limit"], "pn": 1}
            img_k, sub_k = await self._get_wbi_keys(headers, timeout=timeout)
            if img_k and sub_k:
                params = sign_wbi_params(params, img_k, sub_k)
            url = f"{BILI_UP_WBI_URL}?{urlencode(params)}"

        try:
            resp = await safe_http_get(url, headers=headers, timeout=timeout)
        except AdapterRateLimitError as exc:
            return {"items": [], "next_cursor": cur, "cooldown_until": time.time() + exc.retry_after, "status": "rate_limited"}
        if resp.status >= 400:
            return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": f"error:http_{resp.status}"}

        payload = json.loads(resp.text() or "{}")
        code = int(payload.get("code", -1))
        if code in {-412, -352, -509, -799}:
            return {"items": [], "next_cursor": cur, "cooldown_until": time.time() + 1800.0, "status": "risk_control_backoff"}
        if code != 0:
            return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": f"error:bili_{code}"}

        raw_list = _extract_raw_video_list(payload.get("data") or {})
        items: list[dict[str, Any]] = []
        for entry in raw_list[: cfg["limit"]]:
            if not isinstance(entry, Mapping):
                continue
            bvid = str(entry.get("bvid") or "").strip()
            aid = entry.get("aid") or entry.get("id")
            ext_key = bvid or f"av{aid}"
            owner = entry.get("owner") if isinstance(entry.get("owner"), Mapping) else {}
            creator = str(owner.get("name") or entry.get("author") or "")
            items.append(normalize_candidate_dict(
                external_id=f"bili:{ext_key}", source_kind="bilibili",
                title=str(entry.get("title") or ext_key), creator=creator,
                summary=str(entry.get("desc") or entry.get("description") or entry.get("rcmd_reason") or ""),
                url=f"https://www.bilibili.com/video/{ext_key}",
                published_at=float(entry.get("pubdate") or entry.get("created") or time.time()),
                content_ready=False,
                meta={"bvid": bvid, "aid": aid, "duration": int(entry.get("duration") or 0) if str(entry.get("duration") or "").isdigit() else 0},
            ))
        cur["last_polled_at"] = time.time()
        return {"items": items, "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

    async def _fetch_subtitle_text(self, bvid: str, cid: int, headers: Mapping[str, str], timeout: float) -> str:
        if not cid:
            return ""
        try:
            params: dict[str, Any] = {"bvid": bvid, "cid": cid}
            img_k, sub_k = await self._get_wbi_keys(headers, timeout=min(timeout, 4.0))
            if img_k and sub_k:
                params = sign_wbi_params(params, img_k, sub_k)
            resp = await safe_http_get(f"{BILI_PLAYER_WBI_URL}?{urlencode(params)}", headers=headers, timeout=min(timeout, 4.0))
            if resp.status != 200:
                return ""
            subs = (((json.loads(resp.text() or "{}")).get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            sub_url = next((str(s.get("subtitle_url") or "") for s in subs if isinstance(s, Mapping) and s.get("subtitle_url")), "")
            if not sub_url:
                return ""
            if sub_url.startswith("//"):
                sub_url = "https:" + sub_url
            sub_resp = await safe_http_get(sub_url, headers=headers, timeout=min(timeout, 4.0))
            if sub_resp.status != 200:
                return ""
            body = (json.loads(sub_resp.text() or "{}")).get("body") or []
            lines = [clean_inline_field(row.get("content") or "", max_chars=120) for row in body[:80] if isinstance(row, Mapping)]
            return "\n".join(line for line in lines if line)[:2200]
        except Exception:
            return ""

    async def _fetch_danmaku(self, cid: int, headers: Mapping[str, str], timeout: float) -> list[str]:
        if not cid:
            return []
        try:
            resp = await safe_http_get(BILI_DM_XML_URL.format(cid=cid), headers=headers, timeout=min(timeout, 4.0))
            if resp.status == 200 and resp.body:
                return filter_danmaku(parse_danmaku_xml(resp.text()), max_items=15)
        except Exception:
            pass
        return []

    async def fetch_content(self, source: Mapping[str, Any], candidate: Mapping[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        meta = candidate.get("meta") if isinstance(candidate.get("meta"), Mapping) else {}
        ref = parse_bilibili_video_ref(meta.get("bvid") or candidate.get("url") or "")
        cfg = source.get("config") if isinstance(source.get("config"), Mapping) else {}
        headers = dict(_HEADERS)
        cookie = sanitize_readonly_cookie(str(cfg.get("cookie") or ""))
        if cookie:
            headers["Cookie"] = cookie
        if ref and not (ref.get("bvid") or ref.get("aid")) and ref.get("short_url"):
            try:
                short_resp = await safe_http_get(str(ref["short_url"]), headers=headers, timeout=min(timeout, 6.0))
                resolved = parse_bilibili_video_ref(short_resp.url or "")
                if not resolved or not (resolved.get("bvid") or resolved.get("aid")):
                    body_txt = short_resp.text() or ""
                    if mb := _BVID_RE.search(body_txt):
                        resolved = {"bvid": mb.group(1), "aid": None, "page": 1}
                    elif ma := _AVID_RE.search(body_txt):
                        resolved = {"bvid": "", "aid": int(ma.group(1)), "page": 1}
                if resolved and (resolved.get("bvid") or resolved.get("aid")):
                    ref = resolved
            except Exception:
                pass

        if ref and (ref.get("bvid") or ref.get("aid")):
            q = f"bvid={ref['bvid']}" if ref.get("bvid") else f"aid={ref['aid']}"
            resp = await safe_http_get(f"{BILI_VIEW_URL}?{q}", headers=headers, timeout=min(timeout, 4.0))
            if resp.status == 200:
                info = (json.loads(resp.text() or "{}")).get("data") or {}
                cid = int(info.get("cid") or 0)
                bvid = str(info.get("bvid") or ref.get("bvid") or "")
                subtitle = await self._fetch_subtitle_text(bvid, cid, headers, timeout) if cid else ""
                danmaku = await self._fetch_danmaku(cid, headers, timeout) if (cid and cfg.get("danmaku_enabled", True)) else []
                watch_mode = select_watch_mode(duration_sec=int(info.get("duration") or 0), has_subtitle=bool(subtitle))
                parts = [
                    f"标题：{clean_inline_field(info.get('title') or candidate.get('title') or '')}",
                    f"UP主：{clean_inline_field((info.get('owner') or {}).get('name') or candidate.get('creator') or '')}",
                    f"简介：{clean_external_text(info.get('desc') or candidate.get('summary') or '', max_chars=1200)}",
                ]
                if subtitle:
                    parts.append(f"字幕摘录：\n{subtitle}")
                if danmaku:
                    parts.append("精选弹幕：\n" + " | ".join(danmaku))
                return {"full_text": "\n\n".join(parts)[:4000], "content_origin": f"bilibili_{watch_mode}", "watch_mode": watch_mode}
        return {
            "full_text": clean_external_text(f"{candidate.get('title', '')}\n{candidate.get('summary', '')}", max_chars=2000),
            "content_origin": "bilibili_metadata_only",
            "watch_mode": "metadata_only",
        }

    async def __call__(self, action: str = "poll", **kwargs: Any) -> dict[str, Any]:
        if action == "fetch":
            return await self.fetch_content(kwargs.get("source", {}), kwargs.get("candidate", {}), timeout=float(kwargs.get("timeout", 15.0)))
        return await self.poll(kwargs.get("source", {}), kwargs.get("cursor"), timeout=float(kwargs.get("timeout", 15.0)))
