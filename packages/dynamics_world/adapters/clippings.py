"""Manual clippings & single-article HTML extraction Horizons adapter (`builtin:clippings`)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import Any

from .ssrf import (
    clean_external_text,
    clean_inline_field,
    normalize_candidate_dict,
    safe_http_get,
    validate_url_sync,
)

_IGNORE_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "iframe"})
_BLOCK_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre", "div", "article", "section"})


class _ArticleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[tuple[str, bool]] = []
        self._in_title = False
        self.title_parts: list[str] = []
        self.article_chunks: list[str] = []
        self.body_chunks: list[str] = []

    def _ignored(self) -> bool:
        return any(ign for _, ign in self._stack)

    def _in_article(self) -> bool:
        return any(t in {"article", "main"} and not ign for t, ign in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = True
        self._stack.append((low, self._ignored() or low in _IGNORE_TAGS))
        if not self._ignored() and low in _BLOCK_TAGS:
            (self.article_chunks if self._in_article() else self.body_chunks).append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = False
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == low:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if not self._ignored() and data.strip():
            (self.article_chunks if self._in_article() else self.body_chunks).append(data)


def extract_article_from_html(html_text: str, *, max_chars: int = 4000) -> dict[str, str]:
    parser = _ArticleParser()
    parser.feed(str(html_text or ""))
    title = clean_inline_field("".join(parser.title_parts), max_chars=160)
    article_text = "".join(parser.article_chunks).strip()
    body_text = "".join(parser.body_chunks).strip()
    raw_prose = (
        article_text
        if (len(article_text) >= 80 or (article_text and len(article_text) >= len(body_text)))
        else body_text
    )
    text = clean_external_text(raw_prose, max_chars=max_chars, strip_tags=False)
    return {"title": title or "网页剪报", "text": text}


class ClippingsHorizonAdapter:
    """Built-in manual clippings & article URL adapter registered on `world.horizon_source`."""

    provider_id = "builtin:clippings"
    source_kind = "clippings"
    label = "剪报与网页正文"
    description = "手动文本剪报与防 SSRF 的单篇网页正文提取。"

    def validate_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        raw_urls = config.get("urls")
        url_candidates: list[str] = []
        if isinstance(raw_urls, str):
            url_candidates.extend(
                part.strip()
                for chunk in raw_urls.replace("，", ",").splitlines()
                for part in chunk.split(",")
                if part.strip()
            )
        elif isinstance(raw_urls, (list, tuple, set)):
            url_candidates.extend(str(u).strip() for u in raw_urls if str(u or "").strip())
        single_url = str(config.get("url") or "").strip()
        if single_url and single_url not in url_candidates:
            url_candidates.append(single_url)
        urls = [
            validate_url_sync(u, allow_private=False, require_dns=False)
            for u in url_candidates
        ]
        return {"urls": urls[:20], "notes": clean_external_text(config.get("notes") or "", max_chars=2000)}

    def build_clipping(self, *, title: str, text: str, creator: str = "剪报", url: str = "") -> dict[str, Any]:
        clean_url = validate_url_sync(url, allow_private=False, require_dns=False) if url.strip() else ""
        body = clean_external_text(text, max_chars=4000)
        ext_id = f"clip:{hashlib.sha256(f'{title}:{body[:200]}'.encode()).hexdigest()[:16]}"
        return normalize_candidate_dict(
            external_id=ext_id, source_kind="clippings", title=title or "手动剪报",
            creator=creator, summary=body[:240], url=clean_url, published_at=time.time(),
            content_ready=bool(body), full_text=body,
        )

    async def poll(self, source: Mapping[str, Any], cursor: Mapping[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        cfg = self.validate_config(source.get("config") or {})
        cur = dict(cursor or {})
        seen = set(cur.get("seen_urls") or [])
        items: list[dict[str, Any]] = []
        for url in cfg["urls"]:
            if url in seen:
                continue
            resp = await safe_http_get(url, timeout=timeout)
            if resp.status >= 400:
                continue
            art = extract_article_from_html(resp.text())
            items.append(normalize_candidate_dict(
                external_id=f"clip:{hashlib.sha256(url.encode()).hexdigest()[:16]}",
                source_kind="clippings", title=art["title"], creator="网页剪报",
                summary=art["text"][:240], url=url, published_at=time.time(),
                content_ready=bool(art["text"]), full_text=art["text"],
            ))
            seen.add(url)
        cur["seen_urls"] = list(seen)[-100:]
        return {"items": items, "next_cursor": cur, "cooldown_until": 0.0, "status": "ok"}

    async def fetch_content(self, source: Mapping[str, Any], candidate: Mapping[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        if candidate.get("full_text"):
            return {"full_text": clean_external_text(candidate["full_text"], max_chars=4000), "content_origin": "clipping_text"}
        url = str(candidate.get("url") or "").strip()
        if not url:
            return {"full_text": clean_external_text(candidate.get("summary") or "", max_chars=2000), "content_origin": "clipping_summary"}
        resp = await safe_http_get(url, timeout=timeout)
        art = extract_article_from_html(resp.text())
        return {"full_text": art["text"], "content_origin": "clipping_article"}

    async def __call__(self, action: str = "poll", **kwargs: Any) -> dict[str, Any]:
        if action == "fetch":
            return await self.fetch_content(kwargs.get("source", {}), kwargs.get("candidate", {}), timeout=float(kwargs.get("timeout", 15.0)))
        return await self.poll(kwargs.get("source", {}), kwargs.get("cursor"), timeout=float(kwargs.get("timeout", 15.0)))
