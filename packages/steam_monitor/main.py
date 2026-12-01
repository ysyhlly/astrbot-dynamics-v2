"""Thin AstrBot Star entrypoint for astrbot_plugin_steam_monitor (Dynamics v2)."""
# ruff: noqa: E402

from __future__ import annotations

import asyncio
import importlib
import logging
import sys
from pathlib import Path
from typing import Any

if "chat_dynamics.sdk" not in sys.modules:
    try:
        importlib.import_module("data.plugins.astrbot_plugin_chat_dynamics.sdk")
    except ImportError:
        pass

from .defaults import PLUGIN_VERSION
from .runtime import SteamMonitorRuntime

logger = logging.getLogger("steam_monitor.main")

try:
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.message_components import Image, Plain
    from astrbot.api.star import Context, Star, StarTools, register
except ImportError:  # pragma: no cover - standalone / unit test runtime
    AstrMessageEvent = Any  # type: ignore[misc, assignment]
    MessageChain = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    Plain = None  # type: ignore[assignment]
    Context = Any  # type: ignore[misc, assignment]

    class _FallbackFilter:
        @staticmethod
        def llm_tool(name: str = ""):
            def _decorator(fn: Any) -> Any:
                fn._astrbot_llm_tool_name = name or fn.__name__
                return fn

            return _decorator

        @staticmethod
        def command(name: str = ""):
            def _decorator(fn: Any) -> Any:
                fn._astrbot_command_name = name or fn.__name__
                return fn

            return _decorator

    filter = _FallbackFilter()  # type: ignore[assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None) -> None:
            self.context = context

    class StarTools:  # type: ignore[no-redef]
        @staticmethod
        def get_data_dir(name: str) -> Path:
            return Path(".") / "data" / name

    def register(*_args: Any, **_kwargs: Any):  # type: ignore[no-redef]
        return lambda cls: cls


def _is_admin_event(event: Any) -> bool:
    checker = getattr(event, "is_admin", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    return str(getattr(event, "role", "") or "").lower() in {"admin", "owner", "superuser"}


def _reply(event: Any, res: dict[str, Any]) -> Any:
    if res.get("image_path") and callable(getattr(event, "image_result", None)):
        return event.image_result(str(res["image_path"]))
    if callable(getattr(event, "plain_result", None)):
        return event.plain_result(str(res.get("text") or ""))
    return res


def _extract_after_cmd(event: Any, fallback: str = "") -> str:
    raw = str(getattr(event, "message_str", "") or "").strip()
    if raw:
        parts = raw.split(None, 1)
        if len(parts) > 1:
            return parts[1].strip()
    return str(fallback or "").strip()


@register(
    "astrbot_plugin_steam_monitor",
    "ysyhlly",
    "群间 Steam 监控 v2：玩家在线/游玩状态轮询、防抖上下线推送、成就追踪与群聊上下文感知。",
    PLUGIN_VERSION,
)
class SteamMonitorPlugin(Star):
    """Thin AstrBot Star plugin delegating lifecycle, commands, LLM tool, and REST API to SteamMonitorRuntime."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        data_dir = Path(StarTools.get_data_dir("astrbot_plugin_steam_monitor"))
        self.runtime = SteamMonitorRuntime(data_dir, self.config, send_callback=self._send_notification)

    async def _send_notification(self, target_umo: str, text: str, image_path: Path | None) -> None:
        sender = getattr(self.context, "send_message", None)
        if not callable(sender) or not target_umo:
            return
        if MessageChain is not None and Plain is not None:
            comps: list[Any] = []
            if text:
                comps.append(Plain(text))
            if image_path is not None and Image is not None and await asyncio.to_thread(image_path.is_file):
                comps.append(Image.fromFileSystem(str(image_path)))
            if not comps:
                return
            await sender(target_umo, MessageChain(comps))
        elif text:
            await sender(target_umo, text)

    async def initialize(self) -> None:
        self.runtime.start(start_poller=True)

    async def terminate(self) -> None:
        await self.runtime.astop()

    @filter.command("steam")
    async def cmd_steam(self, event: AstrMessageEvent, args: str = ""):
        raw_args = _extract_after_cmd(event, args)
        res = await self.runtime.commands.dispatch(event, raw_args, is_admin=_is_admin_event(event))
        yield _reply(event, res)

    @filter.command("steamwho")
    async def cmd_steam_who(self, event: AstrMessageEvent, target: str = ""):
        raw = _extract_after_cmd(event, target)
        res = await self.runtime.commands.cmd_status(event, raw)
        yield _reply(event, res)

    @filter.llm_tool(name="query_steam_playing")
    async def query_steam_playing(self, event: AstrMessageEvent, include_all: bool = False) -> dict[str, Any]:
        """查询当前群聊（或全局）正在游玩 Steam 游戏的绑定群友、游戏名称、已玩时长与近期记录。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        gid = ""
        if callable(getattr(event, "get_group_id", None)):
            try:
                gid = str(event.get_group_id() or "").strip()
            except Exception:
                gid = ""
        return await self.runtime.commands.tool_query_steam_playing(
            group_id=gid, umo=umo, include_all=bool(include_all)
        )


__all__ = ["SteamMonitorPlugin", "SteamMonitorRuntime"]
