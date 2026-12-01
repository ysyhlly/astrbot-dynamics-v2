"""Thin AstrBot Star entrypoint for Dynamics World & Horizons v2 (commands, LLM tools, lifecycle)."""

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

from .defaults import PLUGIN_VERSION  # noqa: E402
from .runtime import DynamicsWorldRuntime, derive_group_id  # noqa: E402

try:
    from astrbot.api.event import AstrMessageEvent, filter  # type: ignore
    from astrbot.api.star import Context, Star, StarTools, register  # type: ignore
except Exception:  # pragma: no cover - headless test / SDK-only mode
    AstrMessageEvent = Any  # type: ignore
    Context = Any  # type: ignore
    StarTools = None  # type: ignore

    class _DummyFilter:
        class PermissionType:
            ADMIN = "admin"

        @staticmethod
        def command(*_a: Any, **_kw: Any):
            return lambda fn: fn

        @staticmethod
        def llm_tool(*_a: Any, **_kw: Any):
            return lambda fn: fn

        @staticmethod
        def permission_type(*_a: Any, **_kw: Any):
            return lambda fn: fn

    filter = _DummyFilter()  # type: ignore

    class Star:  # type: ignore
        def __init__(self, context: Any = None, config: dict[str, Any] | None = None) -> None:
            self.context = context
            self.config = config or {}

    def register(*_args: Any, **_kwargs: Any):  # type: ignore
        return lambda cls: cls


def _resolve_data_dir(context: Any) -> Path:
    if StarTools is not None and callable(getattr(StarTools, "get_data_dir", None)):
        return Path(StarTools.get_data_dir("astrbot_plugin_dynamics_world"))
    getter = getattr(context, "get_plugin_data_dir", None)
    if callable(getter):
        return Path(getter())
    return Path.cwd() / "data" / "plugin_data" / "astrbot_plugin_dynamics_world"


def _event_meta(event: Any) -> tuple[str, str, str, str, bool]:
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    gid = derive_group_id(umo)
    sid = str(event.get_sender_id() or "").strip() if callable(getattr(event, "get_sender_id", None)) else ""
    sname = str(event.get_sender_name() or "").strip() if callable(getattr(event, "get_sender_name", None)) else "群友"
    return umo, gid, sid, sname or "群友", bool(gid)


def _strip_cmd_prefix(event: Any) -> str:
    raw = str(getattr(event, "message_str", "") or "").strip()
    parts = raw.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


