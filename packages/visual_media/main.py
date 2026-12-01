"""Thin AstrBot Star entrypoint for astrbot_plugin_visual_media (Dynamics v2)."""
# ruff: noqa: E402

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

if "chat_dynamics.sdk" not in sys.modules:
    try:
        importlib.import_module("data.plugins.astrbot_plugin_chat_dynamics.sdk")
    except ImportError:
        pass

from .defaults import PLUGIN_VERSION
from .runtime import VisualMediaRuntime

try:
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context, Star, StarTools, register
except ImportError:  # pragma: no cover - standalone / unit test runtime
    AstrMessageEvent = Any  # type: ignore[misc, assignment]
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


def _scope_from_event(event: Any) -> str:
    return str(getattr(event, "unified_msg_origin", "") or "").strip()


def _reply_result(event: Any, res: dict[str, Any]) -> Any:
    if res.get("image_path") and callable(getattr(event, "image_result", None)):
        return event.image_result(str(res["image_path"]))
    if callable(getattr(event, "plain_result", None)):
        return event.plain_result(str(res.get("text") or ""))
    return res


@register("astrbot_plugin_visual_media", "ysyhlly", "群间视觉 v2：表情包图库、切图、角色参考与多模态生图。", PLUGIN_VERSION)
class VisualMediaPlugin(Star):
    """Thin AstrBot Star plugin delegating commands, tools, and REST API to VisualMediaRuntime."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        self.runtime = VisualMediaRuntime(Path(StarTools.get_data_dir("astrbot_plugin_visual_media")), self.config)

    async def initialize(self) -> None:
        self.runtime.start()

    async def terminate(self) -> None:
        self.runtime.stop()

    @filter.command("视觉帮助")
    async def cmd_visual_help(self, event: AstrMessageEvent):
        assert self.runtime.commands is not None
        yield _reply_result(event, {"ok": True, "text": self.runtime.commands.help_text()})

    @filter.command("找表情")
    async def cmd_find_sticker(self, event: AstrMessageEvent, query: str = ""):
        assert self.runtime.commands is not None
        yield _reply_result(event, await self.runtime.commands.cmd_search_sticker(event, query))

    @filter.command("生图")
    async def cmd_generate(self, event: AstrMessageEvent, prompt: str = ""):
        assert self.runtime.commands is not None
        yield _reply_result(event, await self.runtime.commands.cmd_generate(event, prompt))

    @filter.command("改图")
    async def cmd_edit(self, event: AstrMessageEvent, prompt: str = ""):
        assert self.runtime.commands is not None
        yield _reply_result(event, await self.runtime.commands.cmd_edit(event, prompt))

    @filter.command("角色生图")
    async def cmd_char_gen(self, event: AstrMessageEvent, character: str = "", prompt: str = ""):
        assert self.runtime.commands is not None
        yield _reply_result(event, await self.runtime.commands.cmd_character_generate(event, character, prompt))

    @filter.command("视觉角色")
    async def cmd_list_chars(self, event: AstrMessageEvent):
        assert self.runtime.commands is not None
        yield _reply_result(event, await self.runtime.commands.cmd_list_characters())

    @filter.llm_tool(name="visual_search_stickers")
    async def visual_search_stickers(self, event: AstrMessageEvent, query: str, character: str = "", limit: int = 5) -> dict[str, Any]:
        """按情绪、图上文字、标签或角色检索表情包图库。"""
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_search_stickers(query, character=character, limit=limit, scope_key=_scope_from_event(event))

    @filter.llm_tool(name="visual_send_sticker")
    async def visual_send_sticker(self, event: AstrMessageEvent, sticker_id: str) -> dict[str, Any]:
        """按 sticker_id 发送图库表情包，并记录防重复回执。"""
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_send_sticker(sticker_id, scope_key=_scope_from_event(event))

    @filter.llm_tool(name="visual_generate_image")
    async def visual_generate_image(
        self, event: AstrMessageEvent, prompt: str, character_key: str = "", template_id: str = "", aspect_ratio: str = "", resolution: str = ""
    ) -> dict[str, Any]:
        """根据文本提示词、可选角色参考形象或提示词模板生成图片。"""
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_generate_image(
            prompt, character_key=character_key, template_id=template_id, aspect_ratio=aspect_ratio, resolution=resolution, scope_key=_scope_from_event(event)
        )

    @filter.llm_tool(name="visual_edit_image")
    async def visual_edit_image(self, event: AstrMessageEvent, prompt: str, reference_ids: list[str] | None = None, character_key: str = "") -> dict[str, Any]:
        """根据自然语言指令编辑图库参考图片。"""
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_edit_image(prompt, reference_ids=reference_ids, character_key=character_key, scope_key=_scope_from_event(event))

    @filter.llm_tool(name="visual_list_characters")
    async def visual_list_characters(self, event: AstrMessageEvent) -> dict[str, Any]:
        """查询已保存的角色档案与参考形象列表。"""
        _ = event
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_list_characters()

    @filter.llm_tool(name="visual_list_templates")
    async def visual_list_templates(self, event: AstrMessageEvent, category: str = "") -> dict[str, Any]:
        """查询可用的图像生成提示词模板列表。"""
        _ = event
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_list_templates(category=category)


__all__ = ["VisualMediaPlugin", "VisualMediaRuntime"]
