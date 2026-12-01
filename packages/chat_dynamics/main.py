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
from .services.commands import handle_dynamics_admin, handle_dynamics_stop, handle_qunjian_command
from .services.console_ops import _sync_runtime_tuning, load_full_core_config
from .services.host_adapter import (
    bind_host_jev_evaluator,
    bind_host_llm_gateway,
    build_reply_inputs,
    extract_event_fields,
    resolve_chat_provider_id,
    resolve_persona,
    send_segment_with_attachments,
)
from .store import CoreSessionStore, TokenUsageStore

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
            self.context = context
            self.config = config or {}

    class _FallbackFilter:
        class EventMessageType:
            ALL = "ALL"

        @staticmethod
        def event_message_type(*_args: Any, **_kwargs: Any) -> Any:
            return lambda fn: fn

        @staticmethod
        def command(*_args: Any, **_kwargs: Any) -> Any:
            return lambda fn: fn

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

        self.handle = register_extension(
            PLUGIN_ID,
            PLUGIN_VERSION,
            title="群间 · Chat Dynamics",
            description="群间核心对话调度引擎与 SDK v2 宿主",
            official=True,
            api_prefix="/api/dynamics/core",
        )
        self.handle.hub.llm.set_usage_listener(self.token_store.record)
        self.scheduler = CoreDialogueScheduler(
            handle=self.handle,
            config=self.core_config,
            store=self.store,
            reply_generator=self._generate_host_reply,
            segment_sender=self._send_host_segment,
        )
        bind_host_llm_gateway(self.context, self.handle.llm, lambda: self.scheduler.config)
        bind_host_jev_evaluator(
            self.context, self.scheduler.decider, lambda: self.scheduler.config, usage_recorder=self.token_store.record
        )
        _sync_runtime_tuning(self.scheduler, load_full_core_config(self.scheduler))
        self.web_host = CoreWebHost(
            handle=self.handle, scheduler=self.scheduler, store=self.store, context=context, token_store=self.token_store
        )
        self.web_host.mount_on_astrbot(context)
        self._idle_interval = max(0.01, float(idle_tick_interval))
        self._idle_task: asyncio.Task[None] | None = None
        self._start_idle_pump()

    async def initialize(self) -> None:
        """AstrBot Star async startup hook: guarantees background idle heartbeat starts on boot."""
        self._start_idle_pump()

    @staticmethod
    def _resolve_data_dir(context: Any) -> Path:
        try:
            from astrbot.api.star import StarTools

            get_dir = getattr(StarTools, "get_data_dir", None)
            if callable(get_dir):
                return Path(get_dir(ASTRBOT_PLUGIN_NAME))
        except Exception:
            pass
        getter = getattr(context, "get_data_dir", None)
        if callable(getter):
            try:
                return Path(getter()) / PLUGIN_ID
            except Exception:
                pass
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
                persona_id, _ = await resolve_persona(self.context, "")
                await self.scheduler.tick_idle(default_persona_id=persona_id or "default")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                astr_logger.warning("Idle tick failed: %s", exc)

    async def _generate_host_reply(self, ctx: ReplyContext, _decision: ParticipationDecision) -> str:
        _, persona_prompt = await resolve_persona(self.context, ctx.umo)
        system_prompt, user_prompt = build_reply_inputs(ctx, persona_prompt=persona_prompt)
        pid = await resolve_chat_provider_id(self.context, ctx.umo, self.scheduler.config.reply_provider)
        return await self.handle.llm.chat(user_prompt, system=system_prompt, provider_id=pid, umo=ctx.umo)

    async def _send_host_segment(self, umo: str, _group_id: str, text: str, meta: dict[str, Any]) -> None:
        attachments = meta.get("attachments") if isinstance(meta, dict) else None
        await send_segment_with_attachments(self.context, umo, text, attachments)

    @staticmethod
    async def _reply_plain(event: Any, text: str) -> Any:
        plain_fn = getattr(event, "plain_result", None)
        if callable(plain_fn):
            return plain_fn(text)
        return text

    @filter.command("群间")
    async def cmd_qunjian(self, event: AstrMessageEvent, subcommand: str = "") -> Any:
        """查看群间状态卡或管理员自检报告（/群间 [自检]）。"""
        yield await self._reply_plain(event, await handle_qunjian_command(self.scheduler, self.token_store, event, subcommand))

    @filter.command("群间帮助")
    async def cmd_qunjian_help(self, event: AstrMessageEvent) -> Any:
        """查看群间帮助与指令说明。"""
        yield await self._reply_plain(event, await handle_qunjian_command(self.scheduler, self.token_store, event, ""))

    @filter.command("dynamics_stop")
    async def cmd_dynamics_stop(self, event: AstrMessageEvent) -> Any:
        """停止当前成员尚未发送的待发队列。"""
        yield await self._reply_plain(event, await handle_dynamics_stop(self.scheduler, event))

    @filter.command("dynamics")
    async def cmd_dynamics(self, event: AstrMessageEvent, action: str = "status", param: str = "") -> Any:
        """管理员指令：/dynamics status|why|on|off|presence|shadow|cool|uncool|reset。"""
        yield await self._reply_plain(event, await handle_dynamics_admin(self.scheduler, self.token_store, event, action, param))

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """Filter-First scoped ingress suppressing only default LLM replies."""
        self._start_idle_pump()
        prefix = str(self.scheduler.runtime_tuning.get("command_prefix") or "/")
        text = str(getattr(event, "message_str", "") or "").strip()
        if text.startswith(prefix) or text.startswith("/"):
            return
        group_id = str(event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "")
        is_private = not bool(group_id)
        if not self.scheduler.config.is_scope_enabled(group_id, is_private=is_private):
            return
        bot_id = str(event.get_self_id() if callable(getattr(event, "get_self_id", None)) else "bot")
        fields = extract_event_fields(event, bot_id=bot_id)
        if not text and not fields["image_attachments"]:
            return
        if not self.scheduler.config.shadow_mode:
            suppress_llm = getattr(event, "should_call_llm", None)
            if callable(suppress_llm):
                suppress_llm(False)
            elif bot_id and bot_id in fields["mentioned_users"]:
                stop_fn = getattr(event, "stop_event", None)
                if callable(stop_fn):
                    stop_fn()
        umo = str(getattr(event, "unified_msg_origin", "") or f"group:{group_id}")
        user_id = str(event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "")
        sender_name = str(event.get_sender_name() if callable(getattr(event, "get_sender_name", None)) else user_id)
        persona_id, _ = await resolve_persona(self.context, umo)
        await self.scheduler.ingest_message(
            umo=umo, group_id=group_id, user_id=user_id, sender_name=sender_name, text=text,
            msg_id=fields["msg_id"], reply_to_id=fields["reply_to_id"], mentioned_users=fields["mentioned_users"],
            persona_id=persona_id, bot_id=bot_id, is_private=is_private, event=event,
            metadata={"image_attachments": fields["image_attachments"]} if fields["image_attachments"] else None,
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
        self.handle.dispose()
        self.store.close()