@register(
    "astrbot_plugin_dynamics_world",
    "ysyhlly",
    "群间世界与见闻 v2（统一角色时钟、世界书、地图天气、3D小屋、居民花园、明信片与多源见闻）",
    PLUGIN_VERSION,
)
class DynamicsWorldPlugin(Star):
    """Thin AstrBot Star wrapper registering World/Horizons commands & LLM tools over `DynamicsWorldRuntime`."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        self.runtime = DynamicsWorldRuntime(db_path=_resolve_data_dir(context) / "dynamics_world.db", config=self.config)

    async def initialize(self) -> None:
        self.runtime.catch_up_all_personas()
        self.runtime.start_heartbeat()

    async def terminate(self) -> None:
        self.runtime.dispose()

    # ---- World Chat Commands ----

    @filter.command("小屋", alias=["小屋帮助", "cabin_help"])
    async def cabin_help_command(self, event: AstrMessageEvent):
        yield event.plain_result(self.runtime.commands.cmd_cabin_help())

    @filter.command("世界手账", alias=["今日手账", "world_journal"])
    async def world_journal_command(self, event: AstrMessageEvent):
        yield event.plain_result(self.runtime.commands.cmd_world_journal())

    @filter.command("小屋实况", alias=["cabin"])
    async def cabin_postcard_command(self, event: AstrMessageEvent):
        umo, _, _, _, is_group = _event_meta(event)
        res = await self.runtime.commands.cmd_cabin_postcard(shot_hint=_strip_cmd_prefix(event), umo=umo, is_group=is_group)
        yield event.plain_result(res["text"])

    @filter.command("投递")
    async def cabin_deliver_command(self, event: AstrMessageEvent):
        _, _, sid, sname, is_group = _event_meta(event)
        yield event.plain_result(self.runtime.commands.cmd_cabin_deliver(text=_strip_cmd_prefix(event), sender_name=sname, sender_id=sid, is_group=is_group))

    @filter.command("浇水", alias=["water", "花园浇水"])
    async def cabin_water_command(self, event: AstrMessageEvent):
        _, _, _, sname, is_group = _event_meta(event)
        yield event.plain_result(self.runtime.commands.cmd_cabin_water(sender_name=sname, is_group=is_group))

    @filter.command("书架", alias=["bookshelf", "小屋书架"])
    async def cabin_bookshelf_command(self, event: AstrMessageEvent):
        yield event.plain_result(self.runtime.commands.cmd_cabin_bookshelf())

    @filter.command("探访")
    async def cabin_visit_command(self, event: AstrMessageEvent):
        _, _, _, _, is_group = _event_meta(event)
        yield event.plain_result(self.runtime.commands.cmd_cabin_visit(is_group=is_group))

    @filter.command("群间世界", alias=["dworld"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def world_admin_command(self, event: AstrMessageEvent):
        yield event.plain_result(self.runtime.commands.cmd_world_admin(text=_strip_cmd_prefix(event)))

    # ---- Horizons Chat Commands ----

    @filter.command("安利", alias=["anli", "推荐"])
    async def cmd_anli(self, event: AstrMessageEvent):
        _, gid, sid, sname, _ = _event_meta(event)
        yield event.plain_result(self.runtime.commands.cmd_anli(text=_strip_cmd_prefix(event), sender_id=sid, sender_name=sname, group_id=gid))

    @filter.command("见闻退订")
    async def cmd_opt_out_horizons(self, event: AstrMessageEvent):
        umo, gid, _, _, _ = _event_meta(event)
        yield event.plain_result(self.runtime.commands.cmd_horizons_opt_out(text=_strip_cmd_prefix(event), scope_key=umo or gid or "global"))

    @filter.command("见闻恢复")
    async def cmd_opt_in_horizons(self, event: AstrMessageEvent):
        umo, gid, _, _, _ = _event_meta(event)
        yield event.plain_result(self.runtime.commands.cmd_horizons_opt_in(text=_strip_cmd_prefix(event), scope_key=umo or gid or "global"))

    @filter.command("共读进度", alias=["共读", "reading_progress"])
    async def cmd_co_reading_progress(self, event: AstrMessageEvent):
        yield event.plain_result(self.runtime.commands.cmd_co_reading_progress(text=_strip_cmd_prefix(event)))

    # ---- World & Horizons LLM Tools ----

    @filter.llm_tool(name="get_dynamics_world_state")
    async def world_state_tool(self, event: AstrMessageEvent) -> str:
        """获取角色当前的群间世界状态、天气、今日日程、创作与花园概览。"""
        return self.runtime.commands.tool_get_world_state()

    @filter.llm_tool(name="deliver_cabin_mailbox")
    async def deliver_cabin_mailbox_tool(self, event: AstrMessageEvent, title: str, message: str = "") -> str:
        """将群友赠送的小礼物或包裹投递到角色小屋信箱并陈列为纪念品。

        Args:
            title(string): 礼物或包裹的名称。
            message(string): 可选的附言或说明。
        """
        _, _, _, sname, _ = _event_meta(event)
        return self.runtime.commands.tool_deliver_mailbox(title=title, message=message, sender_name=sname)

    @filter.llm_tool(name="visit_cabin_garden")
    async def visit_cabin_garden_tool(self, event: AstrMessageEvent, action: str = "inspect") -> str:
        """查看角色小屋院落花园的花圃菜畦生长状态，或进行浇水。

        Args:
            action(string): inspect 查看花园状态，water 为花圃菜畦浇水。
        """
        _, _, _, sname, _ = _event_meta(event)
        return self.runtime.commands.tool_visit_garden(action=action, actor=sname)

    @filter.llm_tool(name="capture_cabin_postcard")
    async def capture_cabin_postcard_tool(self, event: AstrMessageEvent, shot_hint: str = "") -> str:
        """拍摄一张当前角色小屋实况明信片并返回文字描述。

        Args:
            shot_hint(string): 可选的镜头视角提示，如 书桌、窗边、庭院。
        """
        return await self.runtime.commands.tool_capture_postcard(shot_hint=shot_hint)

    @filter.llm_tool(name="query_horizons_topics")
    async def query_horizons_topics_tool(self, event: AstrMessageEvent, query: str = "") -> str:
        """查询角色近期见闻阅读手记、阶段兴趣与可聊话题。

        Args:
            query(string): 可选的关键词过滤。
        """
        _, gid, _, _, _ = _event_meta(event)
        return self.runtime.commands.tool_query_horizons_topics(group_id=gid, query=query)

    @filter.llm_tool(name="recommend_horizon_content")
    async def recommend_horizon_content_tool(self, event: AstrMessageEvent, content: str) -> str:
        """将群友安利的链接、书名或视频主题加入角色的待阅读见闻队列。

        Args:
            content(string): 链接、书名或想安利的主题说明。
        """
        _, _, _, sname, _ = _event_meta(event)
        return self.runtime.commands.tool_recommend_horizon(content=content, sender_name=sname)


__all__ = ["DynamicsWorldPlugin", "DynamicsWorldRuntime"]
