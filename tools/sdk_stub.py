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
import copy
import inspect
import json
import sqlite3
import sys
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SDK_API_VERSION = "2.0"
_IS_DYNAMICS_STUB = True
BUILTIN_PROVIDER_ID = "builtin"
SECRET_MASK = "••••••••"
EVENT_NAMES = ("on_turn_ingested", "after_reply_sent", "on_idle_tick", "on_persona_changed")
MIDDLEWARE_NAMES = ("before_decision_context", "before_reply_context", "finalize_reply_context", "after_reply_draft")
OFFICIAL_SLOT_MODES: dict[str, str] = {
    "chat.decider": "single",
    "chat.pacer": "single",
    "memory.retriever": "single",
    "memory.reranker": "single",
    "world.horizon_source": "multi",
    "visual.image_backend": "single",
}


@dataclass(frozen=True, slots=True)
class SlotSpec:
    slot_id: str
    title: str
    mode: str = "single"
    owner: str = ""
    description: str = ""


OFFICIAL_SLOTS: dict[str, SlotSpec] = {
    sid: SlotSpec(sid, sid, mode) for sid, mode in OFFICIAL_SLOT_MODES.items()
}


@dataclass(slots=True)
class TokenUsageRecord:
    plugin_id: str
    call_type: str = "chat"
    provider_id: str = ""
    model: str = ""
    umo: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    estimated: bool = True
    ok: bool = True
    error: str = ""


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 2) if text else 0


def extract_or_estimate_usage(_raw: Any, prompt_text: str = "", output_text: str = "") -> tuple[int, int, int, bool, str]:
    p, c = estimate_tokens(prompt_text), estimate_tokens(output_text)
    return p, c, p + c, True, ""


class SQLiteStore:
    """Minimal standalone SQLiteStore stub matching ``chat_dynamics.sdk.SQLiteStore``."""

    def __init__(self, db_path: str | Path, *, schema_version: int = 1) -> None:
        self.db_path = Path(db_path)
        self.schema_version = schema_version
        self._conn: sqlite3.Connection | None = None

    def init(self) -> None:
        if self._conn is None:
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._apply_schema(self._conn, 0)
            self._conn.commit()

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._conn is None:
            self.init()
        assert self._conn is not None
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self.transaction() as conn:
            return conn.execute(sql, params)

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        if self._conn is None:
            self.init()
        assert self._conn is not None
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        if self._conn is None:
            self.init()
        assert self._conn is not None
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return bool(default)


