"""Bilingual Spire Codex index shared by exact lookups and ranked searches."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("cards", "卡牌"),
    ("relics", "遗物"),
    ("characters", "角色"),
    ("monsters", "怪物"),
    ("potions", "药水"),
    ("events", "事件"),
    ("powers", "能力/状态"),
    ("enchantments", "附魔"),
    ("keywords", "关键词"),
)

_COLOR_TAG_RE = re.compile(r"\[/?(?:gold|blue|green|red|purple|orange|b|i|sine|jitter|rainbow)[^\]]*\]", re.IGNORECASE)
_ENERGY_TAG_RE = re.compile(r"\[energy:(\d+)\]", re.IGNORECASE)
_STAR_TAG_RE = re.compile(r"\[star:(\d+)\]", re.IGNORECASE)


def clean_codex_text(raw: Any) -> str:
    txt = str(raw or "")
    txt = _ENERGY_TAG_RE.sub(r"[\1能量]", txt)
    txt = _STAR_TAG_RE.sub(r"[\1星辉]", txt)
    txt = _COLOR_TAG_RE.sub("", txt)
    return txt.strip()


@dataclass(frozen=True, slots=True)
class CatalogPart:
    # None means unavailable. An empty list is a successful response.
    items: list[dict[str, Any]] | None
    cached: bool = False
    stale: bool = False
    failed: bool = False

    def by_id(self) -> dict[str, dict[str, Any]]:
        return {str(item["id"]).casefold(): item for item in self.items or [] if isinstance(item, dict) and item.get("id")}


@dataclass(frozen=True, slots=True)
class Entity:
    category: str
    label: str
    item: dict[str, Any]
    english: dict[str, Any] | None
    lang: str
    cached: bool
    stale: bool

    @property
    def token(self) -> str:
        return f"{self.category}:{self.item['id']}"

    @property
    def name(self) -> str:
        return str(self.item.get("name") or self.item["id"])

    @property
    def english_name(self) -> str:
        return str((self.english or {}).get("name") or "")

    @property
    def display_name(self) -> str:
        en = self.english_name
        return f"{self.name} ({en})" if en and en != self.name else self.name

    def score(self, term: str) -> int:
        names = (self.name.casefold(), self.english_name.casefold())
        identifier = str(self.item["id"]).casefold()
        if term == self.token.casefold():
            return 110
        if term == identifier or term in names:
            return 100
        if any(name.startswith(term) for name in names):
            return 80
        if term in identifier or any(term in name for name in names):
            return 60
        if any(term in clean_codex_text(it.get("description")).casefold() for it in (self.item, self.english) if it):
            return 25
        return 0


class Catalog:
    """One request's read-only view of successful, missing and degraded categories."""

    def __init__(self, parts: dict[tuple[str, str], CatalogPart]) -> None:
        available = [part for part in parts.values() if part.items is not None]
        self.unavailable = all(part.failed for part in parts.values())
        self.cached = bool(available) and all(part.cached for part in available)
        self.stale = any(part.stale for part in available)
        failures = sum(part.failed for part in parts.values())
        self.warning = ""
        if self.unavailable:
            self.warning = "Spire Codex 图鉴源暂时不可用。"
            if available:
                self.warning += "仅能查询本地缓存。"
        elif failures:
            self.warning = f"Spire Codex 有 {failures}/{len(parts)} 个分类语言版本读取失败，结果可能不完整。"

        self.entities: dict[str, Entity] = {}
        for category, label in CATEGORIES:
            zh, en = parts[category, "zhs"], parts[category, "eng"]
            zh_items, en_items = zh.by_id(), en.by_id()
            for identifier in dict.fromkeys((*zh_items, *en_items)):
                chinese = zh_items.get(identifier)
                english = en_items.get(identifier)
                contributors = [part for part, item in ((zh, chinese), (en, english)) if item]
                entity = Entity(
                    category, label, chinese or english, english if chinese else None, "zh" if chinese else "en",
                    all(p.cached for p in contributors), any(p.stale for p in contributors),
                )
                self.entities[entity.token.casefold()] = entity

    def matches(self, query: str, limit: int) -> list[Entity]:
        term = query.strip().casefold()
        if term in self.entities:
            return [self.entities[term]]
        scored = [(score, entity) for entity in self.entities.values() if (score := entity.score(term))]
        scored.sort(key=lambda pair: (-pair[0], pair[1].display_name))
        return [entity for _, entity in scored[:limit]]
