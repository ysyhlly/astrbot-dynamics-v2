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
from .services.delivery import send_direct
from .services.html_renderer import is_http_url

logger = logging.getLogger("steam_monitor.main")

try:
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.message_components import Image, Plain
    from astrbot.api.star import Context, Star, StarTools, register
except ImportError:  # pragma: no cover - standalone / unit test runtime
    AstrMessageEvent = Any  # type: ignore[misc, assignment]
    MessageChain = Image = Plain = None  # type: ignore[assignment]
    Context = Any  # type: ignore[misc, assignment]

    class _FallbackFilter:
        llm_tool = staticmethod(lambda name="": lambda fn: (setattr(fn, "_astrbot_llm_tool_name", name or fn.__name__) or fn))
        command = staticmethod(lambda name="": lambda fn: (setattr(fn, "_astrbot_command_name", name or fn.__name__) or fn))

    filter = _FallbackFilter()  # type: ignore[assignment]
    Star = type("Star", (), {"__init__": lambda self, context=None: setattr(self, "context", context)})  # type: ignore[no-redef]
    StarTools = type("StarTools", (), {"get_data_dir": staticmethod(lambda name: Path(".") / "data" / name)})  # type: ignore[no-redef]
    register = lambda *_a, **_kw: (lambda cls: cls)  # type: ignore[no-redef]  # noqa: E731


def _is_admin_event(event: Any) -> bool:
    if callable(checker := getattr(event, "is_admin", None)):
        try:
            return bool(checker())
        except Exception:
            return False
    return str(getattr(event, "role", "") or "").lower() in {"admin", "owner", "superuser"}


def _suppress_llm(event: Any) -> None:
    if callable(fn := getattr(event, "should_call_llm", None)):
        fn(True)
    elif hasattr(event, "call_llm"):
        event.call_llm = True


def _stop_event(event: Any) -> None:
    _suppress_llm(event)
    if callable(stop := getattr(event, "stop_event", None)):
        stop()


def _reply(event: Any, res: dict[str, Any]) -> Any:
    _suppress_llm(event)
    img_ref = str(res.get("image_ref") or res.get("image_path") or "").strip()
    if img_ref and (is_http_url(img_ref) or Path(img_ref).is_file()):
        if callable(getattr(event, "image_result", None)):
            return event.image_result(img_ref)
        if Image is not None and callable(getattr(event, "chain_result", None)):
            comp = Image.fromURL(img_ref) if is_http_url(img_ref) else Image.fromFileSystem(img_ref)
            return event.chain_result([comp])
    if callable(getattr(event, "plain_result", None)):
        return event.plain_result(str(res.get("text") or ""))
    return res


async def _build_image_component(image_ref: Path | str | None) -> Any:
    ref = str(image_ref or "").strip() if image_ref is not None and Image is not None else ""
    if not ref:
        return None
    if is_http_url(ref):
        return Image.fromURL(ref)
    return Image.fromFileSystem(ref) if await asyncio.to_thread(Path(ref).is_file) else None


def _extract_after_cmd(event: Any, fallback: str = "") -> str:
    raw = str(getattr(event, "message_str", "") or "").strip()
    parts = raw.split(None, 1) if raw else []
    return parts[1].strip() if len(parts) > 1 else str(fallback or "").strip()


def _event_ids(event: Any) -> tuple[str, str, str]:
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()

    def _safe(attr: str) -> str:
        try:
            return str(fn() or "").strip() if callable(fn := getattr(event, attr, None)) else ""
        except Exception:
            return ""

    return umo, _safe("get_group_id"), _safe("get_sender_id")


