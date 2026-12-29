"""SDK v2 REST API and declarative Schema Tab for game_wiki."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import (
    API_PREFIX,
    CONFIG_ALIAS_PREFIX,
    DEFAULT_GAMES,
    TAB_ID,
    TAB_ORDER,
    _is_truthy,
    build_wiki_config_payload,
)
from .services import GameWikiService
from .store import WikiCacheStore


def build_wiki_schema_tab() -> dict[str, Any]:
    """Declarative Schema Tab rendered automatically by Dynamics v2 Vue SPA (SchemaTabRenderer)."""
    return {
        "version": "1",
        "title": "游戏百科 · Game Wiki",
        "description": "添加游戏和 Wiki 网址，管理已接入的游戏、资料来源与本地缓存。",
        "sections": [
            {
                "id": "overview",
                "type": "cards",
                "title": "运行概览",
                "endpoint": f"{API_PREFIX}/overview",
                "fields": [
                    {"key": "game_count", "label": "已接入游戏", "unit": "款"},
                    {"key": "source_count", "label": "数据源总数", "unit": "个"},
                    {"key": "active_entries", "label": "有效缓存条目", "unit": "条"},
                    {"key": "total_hits", "label": "累计缓存命中", "unit": "次"},
                    {"key": "size_kb", "label": "缓存占用", "unit": "KB"},
                    {"key": "miss_total", "label": "累计未命中", "unit": "次"},
                    {"key": "miss_last_24h", "label": "近 24 小时未命中", "unit": "次"},
                ],
            },
            {
                "id": "games",
                "type": "table",
                "title": "已接入游戏与 Wiki 源",
                "endpoint": f"{API_PREFIX}/sources",
                "items_key": "items",
                "columns": [
                    {"key": "game_id", "label": "游戏 ID"},
                    {"key": "name", "label": "游戏名称"},
                    {"key": "steam_appid", "label": "Steam AppID"},
                    {"key": "aliases_text", "label": "识别别名"},
                    {"key": "sources_text", "label": "数据源链路"},
                    {"key": "cache_entries", "label": "缓存条目"},
                ],
            },
            {
                "id": "misses",
                "type": "table",
                "title": "未命中记录（零结果检索）",
                "endpoint": f"{API_PREFIX}/misses",
                "items_key": "items",
                "columns": [
                    {"key": "time", "label": "时间"},
                    {"key": "game_id", "label": "游戏 ID"},
                    {"key": "query", "label": "原始提问"},
                    {"key": "variants_text", "label": "已尝试检索词"},
                    {"key": "reason", "label": "原因"},
                ],
            },
            {
                "id": "settings",
                "type": "form",
                "title": "检索与缓存参数",
                "endpoint": f"{API_PREFIX}/config",
                "submit_method": "POST",
                "fields": [
                    {"name": "default_max_chars", "label": "单页正文上限（字符）", "type": "number", "default": 6000},
                    {"name": "page_cache_ttl_hours", "label": "正文缓存 TTL（小时）", "type": "number", "default": 24},
                    {"name": "search_cache_ttl_hours", "label": "搜索缓存 TTL（小时）", "type": "number", "default": 6},
                    {"name": "codex_cache_ttl_hours", "label": "Spire Codex 缓存 TTL（小时）", "type": "number", "default": 12},
                    {"name": "enable_builtin_games", "label": "启用内置游戏目录", "type": "boolean", "default": True},
                    {"name": "enable_english_fallback", "label": "中文无匹配时自动回退英文 Wiki", "type": "boolean", "default": True},
                    {"name": "enable_esports_liquipedia", "label": "启用 Liquipedia 电竞源（CS / 无畏契约）", "type": "boolean", "default": True},
                    {"name": "proxy_url", "label": "可选 HTTP 代理地址（留空直连）", "type": "text", "placeholder": "http://127.0.0.1:7890"},
                    {"name": "max_query_variants", "label": "最多检索词数（含首选词）", "type": "number", "default": 3},
                    {"name": "custom_wikis_json", "label": "自定义 Wiki（高级 JSON）", "type": "textarea", "default": "[]"},
                ],
            },
            {
                "id": "actions",
                "type": "actions",
                "title": "缓存维护",
                "buttons": [
                    {
                        "label": "清理过期缓存",
                        "method": "POST",
                        "endpoint": f"{API_PREFIX}/cache/prune",
                        "variant": "default",
                    },
                    {
                        "label": "清空全部 Wiki 缓存",
                        "method": "POST",
                        "endpoint": f"{API_PREFIX}/cache/clear",
                        "variant": "danger",
                        "confirm": "确认清空所有已缓存的 Wiki 搜索结果、条目正文与 Spire Codex 图鉴吗？",
                    },
                ],
            },
        ],
    }


def register_wiki_api(
    handle: ExtensionHandle,
    *,
    store: WikiCacheStore,
    service: GameWikiService,
    get_config: Callable[[], dict[str, Any]],
    update_config: Callable[[dict[str, Any]], dict[str, Any]],
    get_config_payload: Callable[[], dict[str, Any]] | None = None,
    reset_config: Callable[..., dict[str, Any]] | None = None,
) -> None:
    """Register REST endpoints under /api/dynamics/wiki/* (+ /api/dynamics/game_wiki/config*) and Schema Tab."""
    handle.register_schema_tab(
        TAB_ID,
        "游戏百科",
        schema=build_wiki_schema_tab(),
        icon="book",
        order=TAB_ORDER,
        api_prefix=API_PREFIX,
    )

    config_lock = threading.Lock()
    builtin_ids = {game.game_id for game in DEFAULT_GAMES}

    def _overview() -> dict[str, Any]:
        games = service.all_games()
        stats = store.stats()
        return {
            "ok": True,
            "game_count": len(games),
            "source_count": sum(len(g.sources) for g in games),
            **stats,
        }

    def _sources() -> dict[str, Any]:
        stats = store.stats()
        by_game = stats.get("by_game") or {}
        items = []
        for g in service.all_games():
            g_stat = by_game.get(g.game_id) or {}
            items.append(
                {
                    "game_id": g.game_id,
                    "is_builtin": g.game_id in builtin_ids,
                    "is_custom": g.custom_index is not None,
                    "custom_index": g.custom_index,
                    "custom_id": g.custom_id,
                    "name": g.name,
                    "steam_appid": g.steam_appid,
                    "aliases_text": " / ".join(g.aliases[:6]),
                    "sources_text": " → ".join(s.label for s in g.sources),
                    "cache_entries": int(g_stat.get("entries") or 0),
                }
            )
        return {
            "ok": True,
            "items": items,
            "supports_custom_wikis": True,
            "warnings": service.registry_warnings,
            "enable_builtin_games": bool(get_config().get("enable_builtin_games", True)),
        }

    def _format_config_response(*, message: str = "") -> dict[str, Any]:
        payload = get_config_payload() if callable(get_config_payload) else build_wiki_config_payload(get_config())
        cfg_values = dict(payload.get("config") or {})
        out: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            **payload,
            **cfg_values,
        }
        if message:
            out["message"] = message
        return out

    def _get_config(query: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        _ = (query, body)
        return _format_config_response()

    def _write_config(params: dict[str, Any], *, reset: bool = False) -> dict[str, Any]:
        patch = params.get("config") if isinstance(params.get("config"), dict) else params
        with config_lock:
            current = get_config().get("custom_wikis_json", "[]")
            # Older consoles reset settings without a token. Only permit that
            # when no registry entries can be discarded.
            resetting = reset or _is_truthy(params.get("reset"))
            expected = params.pop("expected_custom_wikis_json", None)
            if (expected is not None or "custom_wikis_json" in patch or (resetting and current != "[]")) and expected != current:
                return {"ok": False, "conflict": True, "error": "游戏列表已变更，请刷新后重新编辑。"}
            try:
                if reset and callable(reset_config):
                    reset_config(group_id=str(params.get("group_id") or "").strip() or None)
                else:
                    update_config(params)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            except OSError:
                return {"ok": False, "error": "无法写入游戏百科配置，请检查数据目录。"}
            return _format_config_response(message="游戏百科配置已重置" if resetting else "游戏百科配置已保存")

    def _post_config(query: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        return _write_config({**(query or {}), **(body or {})})

    def _post_config_reset(query: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        return _write_config({**(query or {}), **(body or {}), "reset": True}, reset=True)

    async def _search(query: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        params = {**(query or {}), **(body or {})}
        return await service.search(
            str(params.get("game") or ""),
            str(params.get("q") or params.get("query") or ""),
            limit=int(params.get("limit") or 8),
            lang=str(params.get("lang") or "auto"),
            source_id=str(params.get("source_id") or ""),
            include_esports=str(params.get("esports") or "").lower() in {"1", "true", "yes"},
            force_refresh=str(params.get("force_refresh") or "").lower() in {"1", "true", "yes"},
        )

    async def _page(query: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        params = {**(query or {}), **(body or {})}
        try:
            budget = int(params.get("max_chars") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "max_chars 应为整数。"}
        return await service.get_page(
            str(params.get("game") or ""),
            str(params.get("title") or ""),
            source_id=str(params.get("source_id") or ""),
            section=str(params.get("section") or ""),
            max_chars=budget,
            include_esports=str(params.get("esports") or "").lower() in {"1", "true", "yes"},
            force_refresh=str(params.get("force_refresh") or "").lower() in {"1", "true", "yes"},
        )

    async def _prune(**_kw: Any) -> dict[str, Any]:
        removed = await asyncio.to_thread(store.prune_expired)
        return {"ok": True, "removed": removed, "message": f"已清理 {removed} 条过期 Wiki 缓存"}

    def _misses(query: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        params = dict(query or {})
        try:
            limit = int(params.get("limit") or 50)
        except (TypeError, ValueError):
            limit = 50
        gid = str(params.get("game_id") or "").strip()
        rows = store.recent_misses(limit=limit, game_id=gid)
        items = []
        for row in rows:
            items.append(
                {
                    "id": row["id"],
                    "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["created_at"])),
                    "game_id": row["game_id"],
                    "query": row["query"],
                    "variants": row["variants"],
                    "variants_text": " → ".join(str(v) for v in row["variants"]),
                    "sources": row["sources"],
                    "reason": row["reason"],
                }
            )
        return {"ok": True, "items": items, "total": len(items)}

    async def _clear(body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        gid = str((body or {}).get("game_id") or "").strip()
        removed = await asyncio.to_thread(store.clear_all, game_id=gid)
        return {"ok": True, "removed": removed, "message": f"已清空 {removed} 条 Wiki 缓存"}

    handle.register_api("GET", f"{API_PREFIX}/overview", _overview, summary="Game Wiki cache & source overview")
    handle.register_api("GET", f"{API_PREFIX}/sources", _sources, summary="List configured game wiki sources")
    handle.register_api("GET", f"{API_PREFIX}/misses", _misses, summary="List recent zero-hit wiki queries")
    handle.register_api("GET", f"{API_PREFIX}/config", _get_config, summary="Read game_wiki schema config")
    handle.register_api("POST", f"{API_PREFIX}/config", _post_config, summary="Update or reset game_wiki config")
    handle.register_api("POST", f"{API_PREFIX}/config/reset", _post_config_reset, summary="Reset game_wiki config")
    handle.register_api("GET", f"{CONFIG_ALIAS_PREFIX}/config", _get_config, summary="Read game_wiki schema config (alias)")
    handle.register_api("POST", f"{CONFIG_ALIAS_PREFIX}/config", _post_config, summary="Update or reset game_wiki config (alias)")
    handle.register_api("POST", f"{CONFIG_ALIAS_PREFIX}/config/reset", _post_config_reset, summary="Reset game_wiki config (alias)")
    handle.register_api("GET", f"{API_PREFIX}/search", _search, summary="Search game wiki entries")
    handle.register_api("GET", f"{API_PREFIX}/page", _page, summary="Fetch cleaned game wiki page")
    handle.register_api("POST", f"{API_PREFIX}/cache/prune", _prune, summary="Prune expired wiki cache rows")
    handle.register_api("POST", f"{API_PREFIX}/cache/clear", _clear, summary="Clear wiki cache rows")
