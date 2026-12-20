"""Structured Spire Codex API adapter for Slay the Spire 2 (Official Simplified Chinese & English)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

import httpx

from ..defaults import USER_AGENT, WikiSourceSpec, validate_public_http_url
from ..store import WikiCacheStore

_CODEX_CATEGORIES: tuple[tuple[str, str], ...] = (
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


def _clean_codex_text(raw: Any) -> str:
    txt = str(raw or "")
    txt = _ENERGY_TAG_RE.sub(r"[\1能量]", txt)
    txt = _STAR_TAG_RE.sub(r"[\1星辉]", txt)
    txt = _COLOR_TAG_RE.sub("", txt)
    return txt.strip()


def _format_entity_markdown(category: str, cat_label: str, item: dict[str, Any], en_item: dict[str, Any] | None = None) -> str:
    name = str(item.get("name") or item.get("id") or "")
    en_name = str(en_item.get("name") or "") if isinstance(en_item, dict) else ""
    header = f"## {name}" + (f" ({en_name})" if en_name and en_name != name else "")
    lines = [header, "", "| 属性 | 数值 |", "| --- | --- |", f"| 分类 | {cat_label} ({category}) |", f"| ID | `{item.get('id', '')}` |"]

    field_labels = (
        ("color", "职业/颜色"),
        ("character", "所属角色"),
        ("type", "类型"),
        ("rarity", "稀有度"),
        ("cost", "费用"),
        ("pool", "池子"),
        ("act", "章节"),
        ("starting_hp", "初始生命"),
        ("starting_gold", "初始金币"),
        ("max_energy", "最大能量"),
        ("min_hp", "最低生命"),
        ("max_hp", "最高生命"),
        ("min_hp_ascension", "进阶最低生命"),
        ("max_hp_ascension", "进阶最高生命"),
    )
    for key, label in field_labels:
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            lines.append(f"| {label} | {val} |")

    if item.get("keywords"):
        kws = ", ".join(str(k) for k in item["keywords"]) if isinstance(item["keywords"], list) else str(item["keywords"])
        lines.append(f"| 关键词 | {kws} |")

    desc = _clean_codex_text(item.get("description") or item.get("flavor") or "")
    if desc:
        lines.extend(["", "### 效果说明", desc])

    if isinstance(item.get("upgrade"), dict) and item["upgrade"]:
        upg_desc = _clean_codex_text(item["upgrade"].get("description") or "")
        upg_parts = [f"{k}: {v}" for k, v in item["upgrade"].items() if k != "description" and v is not None]
        lines.append("")
        lines.append("### 升级变化 (+)")
        if upg_desc:
            lines.append(upg_desc)
        if upg_parts:
            lines.append("- " + " / ".join(upg_parts))

    for list_key, section_title in (("starting_deck", "初始卡组"), ("starting_relics", "初始遗物"), ("moves", "怪物行动/意图"), ("options", "事件选项")):
        val = item.get(list_key)
        if isinstance(val, list) and val:
            lines.append("")
            lines.append(f"### {section_title}")
            for entry in val[:20]:
                if isinstance(entry, dict):
                    etitle = entry.get("name") or entry.get("title") or entry.get("id") or ""
                    edesc = _clean_codex_text(entry.get("description") or entry.get("text") or "")
                    lines.append(f"- **{etitle}**: {edesc}" if etitle and edesc else f"- {etitle or edesc}")
                else:
                    lines.append(f"- {_clean_codex_text(entry)}")

    if item.get("flavor") and item.get("description"):
        lines.extend(["", f"> 风格文本：{_clean_codex_text(item['flavor'])}"])

    return "\n".join(lines).strip()


class SpireCodexClient:
    """Caches and searches Slay the Spire 2 data from spire-codex.com/api (zhs + eng)."""

    def __init__(
        self,
        cache: WikiCacheStore,
        proxy_getter: Callable[[], str],
        ttl_getter: Callable[[], float],
    ) -> None:
        self.cache = cache
        self._proxy_getter = proxy_getter
        self._ttl_getter = ttl_getter
        self._client: httpx.AsyncClient | None = None
        self._client_proxy: str = ""

    @staticmethod
    async def _validate_request_url(request: httpx.Request) -> None:
        validate_public_http_url(str(request.url))

    async def _ensure_client(self) -> httpx.AsyncClient:
        proxy = str(self._proxy_getter() or "").strip()
        if self._client is not None and not self._client.is_closed and self._client_proxy == proxy:
            return self._client
        old_client, self._client = self._client, None
        if old_client is not None and not old_client.is_closed:
            try:
                await old_client.aclose()
            except Exception:
                pass
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(20.0, connect=8.0),
            "follow_redirects": True,
            "event_hooks": {"request": [self._validate_request_url]},
            "headers": {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip, deflate"},
        }
        if proxy:
            kwargs["proxy"] = proxy
        self._client = httpx.AsyncClient(**kwargs)
        self._client_proxy = proxy
        return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _fetch_category(
        self, source: WikiSourceSpec, category: str, lang: str, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        ckey = f"spire_codex:{lang}:{category}"
        if not force_refresh:
            cached, fresh = await asyncio.to_thread(self.cache.get_json, ckey)
            if fresh and isinstance(cached, list):
                return cached

        base = validate_public_http_url(source.api_url).rstrip("/")
        url = f"{base}/{category}"
        client = await self._ensure_client()
        try:
            resp = await client.get(url, params={"lang": lang})
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                await asyncio.to_thread(
                    self.cache.set_json,
                    ckey,
                    game_id="slay_the_spire_2",
                    source_id=source.source_id,
                    kind=f"codex:{category}",
                    payload=data,
                    ttl_seconds=self._ttl_getter(),
                )
                return data
        except Exception:
            stale, fresh = await asyncio.to_thread(self.cache.get_json, ckey, allow_stale=True)
            if isinstance(stale, list):
                return [dict(item, _stale=True) for item in stale if isinstance(item, dict)] if not fresh else stale
        return []

    async def _load_all_catalogs(
        self, source: WikiSourceSpec, lang: str, *, force_refresh: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        tasks = [self._fetch_category(source, cat, lang, force_refresh=force_refresh) for cat, _ in _CODEX_CATEGORIES]
        results = await asyncio.gather(*tasks)
        return {cat: items for (cat, _), items in zip(_CODEX_CATEGORIES, results, strict=False)}

    async def search(
        self, source: WikiSourceSpec, query: str, *, limit: int = 8, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        term = str(query or "").strip().lower()
        if not term:
            return []
        cap = max(1, min(int(limit or 8), 20))
        zhs_map, eng_map = await asyncio.gather(
            self._load_all_catalogs(source, "zhs", force_refresh=force_refresh),
            self._load_all_catalogs(source, "eng", force_refresh=force_refresh),
        )

        scored: list[tuple[int, dict[str, Any]]] = []
        for cat, cat_label in _CODEX_CATEGORIES:
            zhs_items = zhs_map.get(cat) or []
            eng_by_id = {str(it.get("id") or ""): it for it in (eng_map.get(cat) or []) if isinstance(it, dict)}
            for item in zhs_items:
                if not isinstance(item, dict):
                    continue
                eid = str(item.get("id") or "")
                zh_name = str(item.get("name") or "")
                en_item = eng_by_id.get(eid) or {}
                en_name = str(en_item.get("name") or "")
                zh_desc = _clean_codex_text(item.get("description") or "")
                en_desc = _clean_codex_text(en_item.get("description") or "")

                score = 0
                if term in (zh_name.lower(), en_name.lower(), eid.lower(), f"{cat}:{eid}".lower()):
                    score = 100
                elif zh_name.lower().startswith(term) or en_name.lower().startswith(term):
                    score = 80
                elif term in zh_name.lower() or term in en_name.lower() or term in eid.lower():
                    score = 60
                elif term in zh_desc.lower() or term in en_desc.lower():
                    score = 25
                if score <= 0:
                    continue

                title_token = f"{cat}:{eid}"
                display = f"{zh_name} ({en_name})" if en_name and en_name != zh_name else (zh_name or en_name or eid)
                scored.append(
                    (
                        score,
                        {
                            "title": title_token,
                            "stale": bool(item.get("_stale") or en_item.get("_stale")),
                            "display_name": display,
                            "category": cat_label,
                            "source_id": source.source_id,
                            "source_label": source.label,
                            "lang": "zh",
                            "is_esports": False,
                            "snippet": f"[{cat_label}] {zh_desc[:180]}" if zh_desc else f"[{cat_label}] {display}",
                            "url": f"{source.page_base.rstrip('/')}/{cat}/{eid.lower()}",
                        },
                    )
                )

        scored.sort(key=lambda pair: (-pair[0], pair[1]["display_name"]))
        return [entry for _, entry in scored[:cap]]

    async def get_page(
        self, source: WikiSourceSpec, title: str, *, max_chars: int = 6000, force_refresh: bool = False
    ) -> dict[str, Any]:
        raw = str(title or "").strip()
        if not raw:
            return {"ok": False, "error": "条目名称不能为空。"}

        zhs_map, eng_map = await asyncio.gather(
            self._load_all_catalogs(source, "zhs", force_refresh=force_refresh),
            self._load_all_catalogs(source, "eng", force_refresh=force_refresh),
        )
        cat_labels = dict(_CODEX_CATEGORIES)

        target_cat, target_id = "", ""
        if ":" in raw:
            c_part, id_part = raw.split(":", 1)
            if c_part.strip().lower() in cat_labels:
                target_cat, target_id = c_part.strip().lower(), id_part.strip().upper()

        found: tuple[str, dict[str, Any], dict[str, Any] | None] | None = None
        low = raw.lower()
        search_cats = [(target_cat, cat_labels[target_cat])] if target_cat else list(_CODEX_CATEGORIES)

        for cat, _ in search_cats:
            zhs_items = zhs_map.get(cat) or []
            eng_by_id = {str(it.get("id") or ""): it for it in (eng_map.get(cat) or []) if isinstance(it, dict)}
            for it in zhs_items:
                if not isinstance(it, dict):
                    continue
                eid = str(it.get("id") or "")
                en_it = eng_by_id.get(eid)
                zh_name = str(it.get("name") or "")
                en_name = str(en_it.get("name") or "") if en_it else ""
                if (target_id and eid.upper() == target_id) or low in {eid.lower(), zh_name.lower(), en_name.lower()}:
                    found = (cat, it, en_it)
                    break
            if found:
                break

        if not found:
            hits = await self.search(source, raw, limit=1, force_refresh=False)
            if hits:
                return await self.get_page(source, hits[0]["title"], max_chars=max_chars, force_refresh=False)
            return {"ok": False, "error": f"未在杀戮尖塔 2 Spire Codex 找到「{raw}」。"}

        cat, it, en_it = found
        stale = bool(it.get("_stale") or (en_it or {}).get("_stale"))
        md = _format_entity_markdown(cat, cat_labels[cat], it, en_it)
        truncated = len(md) > max_chars
        if truncated:
            md = md[:max_chars].rstrip() + "\n…"
        eid = str(it.get("id") or "")
        return {
            "ok": True,
            "source_id": source.source_id,
            "source_label": source.label,
            "lang": "zh",
            "title": str(it.get("name") or eid),
            "stale": stale,
            "cached": stale,
            "canonical_id": f"{cat}:{eid}",
            "category": cat_labels[cat],
            "url": f"{source.page_base.rstrip('/')}/{cat}/{eid.lower()}",
            "toc": [],
            "content_markdown": md,
            "truncated": truncated,
        }
