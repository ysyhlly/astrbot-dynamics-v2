"""Thin AstrBot Star entrypoint for Dynamics World & Horizons v2 (commands, LLM tools, lifecycle)."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

if "chat_dynamics.sdk" not in sys.modules:
    try:
        importlib.import_module("data.plugins.astrbot_plugin_chat_dynamics.sdk")
    except ImportError:
        pass

from .defaults import PLUGIN_VERSION  # noqa: E402
from .runtime import DynamicsWorldRuntime, derive_group_id  # noqa: E402
from .services.commands_tools import (  # noqa: E402
    cmd_plain,
    resolve_world_event_meta,
    snapshot_reply,
    stop_event,
    strip_cmd_prefix,
    suppress_llm,
)

try:
    from astrbot.api.event import AstrMessageEvent, filter  # type: ignore
    from astrbot.api.star import Context, Star, StarTools, register  # type: ignore
except Exception:  # pragma: no cover - headless test / SDK-only mode
    AstrMessageEvent = Context = Any  # type: ignore
    StarTools = None  # type: ignore

    class _DummyFilter:
        PermissionType = type("PermissionType", (), {"ADMIN": "admin"})
        command = llm_tool = permission_type = staticmethod(lambda *_a, **_kw: (lambda fn: fn))

    filter = _DummyFilter()  # type: ignore

    class Star:  # type: ignore
        def __init__(self, context: Any = None, config: dict[str, Any] | None = None) -> None:
            self.context, self.config = context, config or {}

    register = lambda *_a, **_kw: (lambda cls: cls)  # type: ignore  # noqa: E731


def _resolve_data_dir(context: Any) -> Path:
    if StarTools is not None and callable(getattr(StarTools, "get_data_dir", None)):
        return Path(StarTools.get_data_dir("astrbot_plugin_dynamics_world"))
    getter = getattr(context, "get_plugin_data_dir", None)
    return Path(getter()) if callable(getter) else Path.cwd() / "data" / "plugin_data" / "astrbot_plugin_dynamics_world"


@register("astrbot_plugin_dynamics_world", "ysyhlly", "群间世界与见闻 v2（现实地理与天气、统一生活状态、抉择反哺、随手拍与多源见闻）", PLUGIN_VERSION)
class DynamicsWorldPlugin(Star):
    """Thin AstrBot Star wrapper registering World/Horizons commands & natural LLM tools over `DynamicsWorldRuntime`."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        self.runtime = DynamicsWorldRuntime(db_path=_resolve_data_dir(context) / "dynamics_world.db", config=self.config)

    async def initialize(self) -> None:
        self.runtime.catch_up_all_personas()
        self.runtime.start_heartbeat()

    async def terminate(self) -> None:
        self.runtime.dispose()

    async def _meta(self, event: Any) -> tuple[str, str, str, str, bool, str, bool]:
        return await resolve_world_event_meta(self.context, event, derive_group_id)

    def _legacy_enabled(self) -> bool:
        return bool(self.runtime.config_service.effective().get("legacy_cabin_commands_enabled", False))

    async def _yield_plain(self, event: Any, builder: Callable[[tuple[str, str, str, str, bool, str, bool]], str], *, legacy: bool = False):
        m = await self._meta(event)
        if legacy and m[4] and not self._legacy_enabled():
            return
        suppress_llm(event)
        try:
            yield cmd_plain(event, builder(m))
        finally:
            stop_event(event)

    # ---- Primary Commands ----

    @filter.command("世界手账", alias=["今日手账", "world_journal"])
    async def world_journal_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_world_journal(persona_id=m[5])):
            yield res

    @filter.command("随手拍", alias=["小屋实况", "cabin", "snapshot"])
    async def life_snapshot_command(self, event: AstrMessageEvent):
        suppress_llm(event)
        try:
            umo, _, sid, _, is_group, pid, _ = await self._meta(event)
            res = await self.runtime.commands.cmd_life_snapshot(
                persona_id=pid, shot_hint=strip_cmd_prefix(event), umo=umo, sender_id=sid, is_group=is_group,
            )
            yield snapshot_reply(event, res, self.runtime.store.db_path.parent)
        finally:
            stop_event(event)

    cabin_postcard_command = life_snapshot_command

    @filter.command("书架", alias=["bookshelf", "小屋书架"])
    async def cabin_bookshelf_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_cabin_bookshelf(persona_id=m[5], umo=m[0], group_id=m[1], sender_id=m[2])):
            yield res

    @filter.command("群间世界", alias=["dworld"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def world_admin_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_world_admin(text=strip_cmd_prefix(event), persona_id=m[5])):
            yield res

    @filter.command("安利", alias=["anli", "推荐"])
    async def cmd_anli(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_anli(text=strip_cmd_prefix(event), umo=m[0], sender_id=m[2], sender_name=m[3], group_id=m[1], persona_id=m[5])):
            yield res

    @filter.command("见闻退订")
    async def cmd_opt_out_horizons(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_horizons_opt_out(text=strip_cmd_prefix(event), scope_key=m[0] or m[1] or "global", is_admin=m[6])):
            yield res

    @filter.command("见闻恢复")
    async def cmd_opt_in_horizons(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_horizons_opt_in(text=strip_cmd_prefix(event), scope_key=m[0] or m[1] or "global", is_admin=m[6])):
            yield res

    @filter.command("共读进度", alias=["共读", "reading_progress"])
    async def cmd_co_reading_progress(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_co_reading_progress(text=strip_cmd_prefix(event), persona_id=m[5], is_admin=m[6])):
            yield res

    # ---- Legacy Cabin Commands (default False) ----

    @filter.command("小屋", alias=["小屋帮助", "cabin_help"])
    async def cabin_help_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_cabin_help(is_group=m[4]), legacy=True):
            yield res

    @filter.command("投递")
    async def cabin_deliver_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_cabin_deliver(text=strip_cmd_prefix(event), umo=m[0], sender_name=m[3], sender_id=m[2], persona_id=m[5], is_group=m[4], is_admin=m[6]), legacy=True):
            yield res

    @filter.command("浇水", alias=["water", "花园浇水"])
    async def cabin_water_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_cabin_water(sender_name=m[3], persona_id=m[5], is_group=m[4], is_admin=m[6]), legacy=True):
            yield res

    @filter.command("探访")
    async def cabin_visit_command(self, event: AstrMessageEvent):
        async for res in self._yield_plain(event, lambda m: self.runtime.commands.cmd_cabin_visit(persona_id=m[5], is_group=m[4]), legacy=True):
            yield res

    # ---- Natural LLM Tools ----

    @filter.llm_tool(name="get_dynamics_world_state")
    async def world_state_tool(self, event: AstrMessageEvent) -> str:
        """获取角色当前位置（居家房间或真实城市地点）、天气、路况、今日日程、随身物件与近况。"""
        m = await self._meta(event)
        return self.runtime.commands.tool_get_world_state(persona_id=m[5], umo=m[0], sender_id=m[2])

    @filter.llm_tool(name="receive_gift_or_item")
    async def receive_gift_or_item_tool(self, event: AstrMessageEvent, title: str, message: str = "") -> str:
        """记录群友在聊天中送给角色的小礼物或身边物件。

        Args:
            title(string): 礼物或物品的名称。
            message(string): 可选的附言或说明。
        """
        m = await self._meta(event)
        return self.runtime.commands.tool_receive_gift_or_item(umo=m[0], title=title, message=message, sender_name=m[3], sender_id=m[2], persona_id=m[5])

    deliver_cabin_mailbox_tool = receive_gift_or_item_tool

    @filter.llm_tool(name="take_life_snapshot")
    async def take_life_snapshot_tool(self, event: AstrMessageEvent, shot_hint: str = "") -> str:
        """拍摄一张角色日常照片，成功时随本轮群间回复发送。仅在对方想看照片时使用一次。

        Args:
            shot_hint(string): 镜头重点，如日常穿搭、窗外雨景、书桌一角。只描述画面，不含聊天记录或群友信息。
        """
        m = await self._meta(event)
        return await self.runtime.commands.tool_take_life_snapshot(shot_hint=shot_hint, persona_id=m[5], umo=m[0], sender_id=m[2])

    capture_cabin_postcard_tool = take_life_snapshot_tool

    @filter.llm_tool(name="explore_nearby_places")
    async def explore_nearby_places_tool(self, event: AstrMessageEvent, query: str = "", kind: str = "") -> str:
        """查询角色所在城市周边的真实咖啡馆、书店、公园、餐厅等常去地点与实时路况。

        Args:
            query(string): 可选的关键词过滤，如 咖啡、书店、公园、吃的。
            kind(string): 可选的地点类型，如 cafe、bookstore、park、restaurant。
        """
        m = await self._meta(event)
        return self.runtime.commands.tool_explore_nearby_places(query=query, kind=kind, persona_id=m[5])

    @filter.llm_tool(name="manage_home_or_hobby")
    async def manage_home_or_hobby_tool(self, event: AstrMessageEvent, action: str = "inspect", target: str = "") -> str:
        """查看或切换居家房间、拿取/放下随身物品，或在启用园艺/料理爱好时照料花草、做饭泡茶。

        Args:
            action(string): inspect_home/enter/take/put/depart/return_home 或 inspect/water/cook。
            target(string): 可选目标（房间名、物品名、外出地点或料理名）。
        """
        m = await self._meta(event)
        return self.runtime.commands.tool_manage_home_or_hobby(action=action, target=target, actor=m[3], persona_id=m[5])

    visit_cabin_garden_tool = manage_home_or_hobby_tool

    @filter.llm_tool(name="query_horizons_topics")
    async def query_horizons_topics_tool(self, event: AstrMessageEvent, query: str = "") -> str:
        """查询角色近期见闻阅读手记、阶段兴趣与可聊话题。

        Args:
            query(string): 可选的关键词过滤。
        """
        m = await self._meta(event)
        return self.runtime.commands.tool_query_horizons_topics(umo=m[0], sender_id=m[2], persona_id=m[5], group_id=m[1], query=query)

    @filter.llm_tool(name="recommend_horizon_content")
    async def recommend_horizon_content_tool(self, event: AstrMessageEvent, content: str) -> str:
        """将群友安利的链接、书名或视频主题加入角色的待阅读见闻队列。

        Args:
            content(string): 链接、书名或想安利的主题说明。
        """
        m = await self._meta(event)
        return self.runtime.commands.tool_recommend_horizon(umo=m[0], content=content, sender_name=m[3], sender_id=m[2], group_id=m[1], persona_id=m[5])


__all__ = ["DynamicsWorldPlugin", "DynamicsWorldRuntime"]
