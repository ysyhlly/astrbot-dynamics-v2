"""Framework-agnostic Steam Monitor v2 runtime wiring store, client, poller, SDK hooks, and REST API."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle, ReplyContext, register_extension

from .api import register_steam_api
from .defaults import (
    API_PREFIX,
    PLUGIN_ID,
    PLUGIN_VERSION,
    build_steam_config_payload,
    get_config_manager,
    load_config_overrides,
    save_config_overrides,
)
from .services import SteamApiClient, SteamCommandService, SteamPollerService
from .services.poller import SendCallback
from .store import SteamStore


class SteamMonitorRuntime:
    """Wires SteamStore, SteamApiClient, SteamPollerService, commands, SDK context hook, and REST API."""

    def __init__(
        self,
        data_dir: str | Path,
        config: dict[str, Any] | None = None,
        *,
        send_callback: SendCallback | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config_path = self.data_dir / "steam_config.json"
        self.config: dict[str, Any] = load_config_overrides(self._config_path, config)
        self.store = SteamStore(self.data_dir / "steam_monitor.db")
        self.client = SteamApiClient(lambda: self.config, store=self.store)
        self.poller = SteamPollerService(
            self.store,
            self.client,
            lambda: self.config,
            self.data_dir / "cards",
            send_callback=send_callback,
        )
        self.commands = SteamCommandService(
            self.store,
            self.client,
            self.poller,
            lambda: self.config,
        )
        self.handle: ExtensionHandle | None = None

    def get_config_payload(self) -> dict[str, Any]:
        return build_steam_config_payload(self.config)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        mgr = get_config_manager()
        if patch.get("reset"):
            raw_gid = str(patch.get("group_id") or "").strip() or None
            self.config = mgr.reset_group(self.config, group_id=raw_gid)
        else:
            self.config = mgr.merge_patch(self.config, patch)
        save_config_overrides(self._config_path, self.config)
        return build_steam_config_payload(self.config)

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        block = await asyncio.to_thread(self.poller.build_context_block, ctx.group_id, ctx.umo)
        if block:
            ctx.add_block("steam_playing", block)
        return ctx

    def start(self, *, start_poller: bool = False) -> ExtensionHandle:
        self.store.init()
        handle = register_extension(
            plugin_id=PLUGIN_ID,
            version=PLUGIN_VERSION,
            title="Steam 监控",
            description="实时 Steam 玩家状态轮询、退出防抖通知、成就追踪、时长统计与群聊游玩感知。",
            official=True,
            api_prefix=API_PREFIX,
        )
        self.handle = handle
        handle.use("before_reply_context", self.before_reply_context, priority=55)
        register_steam_api(
            handle,
            store=self.store,
            client=self.client,
            poller=self.poller,
            get_config_dict=lambda: self.config,
            get_config_payload=self.get_config_payload,
            update_config=self.update_config,
        )
        if start_poller:
            self.poller.start()
        return handle

    async def astop(self) -> None:
        await self.poller.stop()
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()

    def stop(self) -> None:
        self.poller.stop_sync()
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()
