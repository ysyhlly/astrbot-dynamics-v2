"""MediaWiki HTML-to-Markdown cleaner preserving Infoboxes, stat tables, and section structure."""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, NavigableString, Tag

from .duckov import prepare_duckov_html

_WS_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_REF_RE = re.compile(r"\[\d+\]|\[编辑\]|\[edit\]|\[注 \d+\]", re.IGNORECASE)

_REMOVE_SELECTORS: tuple[str, ...] = (
    "script",
    "style",
    "noscript",
    "link",
    "meta",
    ".mw-editsection",
    ".mw-empty-elt",
    ".toc",
    "#toc",
    ".navbox",
    ".vertical-navbox",
    ".navbox-styles",
    ".metadata",
    ".mbox-small",
    ".ambox",
    ".ombox",
    ".tmbox",
    ".hatnote",
    ".shortdescription",
    ".magnify",
    ".gallery",
    ".mw-jump-link",
    ".printfooter",
    ".catlinks",
    ".noprint",
    ".reference",
    ".reflist",
    ".mw-references-wrap",
    ".references",
    ".audio-button",
    ".spoiler-notice",
)


def _norm_inline(text: str) -> str:
    cleaned = _REF_RE.sub("", str(text or ""))
    return _WS_RE.sub(" ", cleaned).strip()


def _cell_text(cell: Tag) -> str:
    parts: list[str] = []
    for elem in cell.descendants:
        if isinstance(elem, NavigableString):
            txt = str(elem)
            if txt.strip():
                parts.append(txt.strip())
        elif isinstance(elem, Tag) and elem.name == "br":
            parts.append(" / ")
    joined = _norm_inline(" ".join(parts))
    return joined.replace("|", "\\|").replace(" / / ", " / ").strip(" /")


def _table_to_markdown(table: Tag, *, max_rows: int = 40, max_cols: int = 12) -> str:
    rows_md: list[list[str]] = []
    for tr in table.find_all("tr"):
        # Skip nested sub-table rows directly owned by inner tables
        if tr.find_parent("table") is not table:
            continue
        cells = [c for c in tr.find_all(["th", "td"], recursive=False)]
        if not cells:
            continue
        row = [_cell_text(c) for c in cells[:max_cols]]
        if not any(row):
            continue
        rows_md.append(row)
        if len(rows_md) >= max_rows:
            break

    if not rows_md:
        return ""

    # Normalize column count (ignore single-cell banner rows at top if followed by wider rows)
    title_banner = ""
    if len(rows_md) >= 2 and len(rows_md[0]) == 1 and max(len(r) for r in rows_md[1:]) >= 2:
        title_banner = f"**{rows_md[0][0]}**\n"
        rows_md = rows_md[1:]

    col_count = max(len(r) for r in rows_md)
    col_count = max(1, min(col_count, max_cols))
    padded = [r[:col_count] + [""] * max(0, col_count - len(r)) for r in rows_md]

    # Single-column table -> simple bullet list
    if col_count == 1:
        lines = [f"- {r[0]}" for r in padded if r[0]]
        return (title_banner + "\n".join(lines)).strip()

    header = padded[0]
    body = padded[1:] if len(padded) > 1 else []
    # For 2-column key-value infoboxes where first row is data, add synthetic header
    classes = " ".join(table.get("class") or []).lower()
    if col_count == 2 and ("infobox" in classes or "wikitable" not in classes) and body:
        header = ["属性", "数值"]
        body = padded

    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for r in body:
        lines.append("| " + " | ".join(r) + " |")
    return (title_banner + "\n".join(lines)).strip()


def _portable_infobox_to_markdown(aside: Tag) -> str:
    lines: list[str] = []
    title_el = aside.find(class_=re.compile(r"pi-title"))
    if title_el:
        t = _norm_inline(title_el.get_text(" ", strip=True))
        if t:
            lines.append(f"**{t}**")
    rows: list[tuple[str, str]] = []
    for item in aside.find_all(class_=re.compile(r"pi-data")):
        label_el = item.find(class_=re.compile(r"pi-data-label"))
        val_el = item.find(class_=re.compile(r"pi-data-value"))
        if not val_el:
            continue
        k = _norm_inline(label_el.get_text(" ", strip=True)) if label_el else ""
        v = _cell_text(val_el)
        if v:
            rows.append((k or "信息", v))
    if rows:
        lines.append("| 属性 | 数值 |")
        lines.append("| --- | --- |")
        for k, v in rows[:30]:
            lines.append(f"| {k.replace('|', '/')} | {v} |")
    return "\n".join(lines).strip()


