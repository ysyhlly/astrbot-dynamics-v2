"""Ebooks & serials Horizons adapter (`builtin:ebook`): local `.epub`/`.txt`, Wikisource, Gutendex, OPDS."""

from __future__ import annotations

import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from .ssrf import (
    clean_external_text,
    clean_inline_field,
    normalize_candidate_dict,
    safe_http_get,
    strip_html,
    validate_url_sync,
)

EBOOK_PROVIDERS = ("local", "wikisource", "gutendex", "opds")
MAX_RAW_EBOOK_BYTES = 20 * 1024 * 1024
MAX_EPUB_MEMBERS = 1500
MAX_TOTAL_UNCOMPRESSED = 32 * 1024 * 1024
_CHAPTER_SPLIT_RE = re.compile(r"(?m)^(?:第[一二三四五六七八九十百千万0-9]+[章节回卷部]|Chapter\s+\d+).*$")
_XML_ENTITY_RE = re.compile(r"<!ENTITY\b", re.IGNORECASE)


def parse_local_ebook(filename: str, raw_bytes: bytes, *, chunk_chars: int = 2400) -> dict[str, Any]:
    """Parse local `.epub` or `.txt` into bounded chapter slices with ZIP-bomb guards."""
    if len(raw_bytes) > MAX_RAW_EBOOK_BYTES:
        raise ValueError("电子书体积超出 20MB 安全上限")
    name = str(filename or "book.txt").strip()
    title = re.sub(r"\.(?:epub|txt)$", "", name, flags=re.IGNORECASE) or "未命名书籍"

    if name.lower().endswith(".epub") or raw_bytes[:4] == b"PK\x03\x04":
        chapters = _parse_epub_bytes(raw_bytes, chunk_chars=chunk_chars)
    else:
        text = _decode_bytes(raw_bytes)
        chapters = _split_text_chapters(text, chunk_chars=chunk_chars)

    if not chapters:
        raise ValueError("电子书未提取到有效正文内容")
    return {
        "title": clean_inline_field(title, max_chars=120),
        "chapters": chapters,
        "total_chapters": len(chapters),
    }


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _split_text_chapters(text: str, *, chunk_chars: int = 2400) -> list[dict[str, str]]:
    cleaned = clean_external_text(text, max_chars=400_000, strip_tags=False)
    if not cleaned:
        return []
    matches = list(_CHAPTER_SPLIT_RE.finditer(cleaned))
    chapters: list[dict[str, str]] = []
    if len(matches) >= 2:
        for idx, m in enumerate(matches):
            start = m.start()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            heading = clean_inline_field(m.group(0), max_chars=80)
            body = cleaned[start:end].strip()[: chunk_chars * 2]
            if body:
                chapters.append({"label": heading or f"第{idx + 1}章", "text": body})
    else:
        step = max(600, int(chunk_chars))
        for i in range(0, len(cleaned), step):
            part = cleaned[i : i + step].strip()
            if part:
                chapters.append({"label": f"第{len(chapters) + 1}节", "text": part})
    return chapters[:400]


def _parse_epub_bytes(raw_bytes: bytes, *, chunk_chars: int = 2400) -> list[dict[str, str]]:
    chapters: list[dict[str, str]] = []
    total_read = 0
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_EPUB_MEMBERS:
            raise ValueError("EPUB 成员数超出安全上限")
        html_members = sorted(
            (i for i in infos if i.filename.lower().endswith((".xhtml", ".html", ".htm")) and not i.is_dir()),
            key=lambda i: i.filename,
        )
        for info in html_members:
            if info.file_size > 4 * 1024 * 1024:
                continue
            total_read += info.file_size
            if total_read > MAX_TOTAL_UNCOMPRESSED:
                break
            raw_html = zf.read(info).decode("utf-8", errors="replace")
            prose = clean_external_text(strip_html(raw_html), max_chars=chunk_chars * 2, strip_tags=False)
            if len(prose) >= 10:
                chapters.append({"label": f"第{len(chapters) + 1}章", "text": prose})
            if len(chapters) >= 400:
                break
    return chapters


