"""Core Web API host, SDK capabilities/slots endpoints, and AstrBot exact-route mounting."""

from __future__ import annotations

import inspect
import logging
import mimetypes
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .sdk import ApiRoute, DynamicsHub, ExtensionHandle
from .services import CoreDialogueScheduler
from .services.admin_ops import (
    apply_preset,
    build_decision_feed,
    build_health_snapshot,
    build_session_graph,
    compute_config_warnings,
    copy_group_profile,
    export_core_config,
    import_core_config,
    list_host_providers,
    list_presets,
    load_conf_schema,
    load_group_profiles,
    run_dry_run,
    save_group_profile,
    shadow_go_live,
    toggle_group_scope,
)
from .services.commands import build_commands_catalog
from .services.console_ops import (
    build_group_matrix,
    get_config_schema_manager,
    load_full_core_config,
    reset_full_core_config,
    run_peek_context,
    run_turn_replay,
    save_full_core_config,
)
from .store import CoreSessionStore, TokenUsageStore

logger = logging.getLogger("chat_dynamics.api")

WEB_DIST_DIR = Path(__file__).resolve().parent / "web_dist"
ASTRBOT_PLUGIN_NAME = "astrbot_plugin_chat_dynamics"


def astrbot_route_for(api_path: str) -> str:
    """Map SDK path `/api/dynamics/...` -> exact AstrBot route `/astrbot_plugin_chat_dynamics/dynamics/...`."""
    clean = "/" + (api_path or "").strip().lstrip("/")
    suffix = clean.removeprefix("/api") if clean.startswith("/api/") else clean
    return f"/{ASTRBOT_PLUGIN_NAME}{suffix}"


def astrbot_plugin_page_url(plugin_id: str, mount_name: str) -> str:
    """Emit a neutral AstrBot Plugin Page descriptor URI resolved at runtime by the SPA."""
    pkg = plugin_id if plugin_id.startswith("astrbot_plugin_") else f"astrbot_plugin_{plugin_id}"
    return f"plugin-page://{pkg}/{mount_name.strip().strip('/')}"


def _extract_request_query(req: Any) -> dict[str, Any]:
    """Read query parameters from AstrBot's PluginRequest (`request.query`) or fallback `request.args`."""
    q = getattr(req, "query", None)
    if q is None:
        q = getattr(req, "args", None)
    if q is None:
        return {}
    if isinstance(q, dict):
        return dict(q)
    items_fn = getattr(q, "items", None)
    if callable(items_fn):
        try:
            return dict(items_fn())
        except Exception:
            return {}
    return {}


def _safe_resolve_file(root: Path, rel_path: str) -> Path | None:
    """Resolve `rel_path` strictly inside `root`; reject traversal or non-files."""
    try:
        base = root.resolve()
        cleaned = (rel_path or "").lstrip("/\\")
        target = (base / cleaned).resolve()
        target.relative_to(base)
    except (OSError, ValueError):
        return None
    return target if target.is_file() else None


