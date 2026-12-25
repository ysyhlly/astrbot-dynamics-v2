"""Use the same section selection rules for MediaWiki directories and cached articles."""

from __future__ import annotations

import re
from typing import Any

Toc = list[dict[str, str]]


def missing_section(title: str, section: str, toc: Toc) -> dict[str, Any]:
    return {
        "ok": False, "title": title, "section": section, "toc": toc, "section_not_found": True,
        "error": f"页面「{title}」未找到章节「{section}」。",
    }


def match_section(title: str, section: str, toc: Toc) -> tuple[dict[str, str], dict[str, Any]]:
    """Prefer an exact heading anywhere in the TOC. Never guess between multiple matches."""
    term = section.strip().casefold()
    matches = [entry for entry in toc if term in entry["title"].strip().casefold()]
    exact = [entry for entry in matches if entry["title"].strip().casefold() == term]
    candidates = exact or matches
    if not candidates:
        return {}, missing_section(title, section, toc)
    if len(candidates) > 1:
        return {}, {
            "ok": False, "title": title, "section": section, "ambiguous_section": True,
            "error": f"页面「{title}」有多个章节匹配「{section}」，请使用目录中的章节编号。",
            "toc": toc, "candidates": candidates,
        }
    return candidates[0], {}


def cached_section(page: dict[str, Any], section: str, max_chars: int) -> dict[str, Any] | None:
    """Only slice complete Markdown when the matching heading is unambiguous."""
    markdown = page.get("content_markdown") or ""
    headings = list(re.finditer(r"^(#{2,6})[ \t]+(.+)$", markdown, re.MULTILINE))
    toc = page.get("toc") or [
        {"title": match[2].strip(), "index": str(i), "level": str(len(match[1]) - 1)}
        for i, match in enumerate(headings, start=1)
    ]
    entry, error = match_section(page.get("title", ""), section, toc)
    if error:
        # Markdown may omit headings. Let the provider confirm missing sections.
        return {**error, "cached": True} if error.get("ambiguous_section") else None
    indices = [i for i, match in enumerate(headings) if match[2].strip().casefold() == entry["title"].casefold()]
    if len(indices) != 1:
        return None
    index = indices[0]
    start = headings[index]
    end = next((m.start() for m in headings[index + 1:] if len(m[1]) <= len(start[1])), len(markdown))
    if not markdown[start.end():end].strip():
        return None
    body = markdown[start.start():end].strip()
    return {**page, "section": section, "section_title": entry["title"], "content_markdown": body[:max_chars],
            "truncated": len(body) > max_chars, "cached": True}
