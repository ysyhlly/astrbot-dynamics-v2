"""Live config management via SDK `ConfigSchemaManager` + curated Horizons source templates."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from chat_dynamics.sdk import ConfigSchemaManager

from ..store import WorldSQLiteStore

PKG_ROOT = Path(__file__).resolve().parent.parent
CONFIG_SCHEMA_PATH = PKG_ROOT / "config_schema.json"
LEGACY_CONF_SCHEMA_PATH = PKG_ROOT / "_conf_schema.json"

HORIZON_SOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "template_id": "bilibili_up",
        "source_kind": "bilibili",
        "provider_id": "builtin:bilibili",
        "title": "B 站 UP 主投稿",
        "description": "追踪指定 UP 主的最新投稿视频（只读 WBI 签名，支持字幕与弹幕提取）。",
        "default_name": "B站关注 UP 主",
        "default_config": {"mode": "up", "uid": "", "limit": 10, "cookie": "", "danmaku_enabled": True},
        "fields": [
            {"name": "uid", "label": "UP 主 UID", "type": "text", "required": True, "placeholder": "例如：946974", "hint": "B 站个人主页 URL 中的纯数字 UID"},
            {"name": "limit", "label": "每次拉取条数", "type": "int", "required": False, "placeholder": "10", "hint": "建议 5–20"},
            {"name": "cookie", "label": "只读 Cookie（可选）", "type": "password", "required": False, "placeholder": "SESSDATA=...", "hint": "仅用于只读访问，系统会自动剥离 bili_jct/csrf"},
        ],
    },
    {
        "template_id": "bilibili_popular",
        "source_kind": "bilibili",
        "provider_id": "builtin:bilibili",
        "title": "B 站综合热门",
        "description": "定时浏览 B 站全站热门榜单，发现近期高热科普与有趣视频。",
        "default_name": "B站综合热门",
        "default_config": {"mode": "popular", "limit": 10, "danmaku_enabled": True},
        "fields": [
            {"name": "limit", "label": "每次拉取条数", "type": "int", "required": False, "placeholder": "10", "hint": "范围 1–30"},
        ],
    },
    {
        "template_id": "rss_feed",
        "source_kind": "rss",
        "provider_id": "builtin:rss",
        "title": "RSS / Atom / JSON 订阅",
        "description": "订阅博客、资讯站、播客或 Newsletter，支持 ETag 304 省流缓存。",
        "default_name": "科技与人文 RSS",
        "default_config": {"url": "", "limit": 15, "fetch_full_article": True},
        "fields": [
            {"name": "url", "label": "订阅源 URL", "type": "text", "required": True, "placeholder": "https://example.com/feed.xml", "hint": "仅支持公网 HTTP/HTTPS 地址（SSRF 防护）"},
            {"name": "limit", "label": "每次拉取条数", "type": "int", "required": False, "placeholder": "15", "hint": "范围 1–50"},
            {"name": "fetch_full_article", "label": "抓取全文正文", "type": "bool", "required": False, "hint": "摘要过短时自动抓取原文正文"},
        ],
    },
    {
        "template_id": "ebook_catalog",
        "source_kind": "ebook",
        "provider_id": "builtin:ebook",
        "title": "在线电子书源（维基文库 / 古登堡 / OPDS）",
        "description": "按关键词检索公开经典书库或接入公网 OPDS 目录（本地 .epub/.txt 请在书架直接上传）。",
        "default_name": "经典电子书源",
        "default_config": {"provider": "wikisource", "query": "科幻", "lang": "zh", "limit": 10},
        "fields": [
            {"name": "provider", "label": "书源类型", "type": "select", "required": True, "options": ["wikisource", "gutendex", "opds", "local"], "hint": "wikisource / gutendex / opds / local"},
            {"name": "query", "label": "检索关键词", "type": "text", "required": False, "placeholder": "例如：科学 / 博物", "hint": "用于维基文库与古登堡检索"},
            {"name": "url", "label": "OPDS 地址（仅 opds）", "type": "text", "required": False, "placeholder": "https://books.example.com/opds", "hint": "选择 opds 时必填"},
        ],
    },
    {
        "template_id": "video_media",
        "source_kind": "video_media",
        "provider_id": "builtin:video_media",
        "title": "视频与多媒体队列",
        "description": "结构化导入视频条目、字幕与弹幕，按时长分级理解视频内容。",
        "default_name": "精选视频单",
        "default_config": {"items": [], "prefer_native_video": False, "danmaku_enabled": True},
        "fields": [
            {"name": "items", "label": "视频条目", "type": "list", "required": True,
             "hint": "至少一条，支持标题、视频链接、字幕与弹幕。"},
            {"name": "danmaku_enabled", "label": "合并精选弹幕", "type": "bool", "required": False, "hint": "自动过滤低信息量弹幕后并入精读上下文"},
            {"name": "prefer_native_video", "label": "短视频优先原生理解", "type": "bool", "required": False, "hint": "时长 ≤ 8 分钟时标记为 native_video 模式"},
        ],
    },
    {
        "template_id": "web_clippings",
        "source_kind": "clippings",
        "provider_id": "builtin:clippings",
        "title": "网页剪报与单篇精读",
        "description": "追踪指定网页文章 URL 列表并自动抽取干净正文（也可随时在「剪报」中手动投递）。",
        "default_name": "网页剪报夹",
        "default_config": {"urls": [], "notes": ""},
        "fields": [
            {"name": "urls", "label": "文章 URL 列表（逗号分隔）", "type": "list", "required": False, "placeholder": "https://example.com/post-1", "hint": "每轮轮询会自动跳过已抓取 URL"},
            {"name": "notes", "label": "剪报夹说明", "type": "text", "required": False, "placeholder": "记录想让角色读的长文", "hint": "可选备注"},
        ],
    },
]


def _load_legacy_schema() -> dict[str, Any]:
    if not LEGACY_CONF_SCHEMA_PATH.is_file():
        return {}
    return json.loads(LEGACY_CONF_SCHEMA_PATH.read_text(encoding="utf-8-sig"))


class WorldConfigService:
    """Schema-driven config manager backed by `chat_dynamics.sdk.ConfigSchemaManager` & SQLite."""

    def __init__(
        self,
        store: WorldSQLiteStore,
        initial_config: dict[str, Any] | None = None,
        on_apply: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.store = store
        self.manager = ConfigSchemaManager.from_file(CONFIG_SCHEMA_PATH)
        self.legacy_schema = _load_legacy_schema()
        self.defaults = self.manager.defaults()
        self._on_apply = on_apply
        self.models = None
        self._base = self.manager.normalize(dict(initial_config or {}))
        self._migrate_legacy_overrides_if_needed()

    @staticmethod
    def _is_masked_or_empty_secret(val: Any) -> bool:
        if val is None:
            return True
        txt = str(val).strip()
        return not txt or set(txt) <= {"•", "*"}

    def _migrate_legacy_overrides_if_needed(self) -> None:
        if self.store.get_internal_state("diff_version", 0) == 2:
            return
        stored = self.store.get_config_overrides()
        if not stored:
            return
        if stored.get("_diff_version") == 2:
            self.store.set_internal_state("diff_version", 2)
            return
        migrated: dict[str, Any] = {}
        items_map = self.manager.items_by_key
        for k, v in stored.items():
            if k == "_diff_version" or k not in items_map or str(k).endswith("__clear"):
                continue
            if k in self.manager.secret_keys and self._is_masked_or_empty_secret(v):
                continue
            coerced = self.manager.normalize({**self._base, k: v}, existing=self._base).get(k)
            if coerced != self._base.get(k):
                migrated[k] = coerced
        self.store.save_config_overrides({"_diff_version": 2, **migrated})
        self.store.set_internal_state("diff_version", 2)

    def effective(self) -> dict[str, Any]:
        cfg = self._local_config()
        return self.models.effective(cfg) if self.models else cfg

    def _local_config(self) -> dict[str, Any]:
        raw_stored = self.store.get_config_overrides()
        stored = {k: v for k, v in raw_stored.items() if k != "_diff_version" and not str(k).endswith("__clear")}
        merged_raw: dict[str, Any] = {**self._base, **stored}
        for skey in self.manager.secret_keys:
            if skey in stored and str(stored[skey] or "") == "":
                merged_raw[f"{skey}__clear"] = True
        try:
            return self.manager.normalize(merged_raw, existing=self._base, allow_empty_secrets=True)
        except TypeError:
            return self.manager.normalize(merged_raw, existing=self._base)

    def payload(self) -> dict[str, Any]:
        api_data = self.manager.to_api_payload(self.effective())
        api_data["schema"] = self.legacy_schema
        return api_data

    def update(self, incoming: dict[str, Any]) -> dict[str, Any]:
        self._migrate_legacy_overrides_if_needed()
        cur = self.effective()
        raw = dict(incoming or {})
        if self.models:
            raw = self.models.protect(raw)
        raw.pop("_diff_version", None)
        clear_keys: set[str] = set()
        for k in list(raw.keys()):
            if k.endswith("__clear"):
                val = raw.pop(k)
                if val is True or str(val).strip().lower() in {"1", "true", "yes", "on"}:
                    clear_keys.add(k[:-7])
        if "timezone" in raw and str(raw["timezone"] or "").strip():
            tz_val = str(raw["timezone"]).strip()
            try:
                ZoneInfo(tz_val)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError(f"未知时区：{tz_val}") from None
        merged = self.manager.merge_patch(cur, raw)
        items_map = self.manager.items_by_key
        for ck in clear_keys:
            if ck in items_map:
                merged[ck] = ""
        # Persist ONLY explicitly modified diff keys against AstrBot _base
        stored = {
            k: v
            for k, v in self.store.get_config_overrides().items()
            if k != "_diff_version" and not str(k).endswith("__clear")
        }
        for k in (*raw.keys(), *clear_keys):
            if k not in items_map:
                continue
            if merged[k] == self._base.get(k):
                stored.pop(k, None)
            else:
                stored[k] = merged[k]
        self.store.save_config_overrides({"_diff_version": 2, **stored})
        self.store.set_internal_state("diff_version", 2)
        if self._on_apply is not None:
            self._on_apply(merged)
        return self.payload()

    def reset(self, group_id: str | None = None) -> dict[str, Any]:
        self._migrate_legacy_overrides_if_needed()
        cur = self.effective()
        if self.models:
            self.models.protect({}, reset_keys=(it["key"] for g in self.manager.groups
                                if not group_id or g["id"] == group_id for it in g["items"]))
        updated = self.manager.reset_group(cur, group_id or None)
        if not group_id:
            new_stored = {
                k: updated[k]
                for k in self.manager.items_by_key
                if updated.get(k) != self._base.get(k)
            }
            self.store.save_config_overrides({"_diff_version": 2, **new_stored})
        else:
            stored = {
                k: v
                for k, v in self.store.get_config_overrides().items()
                if k != "_diff_version" and not str(k).endswith("__clear")
            }
            grp_keys = {it["key"] for g in self.manager.groups if g["id"] == group_id for it in g["items"]}
            for k in grp_keys:
                if updated.get(k) == self._base.get(k):
                    stored.pop(k, None)
                else:
                    stored[k] = updated[k]
            self.store.save_config_overrides({"_diff_version": 2, **stored})
        self.store.set_internal_state("diff_version", 2)
        if self._on_apply is not None:
            self._on_apply(updated)
        return self.payload()
