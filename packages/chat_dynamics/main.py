"""Thin AstrBot Star entrypoint for Chat Dynamics v2 Core (Filter-First)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any

from . import PLUGIN_ID, PLUGIN_VERSION
from .api import ASTRBOT_PLUGIN_NAME, CoreWebHost
from .defaults import DEFAULT_IDLE_TICK_INTERVAL
from .models import CoreConfig, ParticipationDecision
from .sdk import ReplyContext, register_extension
from .services import CoreDialogueScheduler
from .services import host_adapter as ha
from .services.command_guard import is_command_event, resolve_display_text, stop_command_event
from .services.commands import handle_dynamics_admin, handle_dynamics_stop, handle_qunjian_command, handle_qunjian_help
from .services.console_ops import _sync_runtime_tuning, load_full_core_config
from .services.image_context import INSPECT_IMAGES_TOOL_NAME, execute_inspect_recent_images
from .services.jev_adapter import load_closure_jev_evaluator
from .store import CoreSessionStore, RecentImageStore, TokenUsageStore

try:
    from astrbot.api import logger as astr_logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context, Star

    _HAS_ASTRBOT = True
except ImportError:
    astr_logger = logging.getLogger("chat_dynamics")
    _HAS_ASTRBOT = False
    AstrMessageEvent = Any  # type: ignore[misc,assignment]
    Context = Any  # type: ignore[misc,assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None, config: Any = None) -> None:
            self.context, self.config = context, config or {}

    class _FallbackFilter:
        class EventMessageType:
            ALL = "ALL"
        event_message_type = staticmethod(lambda *_a, **_kw: (lambda fn: fn))
        command = staticmethod(lambda *_a, **_kw: (lambda fn: fn))
        llm_tool = staticmethod(lambda name="": (lambda fn: (setattr(fn, "_astrbot_llm_tool_name", name or fn.__name__) or fn)))

    filter = _FallbackFilter()  # type: ignore[assignment]


class ChatDynamicsPlugin(Star):
    """Core plugin: Filter-First group chat scheduling, chat commands, and SDK v2 host."""

    def __init__(
        self,
        context: Context,
        config: dict[str, Any] | None = None,
        *,
        data_dir: str | Path | None = None,
        idle_tick_interval: float = DEFAULT_IDLE_TICK_INTERVAL,
    ) -> None:
        super().__init__(context)
        self.context = context
        self.raw_config = dict(config or {})
        self.core_config = CoreConfig.from_mapping(self.raw_config)

        base_dir = Path(data_dir) if data_dir is not None else self._resolve_data_dir(context)
        self.store = CoreSessionStore(base_dir / "chat_dynamics.db")
        self.store.init()
        self.token_store = TokenUsageStore(self.store)
        self.image_store = RecentImageStore(self.store, cache_dir=base_dir / "image_cache")
        self.handle = register_extension(
            PLUGIN_ID, PLUGIN_VERSION, title="群间 · Chat Dynamics",
            description="群间核心对话调度引擎与 SDK v2 宿主", official=True, api_prefix="/api/dynamics/core",
        )
        self.handle.hub.llm.set_usage_listener(self.token_store.record)
        self.scheduler = CoreDialogueScheduler(
            handle=self.handle, config=self.core_config, store=self.store, image_store=self.image_store,
            reply_generator=self._generate_host_reply, segment_sender=self._send_host_segment,
        )
        ha.bind_host_llm_gateway(self.context, self.handle.llm, lambda: self.scheduler.config, budget=self.scheduler.budget)
        ha.bind_host_jev_evaluator(self.context, self.scheduler.decider, lambda: self.scheduler.config, usage_recorder=self.token_store.record)
        self.scheduler.decider.bind_closure_jev_evaluator(load_closure_jev_evaluator(base_dir, context))
        _sync_runtime_tuning(self.scheduler, load_full_core_config(self.scheduler))
        self.web_host = CoreWebHost(handle=self.handle, scheduler=self.scheduler, store=self.store, context=context, token_store=self.token_store)
        self.web_host.mount_on_astrbot(context)
        self._idle_interval, self._idle_task = max(0.01, float(idle_tick_interval)), None
        self._start_idle_pump()
        cfg = self.scheduler.config
        if cfg.enable and not cfg.takeover_all and not cfg.takeover_groups and not cfg.private_chat_enabled:
            astr_logger.info("群间核心已启用但当前未配置任何接管群/私聊范围；可在群内发送 /dynamics on 或在控制面板开启接管。")

    async def initialize(self) -> None:
        """AstrBot Star async startup hook: guarantees background idle heartbeat starts on boot."""
        self._start_idle_pump()

    @staticmethod
    def _resolve_data_dir(context: Any) -> Path:
        with contextlib.suppress(Exception):
            from astrbot.api.star import StarTools

            if callable(get_dir := getattr(StarTools, "get_data_dir", None)):
                return Path(get_dir(ASTRBOT_PLUGIN_NAME))
        with contextlib.suppress(Exception):
            if callable(getter := getattr(context, "get_data_dir", None)):
                return Path(getter()) / PLUGIN_ID
        return Path.cwd() / "data" / PLUGIN_ID

    def _start_idle_pump(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = loop.create_task(self._idle_loop(), name="chat-dynamics-idle")

    async def _idle_loop(self) -> None:
        first_delay = min(3.0, self._idle_interval)
        while True:
            await asyncio.sleep(first_delay)
            first_delay = self._idle_interval
            try:
                persona_id, _ = await ha.resolve_persona(self.context, "")
                await self.scheduler.tick_idle(default_persona_id=persona_id or "default")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                astr_logger.warning("Idle tick failed: %s", exc)

    async def _generate_host_reply(self, ctx: ReplyContext, _decision: ParticipationDecision) -> str:
        eff_pid = self.scheduler.resolve_reply_provider_id(is_private=bool(ctx.extra.get("is_private")) or not ctx.group_id)
        cfg = self.scheduler.config
        return await ha.generate_host_reply(
            self.context, self.handle.llm, ctx, configured_provider_id=eff_pid,
            timeout=float(self.scheduler.runtime_tuning.get("reply_timeout", 60.0)),
            history_messages=int(getattr(cfg, "reply_history_messages", 30)),
            quote_max_chars=int(getattr(cfg, "quote_max_chars", 800)),
            host_history_messages=int(getattr(cfg, "host_history_messages", 20)),
        )

    async def _send_host_segment(self, umo: str, _group_id: str, text: str, meta: dict[str, Any]) -> list[str]:
        d = meta if isinstance(meta, dict) else {}
        return await ha.send_segment_with_attachments(self.context, umo, text, d.get("attachments"), reply_to_msg_id=str(d.get("reply_to_msg_id") or ""))

    @staticmethod
    async def _reply_plain(event: Any, text: str) -> Any:
        ha.suppress_native_llm(event, allow_stop_fallback=False)
        plain_fn = getattr(event, "plain_result", None)
        return plain_fn(text) if callable(plain_fn) else text

    @filter.command("群间")
    async def cmd_qunjian(self, event: AstrMessageEvent, subcommand: str = "") -> Any:
        """查看群间状态卡或管理员自检报告（/群间 [自检]）。"""
        yield await self._reply_plain(event, await handle_qunjian_command(self.scheduler, self.token_store, event, subcommand))
        stop_command_event(event)

    @filter.command("群间帮助")
    async def cmd_qunjian_help(self, event: AstrMessageEvent) -> Any:
        """查看群间帮助与指令说明。"""
        yield await self._reply_plain(event, await handle_qunjian_help(self.scheduler, event))
        stop_command_event(event)

    @filter.command("dynamics_stop")
    async def cmd_dynamics_stop(self, event: AstrMessageEvent) -> Any:
        """停止当前成员尚未发送的待发队列。"""
        yield await self._reply_plain(event, await handle_dynamics_stop(self.scheduler, event))
        stop_command_event(event)

    @filter.command("dynamics")
    async def cmd_dynamics(self, event: AstrMessageEvent, action: str = "status", param: str = "") -> Any:
        """管理员指令：/dynamics status|why|on|off|presence|shadow|cool|uncool|reset。"""
        yield await self._reply_plain(event, await handle_dynamics_admin(self.scheduler, self.token_store, event, action, param))
        stop_command_event(event)

    @filter.llm_tool(name=INSPECT_IMAGES_TOOL_NAME)
    async def inspect_recent_images(
        self, event: AstrMessageEvent, image_ids: list[str] | None = None, sender_name: str = "", limit: int = 2
    ) -> Any:
        """查看当前群聊/私聊中未自动附带的近期历史图片原图（只读）。

        Args:
            image_ids(array): 可选，上文 [图片 id=...] 中标出的图片 ID 列表。
            sender_name(string): 可选，按发言人昵称或 QQ 号筛选近期图片。
            limit(number): 返回图片张数上限（1-4，默认 2）。
        """
        return await execute_inspect_recent_images(
            self.scheduler, self.image_store, event, image_ids=image_ids, sender_name=sender_name, limit=limit
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """Filter-First scoped ingress suppressing only default LLM replies."""
        self._start_idle_pump()
        is_stopped_fn = getattr(event, "is_stopped", None)
        if callable(is_stopped_fn) and is_stopped_fn():
            return
        group_id = str((event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "") or "").strip()
        is_private = not bool(group_id)
        scope_enabled = self.scheduler.config.is_scope_enabled(group_id, is_private=is_private)
        prefix = str(self.scheduler.runtime_tuning.get("command_prefix") or "/")
        if is_command_event(event, context=self.context, command_prefix=prefix):
            if scope_enabled and not self.scheduler.is_shadow_mode_for(group_id):
                ha.suppress_native_llm(event, allow_stop_fallback=False)
            return
        if not scope_enabled:
            return
        bot_id = str((event.get_self_id() if callable(getattr(event, "get_self_id", None)) else "bot") or "bot").strip()
        user_id = str((event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "") or "").strip()
        if user_id and bot_id and user_id == bot_id:
            return
        text = resolve_display_text(event)
        fields = ha.extract_event_fields(event, bot_id=bot_id, is_private=is_private)
        if not text and not fields["image_attachments"]:
            return
        if not self.scheduler.is_shadow_mode_for(group_id):
            ha.suppress_native_llm(
                event, allow_stop_fallback=is_private or bool(bot_id and bot_id in fields["mentioned_users"])
            )
        umo = str(getattr(event, "unified_msg_origin", "") or (f"group:{group_id}" if group_id else f"private:{user_id}"))
        raw_name = event.get_sender_name() if callable(getattr(event, "get_sender_name", None)) else ""
        sender_name = str(raw_name or user_id).strip()
        persona_id, persona_prompt = await ha.resolve_persona(self.context, umo)
        meta: dict[str, Any] = {"mentioned_ids": list(fields["mentioned_users"])}
        for rkey in ("image_attachments", "reply_image_attachments", "reply_sender_id", "reply_sender_name", "reply_text", "reply_to_sender_id", "reply_to_sender_name", "reply_to_text"):
            if fields.get(rkey):
                meta[rkey] = fields[rkey]
        await self.scheduler.ingest_message(
            umo=umo, group_id=group_id, user_id=user_id, sender_name=sender_name, text=text,
            msg_id=fields["msg_id"], reply_to_id=fields["reply_to_id"], mentioned_users=fields["mentioned_users"],
            persona_id=persona_id, persona_prompt=persona_prompt, bot_id=bot_id, is_private=is_private, event=event,
            dispatch_async=True, metadata=meta or None,
        )

    async def terminate(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
        self._idle_task = None
        self.web_host.unmount()
        self.handle.hub.llm.set_usage_listener(None)
        await self.scheduler.close()
        self.handle.hub.llm.unbind_all()
        self.handle.dispose()
        self.store.close()