class CoreWebHost:
    """Hosts unified `/api/dynamics/*` routes on AstrBot (`/api/plug/<plugin>/...`) and standalone dev."""

    def __init__(
        self,
        *,
        handle: ExtensionHandle,
        scheduler: CoreDialogueScheduler,
        store: CoreSessionStore,
        web_dist: Path | None = None,
        context: Any = None,
        token_store: TokenUsageStore | None = None,
    ) -> None:
        self.handle = handle
        self.hub: DynamicsHub = handle.hub
        self.scheduler = scheduler
        self.store = store
        self.token_store = token_store if token_store is not None else TokenUsageStore(store)
        self.context = context
        self.web_dist = Path(web_dist) if web_dist is not None else WEB_DIST_DIR
        self._mounted_astrbot_keys: set[tuple[str, str]] = set()
        self._unsub_route_listener: Callable[[], None] | None = None
        self._register_routes()

    def _register_routes(self) -> None:
        self.handle.register_official_tab(
            "core", "群间核心", icon="activity", order=10, api_prefix="/api/dynamics/core"
        )
        self.handle.register_api("GET", "/api/dynamics/capabilities", self.get_capabilities, summary="查询已注册插件、面板标签与静态挂载")
        self.handle.register_api("GET", "/api/dynamics/slots", self.get_slots, summary="查询可替换策略插槽与健康状态")
        self.handle.register_api("POST", "/api/dynamics/slots", self.post_slots, summary="切换策略插槽生效提供者")

        self.handle.register_api("GET", "/api/dynamics/core/overview", self.get_overview, summary="群间核心调度总览")
        self.handle.register_api("GET", "/api/dynamics/core/sessions", self.get_sessions, summary="查询活跃会话列表")
        self.handle.register_api("GET", "/api/dynamics/core/session", self.get_session, summary="查询单个会话详情与对话图")
        self.handle.register_api("POST", "/api/dynamics/core/session/cooldown", self.post_cooldown, summary="设置或解除会话冷却")
        self.handle.register_api("POST", "/api/dynamics/core/session/reset", self.post_reset, summary="重置会话状态与对话图")
        self.handle.register_api("POST", "/api/dynamics/core/session/flush", self.post_flush, summary="手动触发会话碎发队列出队")
        self.handle.register_api("POST", "/api/dynamics/core/session/toggle", self.post_session_toggle, summary="一键开关指定群接管状态")
        self.handle.register_api("GET", "/api/dynamics/core/group_profiles", self.get_group_profiles, summary="读取按群差异化调度画像")
        self.handle.register_api("POST", "/api/dynamics/core/group_profile", self.post_group_profile, summary="保存或清除单群调度画像")
        self.handle.register_api("POST", "/api/dynamics/core/group_profile/copy", self.post_group_profile_copy, summary="复制单群调度画像到其他群")
        self.handle.register_api("POST", "/api/dynamics/core/shadow_go_live", self.post_shadow_go_live, summary="观察模式一键转正上线")
        self.handle.register_api("GET", "/api/dynamics/core/presets", self.get_presets, summary="读取推荐调度预设列表")
        self.handle.register_api("POST", "/api/dynamics/core/preset/apply", self.post_preset_apply, summary="应用推荐调度预设")
        self.handle.register_api("GET", "/api/dynamics/core/decisions", self.get_decisions, summary="查询参与决策与轮次轨迹日志")
        self.handle.register_api("GET", "/api/dynamics/core/graph", self.get_graph, summary="查询会话对话图与话题聚类")
        self.handle.register_api("GET", "/api/dynamics/core/matrix", self.get_matrix, summary="查询多群运行状态总控矩阵")
        self.handle.register_api("POST", "/api/dynamics/core/replay", self.post_replay, summary="决策与分段节奏 A/B 回放沙盒")
        self.handle.register_api("POST", "/api/dynamics/core/peek_context", self.post_peek_context, summary="透视回复上下文注入块与 Token 占比")
        self.handle.register_api("POST", "/api/dynamics/core/dry_run", self.post_dry_run, summary="参与决策与分段节奏干跑沙盒")
        self.handle.register_api("GET", "/api/dynamics/core/providers", self.get_providers, summary="查询宿主可用 Chat/Decision/Rerank/Embedding/STT 模型")
        self.handle.register_api("GET", "/api/dynamics/core/health", self.get_health, summary="查询运行时健康状态与并发预算详情")
        self.handle.register_api("GET", "/api/dynamics/core/audit", self.get_audit, summary="查询后台管理操作审计日志")
        self.handle.register_api("POST", "/api/dynamics/core/audit", self.post_audit, summary="写入后台管理操作审计记录")
        self.handle.register_api("GET", "/api/dynamics/core/tokens", self.get_tokens, summary="查询全系列 Token 用量统计与趋势")
        self.handle.register_api("POST", "/api/dynamics/core/tokens/reset", self.post_tokens_reset, summary="清空历史 Token 用量统计")
        self.handle.register_api("GET", "/api/dynamics/core/commands", self.get_commands, summary="查询已注册群聊指令与 LLM 工具一览")
        self.handle.register_api("POST", "/api/dynamics/core/outreach/dispatch", self.post_outreach_dispatch, summary="通过核心冷却与配额安全投递主动外联")
        self.handle.register_api("GET", "/api/dynamics/core/config", self.get_config, summary="读取群间核心生效配置")
        self.handle.register_api("POST", "/api/dynamics/core/config", self.post_config, summary="更新并保存群间核心配置")
        self.handle.register_api("POST", "/api/dynamics/core/config/reset", self.post_config_reset, summary="重置群间核心配置为默认值")
        self.handle.register_api("GET", "/api/dynamics/core/config/export", self.get_config_export, summary="导出群间核心配置与群画像备份")
        self.handle.register_api("POST", "/api/dynamics/core/config/import", self.post_config_import, summary="导入并恢复群间核心配置备份")

    # ---- SDK Unified Endpoints ----

    def get_capabilities(self, **_kwargs: Any) -> dict[str, Any]:
        return self.hub.get_capabilities_payload()

    def get_slots(self, **_kwargs: Any) -> dict[str, Any]:
        return self.hub.get_slots_payload()

    def post_slots(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        slot_id = payload.get("slot_id")
        if not isinstance(slot_id, str) or not slot_id.strip():
            raise ValueError("'slot_id' must be a non-empty string.")
        if "active" not in payload:
            raise ValueError("'active' is required.")
        result = self.hub.update_slot(slot_id.strip(), payload["active"])
        self.store.save_slot_selection(slot_id.strip(), result["slot"]["active"])
        self.record_audit("admin", "slots", "update_slot", {"slot_id": slot_id.strip(), "active": result["slot"]["active"]})
        return result

    def record_audit(self, actor: str, domain: str, action: str, detail: Any = None) -> dict[str, Any]:
        return self.store.record_audit(actor=actor, domain=domain, action=action, detail=detail)

    # ---- Core Endpoints ----

    def get_overview(self, **_kwargs: Any) -> dict[str, Any]:
        return {**self.scheduler.overview_snapshot(), **self.token_store.today_summary()}

    def get_sessions(self, **_kwargs: Any) -> dict[str, Any]:
        items = self.scheduler.list_sessions()
        return {"items": items, "total": len(items)}

    def get_session(self, query: dict[str, Any] | None = None, umo: str = "", **_kwargs: Any) -> dict[str, Any]:
        key = str(umo or (query or {}).get("umo") or "").strip()
        if not key:
            raise ValueError("Query parameter 'umo' is required.")
        return self.scheduler.get_session_detail(key)

    async def post_cooldown(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' is required.")
        try:
            seconds = float(payload.get("seconds", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError("'seconds' must be a number.") from exc
        if seconds < 0 or seconds > 86400:
            raise ValueError("'seconds' must be between 0 and 86400.")
        return {"session": await self.scheduler.set_cooldown(umo, seconds)}

    async def post_reset(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' is required.")
        await self.scheduler.reset_session(umo)
        self.record_audit("admin", "core", "reset_session", {"umo": umo})
        return {"ok": True, "umo": umo}

    async def post_flush(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' is required.")
        user_id = str(payload.get("user_id") or "").strip()
        flushed = await self.scheduler.debounce.flush_session(umo, user_id=user_id)
        return {"ok": True, "umo": umo, "flushed_slots": flushed}

    def post_session_toggle(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = toggle_group_scope(self.scheduler, str(payload.get("group_id") or ""), bool(payload.get("enabled", True)))
        self.record_audit("admin", "core", "toggle_group", {"group_id": res["group_id"], "enabled": res["enabled"]})
        return res

    def get_group_profiles(self, **_kwargs: Any) -> dict[str, Any]:
        profiles = load_group_profiles(self.scheduler)
        return {"profiles": profiles, "total": len(profiles)}

    def post_group_profile(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = save_group_profile(
            self.scheduler,
            str(payload.get("group_id") or ""),
            presence_knob=payload.get("presence_knob"),
            debounce_seconds=payload.get("debounce_seconds"),
            shadow_mode=payload.get("shadow_mode"),
            clear=bool(payload.get("clear", False)),
        )
        self.record_audit("admin", "core", "clear_group_profile" if payload.get("clear") else "save_group_profile", {"group_id": res["group_id"]})
        return res

    def post_group_profile_copy(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = copy_group_profile(
            self.scheduler,
            str(payload.get("source_group_id") or ""),
            payload.get("target_group_ids") if isinstance(payload.get("target_group_ids"), list) else [],
        )
        self.record_audit("admin", "core", "copy_group_profile", {"source": res["source_group_id"], "targets": res["copied_to"]})
        return res

    def post_shadow_go_live(self, **_kwargs: Any) -> dict[str, Any]:
        res = shadow_go_live(self.scheduler)
        self.record_audit("admin", "core", "shadow_go_live", {"shadow_mode": False})
        return res

    def get_presets(self, **_kwargs: Any) -> dict[str, Any]:
        return {"items": list_presets()}

    def post_preset_apply(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = apply_preset(self.scheduler, str(payload.get("preset_id") or ""))
        self.record_audit("admin", "core", "apply_preset", {"preset_id": res["preset_id"]})
        return res

    def get_decisions(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        try:
            limit = int(q.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        return build_decision_feed(
            self.scheduler,
            umo=str(q.get("umo") or "").strip(),
            action=str(q.get("action") or "").strip(),
            limit=limit,
        )

    def get_graph(self, query: dict[str, Any] | None = None, umo: str = "", **_kwargs: Any) -> dict[str, Any]:
        key = str(umo or (query or {}).get("umo") or "").strip()
        if not key:
            raise ValueError("Query parameter 'umo' is required.")
        return build_session_graph(self.scheduler, key)

    def get_matrix(self, **_kwargs: Any) -> dict[str, Any]:
        return build_group_matrix(self.scheduler)

    async def post_replay(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return await run_turn_replay(self.scheduler, body if isinstance(body, dict) else {})

    async def post_peek_context(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return await run_peek_context(self.scheduler, body if isinstance(body, dict) else {})

    async def post_dry_run(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return await run_dry_run(self.scheduler, body if isinstance(body, dict) else {})

    def get_providers(self, **_kwargs: Any) -> dict[str, Any]:
        return list_host_providers(self.context)

    def get_health(self, **_kwargs: Any) -> dict[str, Any]:
        return build_health_snapshot(self.scheduler)

    def get_audit(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        try:
            limit = int(q.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        items = self.store.list_audit(domain=str(q.get("domain") or "").strip(), limit=limit)
        return {"items": items, "total": len(items)}

    def post_audit(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        entry = self.record_audit(
            actor=str(payload.get("actor") or "admin"),
            domain=str(payload.get("domain") or "core"),
            action=str(payload.get("action") or ""),
            detail=payload.get("detail"),
        )
        return {"ok": True, "entry": entry}

    def get_tokens(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        caps = self.hub.get_capabilities_payload().get("plugins", [])
        titles = {str(p["plugin_id"]): str(p.get("title") or p["plugin_id"]) for p in caps}
        return self.token_store.query_stats(
            range_key=str(q.get("range") or "24h").strip(),
            plugin_id=str(q.get("plugin_id") or "").strip(),
            umo=str(q.get("umo") or "").strip(),
            plugin_titles=titles,
        )

    def post_tokens_reset(self, **_kwargs: Any) -> dict[str, Any]:
        deleted = self.token_store.reset()
        self.record_audit("admin", "core", "reset_tokens", {"deleted": deleted})
        return {"ok": True, "deleted": deleted}

    def get_commands(self, **_kwargs: Any) -> dict[str, Any]:
        return build_commands_catalog(self.hub, self.context)

    async def post_outreach_dispatch(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' 不能为空。")
        res = await self.scheduler.send_proactive_outreach(
            umo=umo,
            text=str(payload.get("text") or ""),
            group_id=str(payload.get("group_id") or ""),
            persona_id=str(payload.get("persona_id") or ""),
            reason=str(payload.get("reason") or "manual_outreach"),
        )
        self.record_audit("admin", "core", "outreach_dispatch", {"umo": umo, "sent": res["sent"], "reason": res["reason"]})
        return res

    def get_config(self, **_kwargs: Any) -> dict[str, Any]:
        mgr = get_config_schema_manager()
        full_cfg = load_full_core_config(self.scheduler)
        return {
            **mgr.to_api_payload(full_cfg),
            "schema": load_conf_schema(),
            "group_profiles": load_group_profiles(self.scheduler),
            "warnings": compute_config_warnings(self.scheduler.config),
        }

    def post_config(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        raw = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        updated = save_full_core_config(self.scheduler, raw)
        mgr = get_config_schema_manager()
        self.record_audit("admin", "core", "update_config", {"keys": sorted(raw.keys())})
        return {
            **mgr.to_api_payload(updated),
            "warnings": compute_config_warnings(self.scheduler.config),
        }

    def post_config_reset(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        group_id = str(payload.get("group_id") or "").strip() or None
        include_profiles = bool(payload.get("include_profiles", False))
        res = reset_full_core_config(self.scheduler, group_id=group_id, include_profiles=include_profiles)
        self.record_audit("admin", "core", "reset_config", {"group_id": group_id or "all", "include_profiles": include_profiles})
        return res

    def get_config_export(self, **_kwargs: Any) -> dict[str, Any]:
        base = export_core_config(self.scheduler)
        base["config"] = load_full_core_config(self.scheduler)
        return base

    def post_config_import(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = import_core_config(self.scheduler, payload)
        if isinstance(payload.get("config"), dict):
            updated = save_full_core_config(self.scheduler, payload["config"])
            res["config"] = updated
        self.record_audit("admin", "core", "import_config", {"profile_count": len(res["group_profiles"])})
        return res

    # ---- HTTP Dispatch & Standalone Static Serving ----

    async def dispatch_http(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch an HTTP API request through `hub.panel` with clean status mapping."""
        route = self.hub.panel.resolve_route(method, path)
        if route is None:
            return 404, {"error": f"Route not found: {method.upper()} {path}"}
        try:
            sig = inspect.signature(route.handler)
            kwargs: dict[str, Any] = {}
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_varkw or "body" in sig.parameters:
                kwargs["body"] = body or {}
            if has_varkw or "query" in sig.parameters:
                kwargs["query"] = query or {}
            res = route.handler(**kwargs)
            if inspect.isawaitable(res):
                res = await res
            return 200, res if isinstance(res, dict) else {"data": res}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except KeyError as exc:
            return 404, {"error": str(exc).strip("'\"")}
        except Exception as exc:
            logger.exception("Unhandled error in %s %s", method.upper(), path)
            return 500, {"error": f"{type(exc).__name__}: {exc}"}

    def resolve_static_asset(self, url_path: str) -> tuple[Path, str] | None:
        """Resolve static file from registered mounts or Core SPA (`web_dist/`) for standalone/dev hosts."""
        clean = "/" + (url_path or "").strip().lstrip("/")
        mounts = self.hub.panel.list_static_mounts()
        for prefix in sorted(mounts, key=len, reverse=True):
            if clean == prefix or clean.startswith(prefix + "/"):
                rel = clean[len(prefix) :].lstrip("/") or "index.html"
                file_path = _safe_resolve_file(Path(mounts[prefix]), rel)
                if file_path is not None:
                    mime = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
                    return file_path, mime
                return None

        if clean.startswith("/static/dynamics/") or (url_path or "").startswith("plugin-page://"):
            return None
        if not self.web_dist.exists():
            return None
        rel = clean.lstrip("/") or "index.html"
        target = _safe_resolve_file(self.web_dist, rel)
        if target is None and "." not in Path(rel).name:
            target = _safe_resolve_file(self.web_dist, "index.html")
        if target is None:
            return None
        mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return target, mime

    @staticmethod
    def _wrap_json(status: int, data: dict[str, Any]) -> Any:
        try:
            from astrbot.api.web import json_response

            return json_response(data, status_code=status)
        except ImportError:
            return status, data

    def mount_on_astrbot(self, context: Any) -> bool:
        """Mount exact-match routes on AstrBot's `/api/plug/<plugin_name>/...` router via `add_route_listener`.

        AstrBot's `srv_plug_route` matches `registered_web_apis` by exact string (`route == f"/{subpath}"`),
        requires the plugin-name prefix `/astrbot_plugin_chat_dynamics/...`, enforces Dashboard JWT auth,
        and invokes `view_handler()` with zero positional args. UI pages (`pages/dynamics/`, World's
        `pages/azgaar/`, `pages/cabin3d/`) are served via AstrBot Plugin Pages and call these routes
        through `window.AstrBotPluginPage.apiGet/apiPost`.
        """
        register_web_api = getattr(context, "register_web_api", None)
        if not callable(register_web_api):
            return False

        self.unmount()
        self.hub.panel.set_static_url_builder(astrbot_plugin_page_url)

        def _mount_route(route: ApiRoute) -> None:
            exact_route = astrbot_route_for(route.path)
            key = (exact_route, route.method)
            if key in self._mounted_astrbot_keys:
                return
            r_method, r_path = route.method, route.path

            async def _view_handler(
                *, body: dict[str, Any] | None = None, query: dict[str, Any] | None = None
            ) -> Any:
                req_query, req_body = query, body
                if req_query is None and req_body is None:
                    try:
                        from astrbot.api.web import request

                        req_query = _extract_request_query(request)
                        if r_method in {"POST", "PUT", "PATCH"}:
                            loader = getattr(request, "get_json", None) or getattr(request, "json", None)
                            if callable(loader):
                                raw = loader()
                                req_body = await raw if inspect.isawaitable(raw) else (raw or {})
                    except ImportError:
                        pass
                status, data = await self.dispatch_http(r_method, r_path, body=req_body, query=req_query)
                return self._wrap_json(status, data)

            try:
                register_web_api(exact_route, _view_handler, [r_method], route.summary or r_path)
                self._mounted_astrbot_keys.add(key)
            except Exception as exc:
                logger.warning("Failed to mount AstrBot exact route '%s' [%s]: %s", exact_route, r_method, exc)

        self._unsub_route_listener = self.hub.panel.add_route_listener(_mount_route)
        return True

    def unmount(self) -> None:
        if self._unsub_route_listener is not None:
            self._unsub_route_listener()
            self._unsub_route_listener = None
        self.hub.panel.set_static_url_builder(None)
        self._mounted_astrbot_keys.clear()