def _list_to_markdown(lst: Tag, depth: int = 0) -> str:
    lines: list[str] = []
    indent = "  " * min(depth, 3)
    for idx, li in enumerate(lst.find_all("li", recursive=False), start=1):
        nested_lists = [c for c in li.find_all(["ul", "ol"], recursive=False)]
        parts: list[str] = []
        for child in li.children:
            if isinstance(child, Tag) and child.name in ("ul", "ol"):
                continue
            txt = child.get_text(" ", strip=True) if isinstance(child, Tag) else str(child)
            if txt.strip():
                parts.append(txt.strip())
        line_txt = _norm_inline(" ".join(parts))
        bullet = f"{idx}." if lst.name == "ol" else "-"
        if line_txt:
            lines.append(f"{indent}{bullet} {line_txt}")
        for nl in nested_lists:
            sub = _list_to_markdown(nl, depth + 1)
            if sub:
                lines.append(sub)
    return "\n".join(lines)


def _walk_blocks(container: Tag, out: list[str], seen_tables: set[int]) -> None:
    for child in container.children:
        if isinstance(child, NavigableString):
            continue
        if not isinstance(child, Tag):
            continue
        name = child.name.lower()
        classes = " ".join(child.get("class") or []).lower()

        if name == "aside" and "portable-infobox" in classes:
            md = _portable_infobox_to_markdown(child)
            if md:
                out.append(md)
            continue

        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = min(6, max(2, int(name[1])))
            heading = _norm_inline(child.get_text(" ", strip=True))
            if heading:
                out.append(f"{'#' * level} {heading}")
            continue

        if name == "p":
            txt = _norm_inline(child.get_text(" ", strip=True))
            if txt:
                out.append(txt)
            continue

        if name in ("ul", "ol"):
            md = _list_to_markdown(child)
            if md:
                out.append(md)
            continue

        if name == "dl":
            dl_lines: list[str] = []
            for sub in child.find_all(["dt", "dd"], recursive=False):
                txt = _norm_inline(sub.get_text(" ", strip=True))
                if not txt:
                    continue
                dl_lines.append(f"**{txt}**" if sub.name == "dt" else f"- {txt}")
            if dl_lines:
                out.append("\n".join(dl_lines))
            continue

        if name == "table":
            tid = id(child)
            if tid in seen_tables:
                continue
            seen_tables.add(tid)
            md = _table_to_markdown(child)
            if md:
                out.append(md)
            continue

        if name == "blockquote":
            txt = _norm_inline(child.get_text(" ", strip=True))
            if txt:
                out.append(f"> {txt}")
            continue

        if name == "pre":
            code = child.get_text("\n", strip=True)
            if code:
                out.append(f"```\n{code[:1000]}\n```")
            continue

        # Recurse into wrapper divs/sections/articles
        if name in ("div", "section", "article", "main", "figure", "span"):
            if "mw-heading" in classes:
                h_tag = child.find(["h1", "h2", "h3", "h4", "h5", "h6"])
                if h_tag:
                    level = min(6, max(2, int(h_tag.name[1])))
                    heading = _norm_inline(h_tag.get_text(" ", strip=True))
                    if heading:
                        out.append(f"{'#' * level} {heading}")
                    continue
            _walk_blocks(child, out, seen_tables)


def html_to_markdown(raw_html: str, *, max_chars: int = 6000, source_id: str = "") -> tuple[str, bool]:
    """Convert MediaWiki HTML to clean Markdown and truncate gracefully at ``max_chars``."""
    if not raw_html or not raw_html.strip():
        return "", False

    parser = "lxml"
    try:
        soup = BeautifulSoup(raw_html, parser)
    except Exception:
        soup = BeautifulSoup(raw_html, "html.parser")

    if source_id == "duckov:bwiki":
        prepare_duckov_html(soup)

    for sel in _REMOVE_SELECTORS:
        for node in soup.select(sel):
            node.decompose()

    root = soup.select_one(".mw-parser-output") or soup.body or soup
    blocks: list[str] = []
    _walk_blocks(root, blocks, set())

    text = _MULTI_NL_RE.sub("\n\n", "\n\n".join(b for b in blocks if b.strip())).strip()
    if not text:
        fallback = _norm_inline(root.get_text("\n", strip=True))
        text = fallback

    cap = max(500, int(max_chars or 6000))
    if len(text) <= cap:
        return text, False

    cut = text[:cap]
    # Prefer cutting at paragraph or line boundary
    split_pos = max(cut.rfind("\n\n"), cut.rfind("\n"))
    if split_pos > int(cap * 0.65):
        cut = cut[:split_pos]
    cut = cut.rstrip() + "\n\n…（页面较长已截断，请查看 toc 目录并用 section 参数精读指定章节）"
    return cut, True


def clean_snippet(snippet_html: str) -> str:
    """Strip MediaWiki searchmatch HTML spans from search result snippets."""
    if not snippet_html:
        return ""
    soup = BeautifulSoup(snippet_html, "html.parser")
    return _norm_inline(soup.get_text(" ", strip=True))


def format_toc(sections: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalize MediaWiki parse `sections` list into compact TOC entries."""
    out: list[dict[str, str]] = []
    for s in sections or []:
        if not isinstance(s, dict):
            continue
        idx = str(s.get("index") or "").strip()
        line = clean_snippet(str(s.get("line") or ""))
        if not idx or not line:
            continue
        out.append({"index": idx, "level": str(s.get("toclevel") or s.get("level") or "1"), "title": line})
    return out