class ConfigSchemaManager:
    """Minimal standalone ConfigSchemaManager stub."""

    def __init__(self, schema: Mapping[str, Any]) -> None:
        self.version = str(schema.get("version") or "2.0")
        self._groups = copy.deepcopy(list(schema.get("groups") or []))
        self._items = {it["key"]: it for g in self._groups for it in g.get("items") or () if isinstance(it, dict) and "key" in it}
        self._secret_keys = frozenset(k for k, it in self._items.items() if it.get("secret"))

    @classmethod
    def from_file(cls, path: str | Path) -> ConfigSchemaManager:
        return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")))

    @property
    def secret_keys(self) -> frozenset[str]:
        return self._secret_keys

    def defaults(self) -> dict[str, Any]:
        return {k: copy.deepcopy(v.get("default")) for k, v in self._items.items()}

    def normalize(
        self,
        raw: Mapping[str, Any] | None,
        *,
        existing: Mapping[str, Any] | None = None,
        mask_secrets: bool = False,
        allow_empty_secrets: bool = False,
    ) -> dict[str, Any]:
        base = self.defaults()
        if existing:
            base.update({k: v for k, v in existing.items() if k in base})
        src = raw or {}
        out = dict(base)
        for k in self._items:
            if k in self._secret_keys:
                if _coerce_bool(src.get(f"{k}__clear"), False):
                    out[k] = ""
                elif k in src:
                    inc = "" if src[k] is None else str(src[k])
                    is_mask = bool(inc) and (inc == SECRET_MASK or set(inc) <= {"•", "*"})
                    if is_mask:
                        out[k] = base[k]
                    elif not inc:
                        out[k] = "" if allow_empty_secrets else base[k]
                    else:
                        out[k] = src[k]
            elif k in src:
                out[k] = src[k]
        if mask_secrets:
            for k in self._secret_keys:
                if str(out.get(k) or ""):
                    out[k] = SECRET_MASK
        return out

    def diff_from_base(self, current: Mapping[str, Any], base: Mapping[str, Any] | None = None) -> dict[str, Any]:
        norm = self.normalize(current, allow_empty_secrets=True)
        ref = self.normalize(base, allow_empty_secrets=True) if base is not None else self.defaults()
        return {k: norm[k] for k in self._items if norm[k] != ref[k]}

    def merge_patch(self, current: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
        return self.normalize({**current, **patch}, existing=current)

    def diff_from_defaults(self, current: Mapping[str, Any]) -> list[str]:
        norm = self.normalize(current, allow_empty_secrets=True)
        defs = self.defaults()
        return [k for k in self._items if norm[k] != defs[k]]

    def to_api_payload(self, current: Mapping[str, Any]) -> dict[str, Any]:
        norm = self.normalize(current, allow_empty_secrets=True)
        masked = self.normalize(norm, mask_secrets=True, allow_empty_secrets=True)
        for skey in self._secret_keys:
            masked[f"{skey}_set"] = bool(str(norm.get(skey) or ""))
        return {
            "version": self.version,
            "config": masked,
            "defaults": self.defaults(),
            "groups": copy.deepcopy(self._groups),
            "modified_keys": self.diff_from_defaults(norm),
            "total_keys": len(self._items),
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
        self.bus = hub
        self.slots = hub.slots
        self.panel = hub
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
        if self.disposed:
            return
        self.disposed = True
        self.hub._extensions.pop(self.plugin_id, None)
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
        self._extensions: dict[str, StubExtensionHandle] = {}
        self.events: dict[str, list[tuple[int, str, Callable[..., Any]]]] = {k: [] for k in EVENT_NAMES}
        self.middlewares: dict[str, list[tuple[int, str, Callable[..., Any]]]] = {k: [] for k in MIDDLEWARE_NAMES}
        self.slots: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in OFFICIAL_SLOT_MODES}
        self.routes: dict[tuple[str, str], dict[str, Any]] = {}
        self.tabs: dict[str, dict[str, Any]] = {}
        self.static_mounts: dict[str, str] = {}

    def register_extension(self, plugin_id: str, version: str, **_kwargs: Any) -> StubExtensionHandle:
        requested = _kwargs.get("sdk_version", SDK_API_VERSION)
        if requested.split(".")[0] != SDK_API_VERSION.split(".")[0]:
            raise ValueError(f"Incompatible SDK version '{requested}'; Core provides '{SDK_API_VERSION}'.")
        if plugin_id in self._extensions:
            self._extensions[plugin_id].dispose()
        handle = StubExtensionHandle(self, plugin_id, version)
        self._extensions[plugin_id] = handle
        return handle

    async def emit(self, event_name: str, payload: Any) -> None:
        for _, _, fn in sorted(self.events.get(event_name, []), key=lambda x: x[0]):
            res = fn(payload)
            if inspect.isawaitable(res):
                await res

    async def run_middleware(self, stage: str, value: Any) -> Any:
        assert stage in MIDDLEWARE_NAMES, f"Unknown stage: {stage}"
        current = value
        for _, _, fn in sorted(self.middlewares.get(stage, []), key=lambda x: x[0]):
            res = fn(current)
            if inspect.isawaitable(res):
                res = await res
            if res is not None:
                current = res
        return current


DynamicsHub = StubDynamicsHub
ExtensionHandle = StubExtensionHandle
LLMGateway = StubLLMGateway
_STUB_HUB = StubDynamicsHub()


def get_hub() -> StubDynamicsHub:
    return _STUB_HUB


def reset_hub() -> StubDynamicsHub:
    global _STUB_HUB
    for handle in list(_STUB_HUB._extensions.values()):
        handle.dispose()
    _STUB_HUB = StubDynamicsHub()
    return _STUB_HUB


def register_extension(plugin_id: str, version: str, **kwargs: Any) -> StubExtensionHandle:
    return _STUB_HUB.register_extension(plugin_id, version, **kwargs)


def install_if_missing() -> bool:
    """Install this stub as ``chat_dynamics.sdk`` only when Core SDK is not importable."""
    try:
        __import__("chat_dynamics.sdk")
        return False
    except ModuleNotFoundError as exc:
        if exc.name not in {"chat_dynamics", "chat_dynamics.sdk"}:
            raise
        private = "data.plugins.astrbot_plugin_chat_dynamics.sdk"
        try:
            __import__(private)
        except ModuleNotFoundError as missing:
            if not missing.name or not (private + ".").startswith(missing.name + "."):
                raise
        else:
            return False
        pkg = sys.modules.setdefault("chat_dynamics", types.ModuleType("chat_dynamics"))
        if not hasattr(pkg, "__path__"):
            pkg.__path__ = []
        sys.modules["chat_dynamics.sdk"] = sys.modules[__name__]
        pkg.sdk = sys.modules[__name__]  # type: ignore[attr-defined]
        return True
