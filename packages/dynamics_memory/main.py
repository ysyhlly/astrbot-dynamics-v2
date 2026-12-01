"""Thin AstrBot Star entrypoint for astrbot_plugin_dynamics_memory (v2 unified Memory + Learning + Chronicle)."""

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

from chat_dynamics.sdk import DynamicsHub  # noqa: E402

from .defaults import DEFAULT_CONFIG, PLUGIN_ID, PLUGIN_VERSION  # noqa: E402
from .services.runtime import DynamicsMemoryRuntime  # noqa: E402

try:
    from astrbot.api.event import AstrMessageEvent, filter  # type: ignore[import-not-found]
    from astrbot.api.star import Context, Star, StarTools, register  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - test/headless runtime without AstrBot
    AstrMessageEvent = Any  # type: ignore[misc,assignment]
    Context = Any  # type: ignore[misc,assignment]
    StarTools = None  # type: ignore[assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None) -> None:
            self.context = context

    class _FallbackFilter:
        @staticmethod
        def command(*_a: Any, **_kw: Any) -> Any:
            return lambda fn: fn

        @staticmethod
        def llm_tool(*_a: Any, **_kw: Any) -> Any:
            return lambda fn: fn

    filter = _FallbackFilter()  # type: ignore[assignment]

    def register(*_args: Any, **_kwargs: Any) -> Any:  # type: ignore[no-redef]
        return lambda cls: cls


ASTRBOT_PLUGIN_NAME = "astrbot_plugin_dynamics_memory"


def _resolve_db_path(config: dict[str, Any], data_dir: str | Path | None = None) -> Path:
    if data_dir is not None:
        base = Path(data_dir)
    elif StarTools is not None:
        base = Path(StarTools.get_data_dir(ASTRBOT_PLUGIN_NAME))
    else:
        base = Path.cwd() / "data" / PLUGIN_ID
    base.mkdir(parents=True, exist_ok=True)
    return base / str(config.get("db_filename", DEFAULT_CONFIG["db_filename"]))


def _event_umo(event: Any) -> str:
    return str(getattr(event, "unified_msg_origin", "") or "")


def _event_sender(event: Any) -> tuple[str, str]:
    sid_fn = getattr(event, "get_sender_id", None)
    name_fn = getattr(event, "get_sender_name", None)
    sid = str(sid_fn() if callable(sid_fn) else getattr(event, "sender_id", "") or "")
    sname = str(name_fn() if callable(name_fn) else getattr(event, "sender_name", "") or sid)
    return sid, sname


def _event_at_target(event: Any) -> str:
    msg_obj = getattr(event, "message_obj", None)
    bot_id = str(getattr(msg_obj, "self_id", "") or "")
    for seg in getattr(msg_obj, "message", None) or ():
        if type(seg).__name__.lower() == "at":
            uid = str(getattr(seg, "qq", "") or getattr(seg, "target_id", "") or "").strip()
            if uid and uid != "all" and uid != bot_id:
                return uid
    return ""


def _build_image_chain(event: Any, image_path: str, caption: str) -> Any:
    try:
        from astrbot.api.message_components import Image, Plain  # type: ignore[import-not-found]

        return event.chain_result([Image.fromFileSystem(image_path), Plain(f"\n{caption}")])
    except Exception:
        return event.plain_result(f"{caption}\n[图片: {image_path}]")