@register(
    "astrbot_plugin_steam_monitor",
    "ysyhlly",
    "群间 Steam 监控 v2：玩家在线/游玩状态轮询、防抖上下线推送、成就追踪、商店/游戏库查询与群聊上下文感知。",
    PLUGIN_VERSION,
)
class SteamMonitorPlugin(Star):
    """Thin AstrBot Star plugin delegating lifecycle, commands, LLM tools, and REST API to SteamMonitorRuntime."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        data_dir = Path(StarTools.get_data_dir("astrbot_plugin_steam_monitor"))
        html_render_fn = getattr(self, "html_render", None)
        self.runtime = SteamMonitorRuntime(
            data_dir,
            self.config,
            send_callback=self._send_direct_notification,
            html_render_fn=html_render_fn if callable(html_render_fn) else None,
        )

    async def _send_direct_notification(self, target_umo: str, text: str, image_ref: Path | str | None) -> Any:
        sender = getattr(self.context, "send_message", None)
        if not callable(sender) or not target_umo:
            return False
        message: Any = text
        if MessageChain is not None and Plain is not None:
            comps: list[Any] = [Plain(text)] if text else []
            if (img_comp := await _build_image_component(image_ref)) is not None:
                comps.append(img_comp)
            message = MessageChain(comps) if comps else None
        return await send_direct(sender, target_umo, message) if message else False

    async def _send_notification(self, target_umo: str, text: str, image_ref: Path | str | None) -> None:
        rt = getattr(self, "runtime", None)
        if rt is not None and await rt.try_dispatch_outreach(target_umo, text, image_ref):
            return
        await self._send_direct_notification(target_umo, text, image_ref)

    async def initialize(self) -> None:
        self.runtime.start(start_poller=True)

    async def terminate(self) -> None:
        await self.runtime.astop()

    @filter.command("steam")
    async def cmd_steam(self, event: AstrMessageEvent, args: str = ""):
        _suppress_llm(event)
        try:
            res = await self.runtime.commands.dispatch(event, _extract_after_cmd(event, args), is_admin=_is_admin_event(event))
            yield _reply(event, res)
        finally:
            _stop_event(event)

    @filter.command("steamwho")
    async def cmd_steam_who(self, event: AstrMessageEvent, target: str = ""):
        _suppress_llm(event)
        try:
            res = await self.runtime.commands.cmd_status(event, _extract_after_cmd(event, target))
            yield _reply(event, res)
        finally:
            _stop_event(event)

    @filter.llm_tool(name="query_steam_playing")
    async def query_steam_playing(self, event: AstrMessageEvent, include_all: bool = False) -> dict[str, Any]:
        """查询当前群聊正在游玩 Steam 游戏的绑定群友、游戏名称、已玩时长与近期记录。

        Args:
            include_all (bool): 是否查询全局所有群的正在游玩玩家（仅管理员有效，非管理员固定仅查询当前群聊）。
        """
        umo, gid, _ = _event_ids(event)
        is_admin = _is_admin_event(event)
        return await self.runtime.commands.tool_query_steam_playing(
            group_id=gid, umo=umo, include_all=bool(include_all) and is_admin, is_admin=is_admin
        )

    @filter.llm_tool(name="steam_search_games")
    async def steam_search_games(self, event: AstrMessageEvent, query: str, country_code: str = "", limit: int = 8) -> dict[str, Any]:
        """在 Steam 商店搜索游戏，获取 AppID、中文名、当前价格与折扣。

        Args:
            query (str): 游戏名称或关键词（支持中英文）。
            country_code (str): 可选国家/地区代码（如 CN、US、HK、JP），留空使用默认国区。
            limit (int): 返回条数上限（1-20，默认 8）。
        """
        _ = event
        return await self.runtime.library.search_store(query, country_code=country_code, limit=limit)

    @filter.llm_tool(name="steam_get_game_details")
    async def steam_get_game_details(self, event: AstrMessageEvent, game: str, country_code: str = "") -> dict[str, Any]:
        """查询 Steam 游戏详情：价格折扣、当前在线人数、好评率、开发商、联机特性与中文简介。

        Args:
            game (str): 游戏名称（支持中英文/别名如 cs2、吉星派对、三角洲行动、杀戮尖塔2、泰拉瑞亚）或 Steam AppID。
            country_code (str): 可选地区代码（如 CN、US），留空默认国区。
        """
        _ = event
        return await self.runtime.library.get_game_details(game, country_code=country_code)

    @filter.llm_tool(name="steam_get_game_news")
    async def steam_get_game_news(self, event: AstrMessageEvent, game: str, count: int = 5) -> dict[str, Any]:
        """获取指定 Steam 游戏的最新官方更新公告、补丁说明（Patch Notes）与版本动态。

        Args:
            game (str): 游戏名称、别名或 Steam AppID。
            count (int): 返回公告数量（1-10，默认 5）。
        """
        _ = event
        return await self.runtime.library.get_game_news(game, count=count)

    @filter.llm_tool(name="steam_get_player_library")
    async def steam_get_player_library(
        self, event: AstrMessageEvent, target: str = "", query: str = "", limit: int = 20, sort_by: str = "playtime"
    ) -> dict[str, Any]:
        """查询指定群友或自己的 Steam 在线状态、近期常玩及已购游戏库时长排行。

        Args:
            target (str): 留空或填“我”查发言人自己；也可填群友昵称、QQ 号、SteamID64、好友码或主页链接。
            query (str): 可选按游戏名关键词过滤库存（如“泰拉”或“Counter-Strike”）。
            limit (int): 返回游戏条数上限（1-50，默认 20）。
            sort_by (str): 排序方式，可选 playtime（总时长）或 recent（近两周时长）。
        """
        umo, gid, sid = _event_ids(event)
        return await self.runtime.library.get_player_library(
            target, group_id=gid, umo=umo, sender_id=sid, query=query, limit=limit, sort_by=sort_by
        )

    @filter.llm_tool(name="steam_find_common_games")
    async def steam_find_common_games(self, event: AstrMessageEvent, targets: str = "", limit: int = 20) -> dict[str, Any]:
        """对比多位群友的 Steam 游戏库，找出共同拥有的游戏用于群聊开黑选游。

        Args:
            targets (str): 用逗号或空格分隔的群友列表（如“我,张三”或昵称/QQ号/SteamID）；留空或填“本群”则对比本群已绑定玩家。
            limit (int): 返回共同游戏条数上限（1-50，默认 20）。
        """
        umo, gid, sid = _event_ids(event)
        return await self.runtime.library.find_common_games(targets, group_id=gid, umo=umo, sender_id=sid, limit=limit)


__all__ = ["SteamMonitorPlugin", "SteamMonitorRuntime"]
