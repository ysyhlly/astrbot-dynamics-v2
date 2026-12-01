#!/usr/bin/env python3
"""Zero-dependency standalone SDK v2 stub for 3rd-party extension development & testing.

Third-party plugin authors working outside the Dynamics v2 monorepo can copy this
single file into their test suite (or import it when Core is absent) to type-check
and unit-test extensions against the frozen SDK v2.0 contract.

Usage in a 3rd-party plugin test:
    import sdk_stub
    sdk_stub.install_if_missing()
    from chat_dynamics.sdk import register_extension, TurnEvent
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SDK_API_VERSION = "2.0"
BUILTIN_PROVIDER_ID = "builtin"
EVENT_NAMES = ("on_turn_ingested", "after_reply_sent", "on_idle_tick", "on_persona_changed")
MIDDLEWARE_NAMES = ("before_reply_context", "after_reply_draft")
OFFICIAL_SLOT_MODES: dict[str, str] = {
    "chat.decider": "single",
    "chat.pacer": "single",
    "memory.retriever": "single",
    "memory.reranker": "single",
    "world.horizon_source": "multi",
    "visual.image_backend": "single",
}


@dataclass(slots=True)
class TurnEvent:
    umo: str
    group_id: str
    sender_id: str
    sender_name: str
    text: str
    timestamp: float = 0.0
    message_id: str = ""
    is_bot: bool = False
    mentions_bot: bool = False
    persona_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ReplySentEvent:
    umo: str
    group_id: str
    reply_text: str
    segments: list[str] = field(default_factory=list)
    persona_id: str = ""
    timestamp: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class IdleTickEvent:
    umo: str = ""
    persona_id: str = ""
    now: float = 0.0
    idle_seconds: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PersonaChangedEvent:
    umo: str
    old_persona_id: str
    new_persona_id: str
    timestamp: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ReplyContext:
    umo: str
    group_id: str
    persona_id: str
    trigger_text: str
    sender_id: str = ""
    sender_name: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)
    system_blocks: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def add_block(self, tag: str, content: str) -> None:
        if text := content.strip():
            self.system_blocks.append(f"[{tag}]\n{text}")


@dataclass(slots=True)
class ReplyDraft:
    umo: str
    group_id: str
    persona_id: str
    text: str
    attachments: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    suppress: bool = False


class StubLLMGateway:
    """Minimal mock LLMGateway for offline 3rd-party plugin tests."""

    async def chat(self, prompt: str, **_kwargs: Any) -> str:
        return f"[stub-chat] {prompt[:64]}"

    async def rerank(self, _query: str, documents: list[str], **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"index": i, "score": 1.0 - i * 0.01, "text": doc} for i, doc in enumerate(documents)]

    async def embed(self, texts: list[str], **_kwargs: Any) -> list[list[float]]:
        return [[0.0] * 8 for _ in texts]

    def submit_background(self, coro_factory: Callable[[], Any], **_kwargs: Any) -> bool:
        try:
            asyncio.get_running_loop().create_task(coro_factory())
            return True
        except RuntimeError:
            return False


class StubExtensionHandle:
    """In-memory stub mirroring ``chat_dynamics.sdk.ExtensionHandle``."""

    def __init__(self, hub: StubDynamicsHub, plugin_id: str, version: str) -> None:
        self.hub = hub
        self.plugin_id = plugin_id
        self.version = version
        self.llm = hub.llm
        self.disposed = False

    def on(self, event_name: str, handler: Callable[..., Any], *, priority: int = 100) -> Callable[[], None]:
        assert event_name in EVENT_NAMES, f"Unknown event: {event_name}"
        self.hub.events.setdefault(event_name, []).append((priority, self.plugin_id, handler))
        return lambda: None

    def use(self, stage: str, handler: Callable[..., Any], *, priority: int = 100) -> Callable[[], None]:
        assert stage in MIDDLEWARE_NAMES, f"Unknown stage: {stage}"
        self.hub.middlewares.setdefault(stage, []).append((priority, self.plugin_id, handler))
        return lambda: None

    def register_slot(self, slot_id: str, provider_id: str, handler: Any, **_kwargs: Any) -> dict[str, Any]:
        assert slot_id in OFFICIAL_SLOT_MODES, f"Unknown slot: {slot_id}"
        entry = {"slot_id": slot_id, "provider_id": provider_id, "plugin_id": self.plugin_id, "handler": handler}
        self.hub.slots.setdefault(slot_id, {})[provider_id] = entry
        return entry

    def register_api(self, method: str, path: str, handler: Callable[..., Any], **_kwargs: Any) -> dict[str, Any]:
        assert path.startswith("/api/dynamics/"), f"Path must start with /api/dynamics/: {path}"
        entry = {"method": method.upper(), "path": path, "plugin_id": self.plugin_id, "handler": handler}
        self.hub.routes[(method.upper(), path)] = entry
        return entry

    def register_official_tab(self, tab_id: str, title: str, **kwargs: Any) -> dict[str, Any]:
        tab = {"tab_id": tab_id, "plugin_id": self.plugin_id, "title": title, "kind": "official", **kwargs}
        self.hub.tabs[tab_id] = tab
        return tab

    def register_schema_tab(self, tab_id: str, title: str, schema: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        tab = {"tab_id": tab_id, "plugin_id": self.plugin_id, "title": title, "kind": "schema", "schema": schema, **kwargs}
        self.hub.tabs[tab_id] = tab
        return tab

    def register_iframe_tab(self, tab_id: str, title: str, iframe_url: str, **kwargs: Any) -> dict[str, Any]:
        tab = {"tab_id": tab_id, "plugin_id": self.plugin_id, "title": title, "kind": "iframe", "iframe_url": iframe_url, **kwargs}
        self.hub.tabs[tab_id] = tab
        return tab

    def register_static_mount(self, mount_name: str, directory: str | Path) -> str:
        prefix = f"/static/dynamics/{self.plugin_id}/{mount_name.strip('/')}"
        self.hub.static_mounts[prefix] = str(Path(directory))
        return prefix

    def dispose(self) -> None:
        self.disposed = True
        for bucket in (*self.hub.events.values(), *self.hub.middlewares.values()):
            bucket[:] = [item for item in bucket if item[1] != self.plugin_id]
        for slot_map in self.hub.slots.values():
            for pid in [k for k, v in slot_map.items() if v["plugin_id"] == self.plugin_id]:
                slot_map.pop(pid, None)
        self.hub.routes = {k: v for k, v in self.hub.routes.items() if v["plugin_id"] != self.plugin_id}
        self.hub.tabs = {k: v for k, v in self.hub.tabs.items() if v["plugin_id"] != self.plugin_id}
        mount_prefix = f"/static/dynamics/{self.plugin_id}/"
        self.hub.static_mounts = {k: v for k, v in self.hub.static_mounts.items() if not k.startswith(mount_prefix)}


class StubDynamicsHub:
    """Minimal standalone hub for developing 3rd-party extensions without Core."""

    def __init__(self) -> None:
        self.llm = StubLLMGateway()
        self.events: dict[str, list[tuple[int, str, Callable[..., Any]]]] = {k: [] for k in EVENT_NAMES}
        self.middlewares: dict[str, list[tuple[int, str, Callable[..., Any]]]] = {k: [] for k in MIDDLEWARE_NAMES}
        self.slots: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in OFFICIAL_SLOT_MODES}
        self.routes: dict[tuple[str, str], dict[str, Any]] = {}
        self.tabs: dict[str, dict[str, Any]] = {}
        self.static_mounts: dict[str, str] = {}

    def register_extension(self, plugin_id: str, version: str, **_kwargs: Any) -> StubExtensionHandle:
        return StubExtensionHandle(self, plugin_id, version)

    async def emit(self, event_name: str, payload: Any) -> None:
        for _, _, fn in sorted(self.events.get(event_name, []), key=lambda x: x[0]):
            res = fn(payload)
            if inspect.isawaitable(res):
                await res


_STUB_HUB = StubDynamicsHub()


def get_hub() -> StubDynamicsHub:
    return _STUB_HUB


def reset_hub() -> StubDynamicsHub:
    global _STUB_HUB
    _STUB_HUB = StubDynamicsHub()
    return _STUB_HUB


def register_extension(plugin_id: str, version: str, **kwargs: Any) -> StubExtensionHandle:
    return _STUB_HUB.register_extension(plugin_id, version, **kwargs)


def install_if_missing() -> bool:
    """Install this stub as ``chat_dynamics.sdk`` only when Core SDK is not importable."""
    try:
        __import__("chat_dynamics.sdk")
        return False
    except ImportError:
        pkg = sys.modules.setdefault("chat_dynamics", types.ModuleType("chat_dynamics"))
        sys.modules["chat_dynamics.sdk"] = sys.modules[__name__]
        pkg.sdk = sys.modules[__name__]  # type: ignore[attr-defined]
        return True