@register(
    ASTRBOT_PLUGIN_NAME,
    "ysyhlly",
    "群间记忆 v2：统一长期记忆、社交表达学习与群史记",
    PLUGIN_VERSION,
)
class DynamicsMemoryPlugin(Star):
    """Unified Memory + Learning + Chronicle plugin built strictly on chat_dynamics.sdk."""

    def __init__(
        self,
        context: Context = None,
        config: dict[str, Any] | None = None,
        *,
        hub: DynamicsHub | None = None,
        data_dir: str | Path | None = None,
    ) -> None:
        super().__init__(context)
        self.db_path = _resolve_db_path(config or {}, data_dir=data_dir)
        self.runtime = DynamicsMemoryRuntime(self.db_path, config, hub=hub)
        self.config = self.runtime.config
        self.store = self.runtime.store
        self.chronicle_store = self.runtime.chronicle_store
        self.relation_store = self.runtime.relation_store
        self.handle = self.runtime.handle
        self.recall_service = self.runtime.recall_service
        self.learning_service = self.runtime.learning_service
        self.chronicle_service = self.runtime.chronicle_service
        self.extraction_service = self.runtime.extraction_service
        self.commands = self.runtime.commands
        self._inflight_extractions = self.runtime._inflight_extractions

    # ---- Chat Commands (@filter.command) ----------------------------------

    @filter.command("记忆", alias={"记忆状态"})
    async def cmd_memory(self, event: AstrMessageEvent) -> Any:
        """查看当前群的记忆、证据、学习与群史统计。"""
        yield event.plain_result(await self.commands.cmd_memory_status(_event_umo(event)))

    @filter.command("搜索记忆", alias={"查记忆"})
    async def cmd_search_memory(self, event: AstrMessageEvent, query: str = "") -> Any:
        """按关键词混合召回当前群的长期记忆。"""
        yield event.plain_result(await self.commands.cmd_search_memory(_event_umo(event), query))

    @filter.command("遗忘", alias={"忘掉记忆"})
    async def cmd_forget(self, event: AstrMessageEvent, memory_id: str = "") -> Any:
        """按编号遗忘本会话中的指定记忆。"""
        yield event.plain_result(await self.commands.cmd_forget_memory(_event_umo(event), memory_id))

    @filter.command("学习状态", alias={"群关系"})
    async def cmd_learning_status(self, event: AstrMessageEvent, query: str = "") -> Any:
        """查看本群社交学习特征与成员互动亲密度榜单。"""
        yield event.plain_result(await self.commands.cmd_learning_status(_event_umo(event), query))

    @filter.command("关系图", alias={"群关系图"})
    async def cmd_relation_graph(self, event: AstrMessageEvent, target: str = "", top_n: str = "") -> Any:
        """渲染本群核心圈层关系图或 @指定成员 的个人关系星图。"""
        res = await self.commands.cmd_relation_graph(
            _event_umo(event), target=target, mentioned_id=_event_at_target(event), top_n_raw=top_n
        )
        if res.get("ok") and res.get("image_path"):
            yield _build_image_chain(event, str(res["image_path"]), str(res["text"]))
        else:
            yield event.plain_result(str(res.get("text") or "暂无法生成关系图。"))

    @filter.command("群史", alias={"群史记"})
    async def cmd_chronicle(self, event: AstrMessageEvent, style: str = "") -> Any:
        """查看最新或编纂本群的群史记卷宗。"""
        yield event.plain_result(await self.commands.cmd_chronicle(_event_umo(event), style=style))

    @filter.command("小传", alias={"列传", "人物传"})
    async def cmd_biography(self, event: AstrMessageEvent, target_id: str = "", style: str = "") -> Any:
        """查看自己或指定成员的小记/小传/列传人物传记。"""
        sid, sname = _event_sender(event)
        uid = target_id.strip() or sid
        yield event.plain_result(
            await self.commands.cmd_biography(_event_umo(event), uid, member_name=sname if uid == sid else "", style=style)
        )

    @filter.command("群梗", alias={"群文化"})
    async def cmd_culture(self, event: AstrMessageEvent, query: str = "") -> Any:
        """检索或浏览本群黑话与梗文化词典。"""
        yield event.plain_result(await self.commands.cmd_culture(_event_umo(event), query))

    @filter.command("那年今日")
    async def cmd_on_this_day(self, event: AstrMessageEvent) -> Any:
        """回顾群史记中的历史同日事件。"""
        yield event.plain_result(await self.commands.cmd_on_this_day(_event_umo(event)))

    @filter.command("隐私隐藏")
    async def cmd_privacy_hide(self, event: AstrMessageEvent) -> Any:
        """立即隐藏自己在本群的发言证据、关联记忆与传记。"""
        sid, _ = _event_sender(event)
        yield event.plain_result(await self.commands.cmd_privacy(_event_umo(event), sid, hide=True))

    @filter.command("隐私恢复")
    async def cmd_privacy_restore(self, event: AstrMessageEvent) -> Any:
        """恢复自己在本群的记忆与群史档案展示。"""
        sid, _ = _event_sender(event)
        yield event.plain_result(await self.commands.cmd_privacy(_event_umo(event), sid, hide=False))

    # ---- LLM Tools (@filter.llm_tool) -------------------------------------

    @filter.llm_tool(name="memory_recall")
    async def memory_recall(self, event: AstrMessageEvent, query: str, top_k: int = 5) -> dict[str, Any]:
        """按关键词或语义混合检索当前会话的长期记忆与原文证据。

        Args:
            query(string): 要回忆的主题、人物或事件关键词。
            top_k(number): 返回的最大记忆条数（1-10）。
        """
        return await self.commands.tool_recall_memory(_event_umo(event), query, top_k=top_k)

    @filter.llm_tool(name="memory_store")
    async def memory_store(
        self, event: AstrMessageEvent, content: str, atom_type: str = "factual", importance: float = 0.7
    ) -> dict[str, Any]:
        """主动记录一条值得长期保存的事实、偏好或计划记忆。

        Args:
            content(string): 简洁客观的记忆内容。
            atom_type(string): 记忆类型（factual/episodic/preference/relational/planned）。
            importance(number): 重要度（0.0-1.0）。
        """
        return await self.commands.tool_store_memory(_event_umo(event), content, atom_type=atom_type, importance=importance)

    @filter.llm_tool(name="query_group_social")
    async def query_group_social(self, event: AstrMessageEvent, member_id: str = "") -> dict[str, Any]:
        """查询当前群的成员社交关系、互动亲密度及学习特征。

        Args:
            member_id(string): 可选的成员 ID，留空返回全群主要互动关系。
        """
        return await self.commands.tool_query_group_social(_event_umo(event), member_id=member_id)

    @filter.llm_tool(name="query_group_chronicle")
    async def query_group_chronicle(
        self, event: AstrMessageEvent, query: str = "", kind: str = "culture"
    ) -> dict[str, Any]:
        """查询本群的群文化/梗词典、群史大事或指定成员传记。

        Args:
            query(string): 检索关键词或成员 ID。
            kind(string): 查询类别（culture/events/biography）。
        """
        return await self.commands.tool_query_group_chronicle(_event_umo(event), query=query, kind=kind)

    async def terminate(self) -> None:
        """Hot-reload / shutdown cleanup."""
        self.dispose()

    def dispose(self) -> None:
        """Atomically unregister all SDK hooks/slots/routes and close SQLite store."""
        self.runtime.dispose()
