"""RSS 2.0, Atom 1.0, and JSON Feed 1.1 Horizons adapter (`builtin:rss`)."""

from __future__ import annotations

import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin

from .ssrf import (
    AdapterRateLimitError,
    clean_external_text,
    clean_inline_field,
    normalize_candidate_dict,
    safe_http_get,
    validate_url_sync,
)

_XML_ENTITY_RE = re.compile(r"<!ENTITY\b", re.IGNORECASE)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.rsplit(":", 1)[-1].lower()


def _parse_ts(raw: Any) -> float:
    s = str(raw or "").strip()
    if not s:
        return time.time()
    try:
        dt = parsedate_to_datetime(s)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return time.time()


class RSSHorizonAdapter:
    """Built-in RSS / Atom / JSON Feed adapter registered on `world.horizon_source`."""

    provider_id = "builtin:rss"
    source_kind = "rss"
    label = "RSS / Atom / JSON 订阅"
    description = "按角色隔离的 RSS 2.0、Atom 1.0 与 JSON Feed 1.1 订阅拉取，支持 ETag 304 缓存。"

    def validate_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        raw_url = str(config.get("url") or config.get("feed_url") or "").strip()
        if not raw_url:
            raise ValueError("请填写订阅源 URL")
        clean_url = validate_url_sync(raw_url, allow_private=False, require_dns=False)
        limit = max(1, min(int(config.get("limit", 15)), 50))
        return {"url": clean_url, "limit": limit, "fetch_full_article": bool(config.get("fetch_full_article", True))}

    async def poll(self, source: Mapping[str, Any], cursor: Mapping[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        cfg = self.validate_config(source.get("config") or {})
        cur = dict(cursor or {})
        headers: dict[str, str] = {}
        if cur.get("etag"):
            headers["If-None-Match"] = str(cur["etag"])
        if cur.get("last_modified"):
            headers["If-Modified-Since"] = str(cur["last_modified"])
        try:
            resp = await safe_http_get(cfg["url"], headers=headers, timeout=timeout)
        except AdapterRateLimitError as exc:
            return {"items": [], "next_cursor": cur, "cooldown_until": time.time() + exc.retry_after, "status": "rate_limited"}

        if resp.status == 304:
            return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": "not_modified"}
        if resp.status >= 400:
            return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": f"error:http_{resp.status}"}

        next_cursor = dict(cur)
        if etag := resp.header("etag"):
            next_cursor["etag"] = etag
        if lm := resp.header("last-modified"):
            next_cursor["last_modified"] = lm

        body_text = resp.text().lstrip("\ufeff \t\r\n")
        items = self._parse_json_feed(body_text, cfg["url"]) if body_text.startswith("{") else self._parse_xml_feed(body_text, cfg["url"])
        return {"items": items[: cfg["limit"]], "next_cursor": next_cursor, "cooldown_until": 0.0, "status": "ok"}

    async def fetch_content(self, source: Mapping[str, Any], candidate: Mapping[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        cfg = source.get("config") if isinstance(source.get("config"), Mapping) else {}
        fetch_full = bool(cfg.get("fetch_full_article", True))
        if candidate.get("full_text") and (candidate.get("content_ready") or not fetch_full):
            return {"full_text": clean_external_text(candidate["full_text"], max_chars=4000), "content_origin": "rss"}
        url = str(candidate.get("url") or "").strip()
        if not url:
            return {"full_text": clean_external_text(candidate.get("full_text") or candidate.get("summary") or "", max_chars=2000), "content_origin": "rss_summary"}
        resp = await safe_http_get(url, timeout=timeout)
        text = clean_external_text(resp.text(), max_chars=4000, strip_tags=True)
        return {"full_text": text or str(candidate.get("full_text") or candidate.get("summary") or ""), "content_origin": "rss_article"}

    async def __call__(self, action: str = "poll", **kwargs: Any) -> dict[str, Any]:
        if action == "fetch":
            return await self.fetch_content(kwargs.get("source", {}), kwargs.get("candidate", {}), timeout=float(kwargs.get("timeout", 15.0)))
        return await self.poll(kwargs.get("source", {}), kwargs.get("cursor"), timeout=float(kwargs.get("timeout", 15.0)))

    def _parse_json_feed(self, raw_text: str, base_url: str) -> list[dict[str, Any]]:
        data = json.loads(raw_text)
        feed_title = clean_inline_field(data.get("title") or "JSON Feed", max_chars=80)
        out: list[dict[str, Any]] = []
        for entry in data.get("items") or []:
            if not isinstance(entry, Mapping):
                continue
            body = clean_external_text(entry.get("content_text") or entry.get("content_html") or "", max_chars=4000)
            summary = clean_inline_field(entry.get("summary") or body, max_chars=300)
            title = clean_inline_field(entry.get("title") or summary, max_chars=160)
            item_url = urljoin(base_url, str(entry.get("url") or "")) if entry.get("url") else ""
            ext_id = str(entry.get("id") or item_url or hashlib.sha256(title.encode()).hexdigest()[:16])
            out.append(normalize_candidate_dict(
                external_id=f"rss:{ext_id}", source_kind="rss", title=title, creator=feed_title,
                summary=summary, url=item_url, published_at=_parse_ts(entry.get("date_published")),
                content_ready=len(body) >= 120, full_text=body, meta={"feed_format": "jsonfeed"},
            ))
        return out

    def _parse_xml_feed(self, xml_text: str, base_url: str) -> list[dict[str, Any]]:
        if _XML_ENTITY_RE.search(xml_text):
            raise ValueError("拒绝包含 XML ENTITY 声明的不可信订阅文档")
        root = ET.fromstring(xml_text)
        root_tag = _local_tag(root.tag)
        out: list[dict[str, Any]] = []
        if root_tag == "feed":
            nodes = [c for c in root if _local_tag(c.tag) == "entry"]
        else:
            channel = next((c for c in root if _local_tag(c.tag) == "channel"), root)
            nodes = [c for c in channel if _local_tag(c.tag) == "item"]
        for node in nodes:
            title, link, summary, body, creator, pub, guid = "", "", "", "", "", "", ""
            for ch in node:
                t = _local_tag(ch.tag)
                txt = "".join(ch.itertext()).strip()
                if t == "title" and not title:
                    title = txt
                elif t == "link" and not link:
                    link = ch.attrib.get("href") or txt
                elif t in {"description", "summary"} and not summary:
                    summary = txt
                elif t in {"encoded", "content"} and not body:
                    body = txt
                elif t in {"author", "creator"} and not creator:
                    creator = txt
                elif t in {"pubdate", "published", "updated"} and not pub:
                    pub = txt
                elif t in {"guid", "id"} and not guid:
                    guid = txt
            item_url = urljoin(base_url, link) if link else ""
            clean_body = clean_external_text(body or summary, max_chars=4000)
            clean_sum = clean_inline_field(summary or clean_body, max_chars=300)
            ext_id = guid or item_url or hashlib.sha256(f"{title}:{clean_sum}".encode()).hexdigest()[:16]
            out.append(normalize_candidate_dict(
                external_id=f"rss:{ext_id}", source_kind="rss", title=title or "订阅条目",
                creator=creator, summary=clean_sum, url=item_url, published_at=_parse_ts(pub),
                content_ready=len(clean_body) >= 120, full_text=clean_body, meta={"feed_format": root_tag},
            ))
        return out
