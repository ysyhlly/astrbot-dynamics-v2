"""Thin AstrBot Star entrypoint for astrbot_plugin_game_wiki (Dynamics v2)."""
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
from .runtime import GameWikiRuntime

try:
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context, Star, StarTools, register
except ImportError:  # pragma: no cover - standalone / unit test runtime
    AstrMessageEvent = Any  # type: ignore[misc, assignment]
    Context = Any  # type: ignore[misc, assignment]

    class _FallbackFilter:
        @staticmethod
        def llm_tool(name: str = ""):
            return lambda fn: (setattr(fn, "_astrbot_llm_tool_name", name or fn.__name__) or fn)

        @staticmethod
        def command(name: str = ""):
            return lambda fn: (setattr(fn, "_astrbot_command_name", name or fn.__name__) or fn)

    filter = _FallbackFilter()  # type: ignore[assignment]
    Star = type("Star", (), {"__init__": lambda self, context=None: setattr(self, "context", context)})  # type: ignore[no-redef]
    StarTools = type("StarTools", (), {"get_data_dir": staticmethod(lambda name: Path(".") / "data" / name)})  # type: ignore[no-redef]
    register = lambda *_a, **_kw: (lambda cls: cls)  # type: ignore[no-redef]  # noqa: E731


def _suppress_llm(event: Any) -> None:
    if callable(fn := getattr(event, "should_call_llm", None)):
        fn(True)
    elif hasattr(event, "call_llm"):
        event.call_llm = True


def _plain(event: Any, text: str) -> Any:
    return event.plain_result(text) if callable(getattr(event, "plain_result", None)) else {"ok": True, "text": text}


