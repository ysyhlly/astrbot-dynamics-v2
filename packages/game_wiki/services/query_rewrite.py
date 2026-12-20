"""Query normalization for Game Wiki search.

Game chat questions are colloquial sentences ("在终末地，萌新前期拥有一把80级武器会有多舒服"), while MediaWiki
full-text search needs short entity terms. This module derives a small ordered list of search variants:
the original query first, then alias-stripped / chunked core terms, then glossary-mapped English names.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# Punctuation and separators that never belong to a wiki entity name.
_PUNCT_RE = re.compile(r"[\s,，。.!！?？;；:：、~～·\-—_/\\|()（）\[\]【】<>《》\"'“”‘’*#@&+=%$^]+")

# Colloquial / function words used as chunk separators (never deleted inside a chunk).
_STOP_WORDS: tuple[str, ...] = (
    "请问", "帮我", "帮忙", "麻烦", "想问一下", "问一下", "有没有", "是不是", "能不能", "可不可以",
    "为什么", "怎么", "如何", "多少", "什么", "哪个", "哪里", "哪儿", "什么样", "怎么样",
    "这个", "那个", "这些", "那些", "我们", "你们", "他们", "自己", "大家",
    "前期", "后期", "中期", "现在", "目前", "今天", "明天", "昨天", "刚才", "最近",
    "感觉", "觉得", "认为", "知道", "看到", "听说", "好像", "大概", "应该", "可能", "需要", "想要", "拥有", "获得", "拿到",
    "会有", "会有多", "多舒服", "舒服", "好用", "好玩", "厉害", "强不强", "强吗", "值得", "推荐", "看看", "说说", "讲讲",
    "如果", "因为", "所以", "虽然", "但是", "然后", "还有", "或者", "一个", "一把", "一件", "一只", "一条", "一张", "一次",
    "一下", "一些", "一点", "一起", "一直", "已经", "还是", "就是", "不是", "没有", "可以",
    "有吗", "对吗", "好吗", "行吗", "是吗", "对不对", "好不好",
    "在", "里", "中", "上", "下", "的", "了", "着", "过", "是", "有", "和", "与", "或", "会", "能", "要", "就", "都", "也", "还",
    "很", "太", "更", "最", "把", "被", "给", "让", "对", "从", "到", "为", "以", "及", "等", "但", "而",
    "吗", "呢", "吧", "啊", "呀", "哦", "嘛", "哈", "捏", "啦", "喔", "诶",
)

# Entity-ish suffixes that mark a chunk as a likely wiki entry.
_ENTITY_HINT_RE = re.compile(
    r"武器|角色|干员|特工|英雄|技能|卡牌|遗物|装备|道具|材料|地图|活动|关卡|皮肤|怪物|密码|战队|选手|赛事|副本|赛季|通行证|模组|芯片|配方"
)
_MIXED_TOKEN_RE = re.compile(r"\d+[级星阶]?[\u4e00-\u9fff]{1,6}")
_LEVEL_PREFIX_RE = re.compile(r"^\d+[级星阶]?(?=[\u4e00-\u9fff]{2,})")

MIN_VARIANT_CHARS = 2
MAX_VARIANT_CHARS = 24


def _alias_regex(aliases: Iterable[str]) -> re.Pattern[str] | None:
    names = sorted({str(a).strip() for a in aliases if str(a or "").strip()}, key=len, reverse=True)
    if not names:
        return None
    return re.compile("|".join(re.escape(n) for n in names), re.IGNORECASE)


def strip_game_aliases(text: str, aliases: Iterable[str]) -> str:
    """Remove game names/aliases from ``text`` so they do not pollute the wiki search term."""
    pattern = _alias_regex(aliases)
    return pattern.sub(" ", text) if pattern else text


def _split_chunks(text: str) -> list[str]:
    """Split normalized text on separators and colloquial stop words."""
    chunks = [text]
    for word in _STOP_WORDS:
        nxt: list[str] = []
        for chunk in chunks:
            nxt.extend(chunk.split(word))
        chunks = nxt
    return [c.strip() for c in chunks if c.strip()]


def _chunk_score(chunk: str) -> tuple[int, int, int]:
    return (
        1 if _ENTITY_HINT_RE.search(chunk) else 0,
        1 if _MIXED_TOKEN_RE.search(chunk) else 0,
        min(len(chunk), MAX_VARIANT_CHARS),
    )


def _glossary_variants(text: str, glossary: dict[str, str]) -> list[str]:
    if not glossary:
        return []
    low = text.lower()
    out: list[str] = []
    for zh, en in glossary.items():
        if zh and zh.lower() in low:
            out.append(str(en))
    return out


def build_query_variants(
    query: str,
    *,
    aliases: Iterable[str] = (),
    glossary: dict[str, str] | None = None,
    max_variants: int = 3,
) -> list[str]:
    """Return ordered search variants for ``query`` (original first, never empty)."""
    original = str(query or "").strip()
    if not original:
        return []
    cap = max(1, int(max_variants or 1))
    variants: list[str] = [original]

    def _add(candidate: str) -> None:
        c = str(candidate or "").strip()
        if MIN_VARIANT_CHARS <= len(c) <= MAX_VARIANT_CHARS and c.lower() not in {v.lower() for v in variants}:
            variants.append(c)

    stripped = strip_game_aliases(original, aliases)
    normalized = _PUNCT_RE.sub(" ", stripped).strip()
    chunks = _split_chunks(normalized)
    for chunk in sorted(chunks, key=_chunk_score, reverse=True):
        if len(variants) >= cap:
            break
        _add(chunk)
        # "80级武器" -> "武器": level/rank prefixes rarely appear in wiki titles.
        stripped_chunk = _LEVEL_PREFIX_RE.sub("", chunk).strip()
        if stripped_chunk and stripped_chunk != chunk:
            _add(stripped_chunk)
    # Fall back to the alias-stripped sentence only when chunking produced nothing usable
    # (a long colloquial sentence is a poor full-text query and would waste a retry slot).
    if len(variants) == 1 and normalized and len(normalized) <= 12:
        _add(normalized)
    for en in _glossary_variants(normalized or original, glossary or {}):
        if len(variants) >= cap:
            break
        _add(en)
    return variants[:cap]


__all__ = ["build_query_variants", "strip_game_aliases"]