class EbookHorizonAdapter:
    """Built-in Ebook & Serials adapter registered on `world.horizon_source`."""

    provider_id = "builtin:ebook"
    source_kind = "ebook"
    label = "电子书与连载书架"
    description = "本地 .epub/.txt 书架解析，并支持维基文库、古登堡与 OPDS 书目读取。"

    def validate_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        provider = str(config.get("provider") or "local").strip().lower()
        if provider not in EBOOK_PROVIDERS:
            raise ValueError(f"不支持的电子书源：{provider}")
        out: dict[str, Any] = {"provider": provider, "limit": max(1, min(int(config.get("limit", 10)), 30))}
        if provider == "opds":
            out["url"] = validate_url_sync(str(config.get("url") or config.get("opds_url") or ""), allow_private=False, require_dns=False)
        elif provider in {"wikisource", "gutendex"}:
            out["query"] = clean_inline_field(config.get("query") or "science", max_chars=80)
            out["lang"] = clean_inline_field(config.get("lang") or "zh", max_chars=12)
        return out

    async def poll(self, source: Mapping[str, Any], cursor: Mapping[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        cfg = self.validate_config(source.get("config") or {})
        cur = dict(cursor or {})
        provider = cfg["provider"]
        if provider == "local":
            return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

        if provider == "gutendex":
            url = f"https://gutendex.com/books/?search={quote(cfg['query'])}"
            resp = await safe_http_get(url, timeout=timeout)
            if resp.status >= 400:
                return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": f"error:http_{resp.status}"}
            data = json.loads(resp.text() or "{}")
            items = []
            for b in (data.get("results") or [])[: cfg["limit"]]:
                authors = ", ".join(a.get("name", "") for a in (b.get("authors") or []) if isinstance(a, Mapping))
                formats = b.get("formats") or {}
                dl = formats.get("text/plain; charset=utf-8") or formats.get("text/html") or ""
                items.append(normalize_candidate_dict(
                    external_id=f"ebook:gutendex:{b.get('id')}", source_kind="ebook",
                    title=str(b.get("title") or "Untitled"), creator=authors,
                    summary=", ".join(b.get("subjects") or [])[:200], url=str(dl),
                    meta={"provider": "gutendex", "book_id": b.get("id")},
                ))
            return {"items": items, "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

        if provider == "wikisource":
            url = f"https://{cfg['lang']}.wikisource.org/w/api.php?action=opensearch&format=json&limit={cfg['limit']}&search={quote(cfg['query'])}"
            resp = await safe_http_get(url, timeout=timeout)
            if resp.status >= 400:
                return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": f"error:http_{resp.status}"}
            arr = json.loads(resp.text() or "[]")
            titles = arr[1] if len(arr) > 1 and isinstance(arr[1], list) else []
            urls = arr[3] if len(arr) > 3 and isinstance(arr[3], list) else []
            items = [
                normalize_candidate_dict(
                    external_id=f"ebook:wiki:{hashlib.sha256(str(t).encode()).hexdigest()[:12]}",
                    source_kind="ebook", title=str(t), creator="Wikisource",
                    summary=f"Wikisource entry: {t}", url=str(urls[i]) if i < len(urls) else "",
                    meta={"provider": "wikisource"},
                )
                for i, t in enumerate(titles)
            ]
            return {"items": items, "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

        # OPDS Atom catalog
        resp = await safe_http_get(cfg["url"], timeout=timeout)
        if resp.status >= 400:
            return {"items": [], "next_cursor": cur, "cooldown_until": 0.0, "status": f"error:http_{resp.status}"}
        opds_xml = resp.text()
        if _XML_ENTITY_RE.search(opds_xml):
            raise ValueError("拒绝包含 XML ENTITY 声明的不可信 OPDS 目录")
        root = ET.fromstring(opds_xml)
        items = []
        for entry in root:
            if not entry.tag.lower().endswith("entry"):
                continue
            title = next(("".join(c.itertext()).strip() for c in entry if c.tag.lower().endswith("title")), "OPDS Book")
            summary = next(("".join(c.itertext()).strip() for c in entry if c.tag.lower().endswith("summary")), "")
            link = next((c.attrib.get("href", "") for c in entry if c.tag.lower().endswith("link") and c.attrib.get("href")), "")
            items.append(normalize_candidate_dict(
                external_id=f"ebook:opds:{hashlib.sha256(title.encode()).hexdigest()[:12]}",
                source_kind="ebook", title=title, creator="OPDS", summary=summary, url=link,
                meta={"provider": "opds"},
            ))
        return {"items": items[: cfg["limit"]], "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

    async def fetch_content(self, source: Mapping[str, Any], candidate: Mapping[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        if candidate.get("full_text"):
            return {"full_text": clean_external_text(candidate["full_text"], max_chars=4000), "content_origin": "ebook_chapter"}
        url = str(candidate.get("url") or "").strip()
        if not url:
            return {"full_text": clean_external_text(candidate.get("summary") or "", max_chars=2000), "content_origin": "ebook_summary"}
        resp = await safe_http_get(url, timeout=timeout)
        parsed = parse_local_ebook(f"{candidate.get('title', 'book')}.txt", resp.body, chunk_chars=3000)
        first = parsed["chapters"][0]
        return {
            "full_text": first["text"],
            "content_origin": "ebook_remote",
            "chapter_label": first["label"],
            "total_chapters": parsed["total_chapters"],
        }

    async def __call__(self, action: str = "poll", **kwargs: Any) -> dict[str, Any]:
        if action == "fetch":
            return await self.fetch_content(kwargs.get("source", {}), kwargs.get("candidate", {}), timeout=float(kwargs.get("timeout", 15.0)))
        return await self.poll(kwargs.get("source", {}), kwargs.get("cursor"), timeout=float(kwargs.get("timeout", 15.0)))
