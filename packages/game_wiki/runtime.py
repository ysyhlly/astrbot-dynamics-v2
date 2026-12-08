"""Framework-agnostic runtime wiring WikiCacheStore, GameWikiService, and SDK v2 registration."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle, register_extension

from .api import register_wiki_api
from .defaults import (
    API_PREFIX,
    PLUGIN_ID,
    PLUGIN_VERSION,
    apply_wiki_config_patch,
    build_wiki_config_payload,
    load_wiki_config,
    reset_wiki_config,
)
from .services import GameWikiService
from .store import WikiCacheStore


class GameWikiRuntime:
    """Wires persistent SQLite TTL cache, multi-game wiki service, and Dynamics SDK v2 panel/API."""

    def __init__(self, data_dir: str | Path, config: dict[str, Any] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config_path = self.data_dir / "wiki_config.json"
        self.config: dict[str, Any] = load_wiki_config(self._config_path, config)
        self.store = WikiCacheStore(self.data_dir / "game_wiki.db")
        self.service = GameWikiService(self.store, lambda: self.config)
        self.handle: ExtensionHandle | None = None

    def get_config_payload(self) -> dict[str, Any]:
        return build_wiki_config_payload(self.config)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        self.config = apply_wiki_config_patch(self.config, patch, self._config_path)
        return dict(self.config)

    def reset_config(self, *, group_id: str | None = None) -> dict[str, Any]:
        self.config = reset_wiki_config(self.config, self._config_path, group_id=group_id)
        return dict(self.config)

    def start(self, *, register_sdk: bool = True) -> ExtensionHandle | None:
        self.store.init()
        self.store.prune_expired()
        if not register_sdk:
            return None
        handle = register_extension(
            plugin_id=PLUGIN_ID,
            version=PLUGIN_VERSION,
            title="游戏百科",
            description="10 款热门游戏 Wiki + Spire Codex 实时检索与 SQLite 分级缓存。",
            official=True,
            api_prefix=API_PREFIX,
        )
        self.handle = handle
        register_wiki_api(
            handle,
            store=self.store,
            service=self.service,
            get_config=lambda: self.config,
            get_config_payload=self.get_config_payload,
            update_config=self.update_config,
            reset_config=self.reset_config,
        )
        return handle

    async def astop(self) -> None:
        await self.service.aclose()
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()

    def stop(self) -> None:
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()