@register(
    "astrbot_plugin_game_wiki",
    "ysyhlly",
    "群间游戏百科 v2，按游戏名、别名或 Steam AppID 查询已接入的 Wiki。",
    PLUGIN_VERSION,
)
class GameWikiPlugin(Star):
    """Thin AstrBot Star wrapper registering Wiki LLM tools and /wiki command over GameWikiRuntime."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        data_dir = Path(StarTools.get_data_dir("astrbot_plugin_game_wiki"))
        self.runtime = GameWikiRuntime(data_dir, self.config)

    async def initialize(self) -> None:
        self.runtime.start(register_sdk=True)

    async def terminate(self) -> None:
        await self.runtime.astop()

    @filter.command("wiki")
    async def cmd_wiki(self, event: AstrMessageEvent, args: str = ""):
        """手动查询游戏 Wiki：/wiki <游戏> <关键词> 或 /wiki 列表"""
        _suppress_llm(event)
        try:
            yield await self._wiki_result(event, args)
        finally:
            if callable(stop := getattr(event, "stop_event", None)):
                stop()

    async def _wiki_result(self, event: AstrMessageEvent, args: str) -> Any:
        raw = str(getattr(event, "message_str", "") or "").strip()
        parts = raw.split(None, 1) if raw else []
        arg_str = parts[1].strip() if len(parts) > 1 else str(args or "").strip()
        game, query = self.runtime.service.split_command(arg_str)
        if not game or game.lower() in {"list", "列表", "帮助", "help"}:
            lines = ["📚 群间游戏百科支持以下游戏（用法：/wiki <游戏> <关键词>）："]
            for g in self.runtime.service.all_games():
                lines.append(f"• {g.name}（别名：{' / '.join(g.aliases[:4])}）")
            if not self.runtime.service.all_games():
                lines.append("当前未启用内置游戏，也没有自定义游戏。请在游戏百科页添加游戏和 Wiki 网址。")
            return _plain(event, "\n".join(lines))
        if not query:
            return _plain(event, "用法：/wiki <游戏名或别名> <条目关键词>，例如 /wiki 鸭科夫 地窖钥匙 或 /wiki 终末地 管理员")
        res = await self.runtime.service.search(game, query, limit=5)
        if not res.get("ok"):
            return _plain(event, str(res.get("error") or "查询失败"))
        hits = res.get("hits") or []
        if not hits:
            return _plain(event, f"未在「{res.get('game_name')}」找到与「{query}」相关的条目，可以试试物品名或任务名。")
        lines = [f"📖 [{res.get('game_name')}]「{res.get('matched_query') or query}」检索结果："]
        if res.get("stale"):
            lines.append("部分结果来自过期缓存，请核对最新信息。")
        for idx, h in enumerate(hits, start=1):
            label = h.get("display_name") or h.get("title")
            snip = f" — {h['snippet'][:90]}" if h.get("snippet") else ""
            lines.append(f"{idx}. {label}{snip}\n   {h.get('url', '')}")
        return _plain(event, "\n".join(lines))

    @filter.llm_tool(name="wiki_list_sources")
    async def wiki_list_sources(self, event: AstrMessageEvent) -> dict[str, Any]:
        """列出群间游戏百科当前支持的所有游戏、识别别名、数据源链路（含中英 Wiki / Liquipedia 电竞 / Spire Codex）与缓存统计。"""
        _ = event
        return self.runtime.service.list_sources()

    @filter.llm_tool(name="wiki_search")
    async def wiki_search(
        self,
        event: AstrMessageEvent,
        game: str,
        query: str,
        limit: int = 8,
        lang: str = "auto",
        include_esports: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """在指定游戏的官方/社区 Wiki 搜索条目，自动优先中文主源并在不足时回退英文或 Liquipedia 电竞源。

        Args:
            game (str): 游戏名、别名或 Steam AppID，可调用 wiki_list_sources 查看已接入的游戏。
            query (str): 搜索关键词（支持中英文角色名、干员、特工、武器、卡牌、遗物、合成、怪物、战队选手等）。优先传条目名，如“J-Lab一级凭证”“任务/信号塔”。查询数值、位置或获取方式时用 wiki_get_page 读取命中条目。
            limit (int): 返回条数上限（1-20，默认 8）。
            lang (str): 语言偏好：auto（默认，中文优先并自动回退英文）、zh、en。
            include_esports (bool): 查 CS/无畏契约职业赛事、战队、选手时设为 true 以优先查 Liquipedia。
            force_refresh (bool): 是否忽略本地缓存强制实时拉取（查每日密码或刚更新内容时可设为 true）。
        """
        _ = event
        return await self.runtime.service.search(
            game,
            query,
            limit=limit,
            lang=lang,
            include_esports=include_esports,
            force_refresh=force_refresh,
        )

    @filter.llm_tool(name="wiki_get_page")
    async def wiki_get_page(
        self,
        event: AstrMessageEvent,
        game: str,
        title: str,
        source_id: str = "",
        section: str = "",
        max_chars: int = 0,
        include_esports: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """读取指定游戏 Wiki 条目的清洗后 Markdown 内容（含 Infobox 属性表、数值表格与完整章节目录 TOC），支持按章节精读。

        Args:
            game (str): 游戏名或简称（同 wiki_search）。
            title (str): 条目精确标题（建议来自 wiki_search 返回的 title，如“红石粉”、“能天使”、“cards:ONE_FOR_ALL”；也支持自动模糊解析）。
            source_id (str): 默认留空以便自动选择可用来源。仅需指定站点时传 wiki_search 返回的 source_id。
            section (str): 可选章节编号或章节标题关键词（例如“技能”、“合成”、“3”），用于精读长页面的特定章节。
            max_chars (int): 可选正文最大字符数（0 表示使用默认 6000，最高 20000）。
            include_esports (bool): 读取 CS/无畏契约职业选手或赛事页面时可设为 true。
            force_refresh (bool): 是否绕过本地缓存强制拉取最新页面。
        """
        _ = event
        return await self.runtime.service.get_page(
            game,
            title,
            source_id=source_id,
            section=section,
            max_chars=max_chars,
            include_esports=include_esports,
            force_refresh=force_refresh,
        )


__all__ = ["GameWikiPlugin", "GameWikiRuntime"]
