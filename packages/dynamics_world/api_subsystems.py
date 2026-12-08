"""REST API handlers for World subsystems (residents, ecology, activity, keepsakes, commands)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import API_PREFIX
from .services.commands_tools import WorldCommandService
from .services.subsystems import WorldSubsystemsService


def _as_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _merge(params: dict[str, Any] | None, body: dict[str, Any] | None, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    q = dict(params or kwargs.get("query") or {})
    b = dict(body or {})
    for k, v in kwargs.items():
        if k not in {"query", "request"} and k not in q:
            q[k] = v
    return q, b


class WorldSubsystemsAPIHandlers:
    """Registers and handles `/api/dynamics/world/{residents,ecology,activity,keepsakes,commands}`."""

    def __init__(
        self,
        handle: ExtensionHandle,
        subsystems: WorldSubsystemsService,
        commands: WorldCommandService,
        *,
        resolve_persona_id: Callable[[dict[str, Any], dict[str, Any]], str],
    ) -> None:
        self.handle = handle
        self.subsystems = subsystems
        self.commands = commands
        self._resolve_pid = resolve_persona_id

    def register(self) -> None:
        routes = [
            ("GET", f"{API_PREFIX}/residents", self.get_residents, "获取群外亲友、社交圈与邀约记录"),
            ("POST", f"{API_PREFIX}/residents", self.mutate_residents, "启停/编辑群外亲友或处理邀约"),
            ("GET", f"{API_PREFIX}/ecology", self.get_ecology, "获取可选生活爱好（园艺/料理）状态"),
            ("POST", f"{API_PREFIX}/ecology", self.mutate_ecology, "启停园艺料理爱好、浇水或制作料理花茶"),
            ("GET", f"{API_PREFIX}/activity", self.get_activity, "分页筛选世界动态回执流（创作/房间/亲友/出行/管理）"),
            ("GET", f"{API_PREFIX}/keepsakes", self.get_keepsakes, "获取礼物与身边物件列表及归档"),
            ("POST", f"{API_PREFIX}/keepsakes", self.mutate_keepsakes, "记录、归档、恢复或删除礼物与身边物件"),
            ("GET", f"{API_PREFIX}/commands", self.get_commands, "获取群间世界与见闻已注册的聊天命令与 LLM 工具清单"),
        ]
        for method, path, fn, summary in routes:
            self.handle.register_api(method, path, fn, summary=summary)

    async def get_residents(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": self.subsystems.get_residents_bundle(self._resolve_pid(q, b))}

    async def mutate_residents(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "").strip().lower()
        if action == "toggle_resident":
            data = self.subsystems.toggle_resident(pid, str(b.get("resident_id") or b.get("id") or ""), bool(b.get("enabled", True)))
        elif action == "upsert_resident":
            payload = dict(b.get("resident")) if isinstance(b.get("resident"), dict) else dict(b)
            if "relation" in b and "relation" not in payload:
                payload["relation"] = b["relation"]
            data = self.subsystems.upsert_resident(pid, payload)
        elif action == "delete_resident":
            data = self.subsystems.delete_resident(pid, str(b.get("resident_id") or b.get("id") or ""))
        elif action == "respond_invitation":
            data = self.subsystems.respond_invitation(
                pid,
                str(b.get("invitation_id") or b.get("id") or ""),
                status=str(b.get("status") or "accepted"),
                reason=str(b.get("reason") or ""),
            )
        elif action == "create_invitation":
            data = self.subsystems.create_invitation(pid, b)
        elif action == "set_visitor_policy":
            data = self.subsystems.set_visitor_policy(pid, str(b.get("mode") or "auto"))
        else:
            raise ValueError(f"Unsupported residents action: {action}")
        return {"ok": True, "data": data}

    async def get_ecology(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": self.subsystems.get_ecology(self._resolve_pid(q, b))}

    async def mutate_ecology(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "water").strip().lower()
        if action == "toggle":
            if "enabled" in b:
                enabled = bool(b.get("enabled"))
            else:
                enabled = not bool(self.subsystems.get_ecology(pid).get("enabled", False))
            data = self.subsystems.set_ecology_enabled(pid, enabled)
        elif action == "water":
            data = self.subsystems.water_garden(pid, actor=str(b.get("actor") or "管理员"))
        elif action == "cook":
            data = self.subsystems.cook_meal(pid, title=str(b.get("title") or ""), kind=str(b.get("kind") or "meal"))
        else:
            raise ValueError(f"Unsupported ecology action: {action}")
        return {"ok": True, "data": data}

    async def get_activity(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        return {
            "ok": True,
            "data": self.subsystems.get_activity(
                pid,
                category=str(q.get("category") or "all"),
                query=str(q.get("q") or ""),
                limit=_as_int(q.get("limit"), 30),
                offset=_as_int(q.get("offset"), 0),
            ),
        }

    async def get_keepsakes(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": self.subsystems.get_keepsakes(self._resolve_pid(q, b))}

    async def mutate_keepsakes(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "place").strip().lower()
        if action == "place":
            data = self.subsystems.place_keepsake(
                pid,
                title=str(b.get("title") or ""),
                summary=str(b.get("summary") or b.get("note") or ""),
                slot=str(b.get("slot") or ""),
                kind=str(b.get("kind") or "gift"),
                sender=str(b.get("sender") or ""),
                color=str(b.get("color") or "#88a280"),
            )
        elif action == "archive":
            data = self.subsystems.archive_keepsake(
                pid,
                item_id=str(b.get("item_id") or b.get("id") or ""),
                slot=str(b.get("slot") or ""),
            )
        elif action == "restore":
            data = self.subsystems.restore_keepsake(
                pid,
                item_id=str(b.get("item_id") or b.get("id") or ""),
                target_slot=str(b.get("slot") or ""),
            )
        elif action == "delete":
            data = self.subsystems.delete_keepsake(
                pid,
                item_id=str(b.get("item_id") or b.get("id") or ""),
                slot=str(b.get("slot") or ""),
            )
        else:
            raise ValueError(f"Unsupported keepsakes action: {action}")
        return {"ok": True, "data": data}

    async def get_commands(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": self.commands.catalog()}
