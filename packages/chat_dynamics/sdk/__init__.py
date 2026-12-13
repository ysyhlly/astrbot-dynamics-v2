"""AstrBot Dynamics SDK v2 public interface."""

from __future__ import annotations

import sys
from typing import Any

from .bus import EVENT_NAMES, MIDDLEWARE_NAMES, EventBus
from .config_schema import SECRET_MASK, ConfigSchemaManager
from .embed_cache import EmbedCache
from .gateway import LLMGateway, TokenUsageRecord, estimate_tokens, extract_or_estimate_usage
from .hub import DynamicsHub, ExtensionHandle, get_hub, register_extension, reset_hub
from .io_runner import IORunner
from .panel import PanelRouter
from .qq_sticker import (
    STICKER_SUMMARY,
    build_qq_sticker_segments,
    is_sticker_attachment,
    parse_aiocqhttp_umo,
    resolve_aiocqhttp_client,
    resolve_sticker_file_value,
    try_send_qq_sticker,
    try_send_qq_sticker_for_event,
)
from .slots import SlotRegistry
from .store import SQLiteStore
from .turn_context import ActiveTurnStaging, TurnStagingRegistry
from .types import (
    BUILTIN_PROVIDER_ID,
    OFFICIAL_SLOTS,
    SDK_API_VERSION,
    ApiRoute,
    CapabilityInfo,
    IdleTickEvent,
    PersonaChangedEvent,
    ReplyContext,
    ReplyDraft,
    ReplySentEvent,
    SlotCandidate,
    SlotHealth,
    SlotSpec,
    TabSpec,
    TurnEvent,
)


def is_in_active_turn(umo: str = "") -> bool:
    """Return True when executing inside a Core-managed reply turn for ``umo``."""
    return get_hub().has_active_turn(umo)


def stage_turn_attachment(umo: str, attachment: dict[str, Any]) -> bool:
    """Stage a sticker/image attachment for Core Pacer delivery during an active reply turn."""
    return get_hub().stage_turn_attachment(umo, attachment)


if __name__ != "chat_dynamics.sdk":
    import types as _types

    _parent = sys.modules.setdefault("chat_dynamics", _types.ModuleType("chat_dynamics"))
    sys.modules["chat_dynamics.sdk"] = sys.modules[__name__]
    _parent.sdk = sys.modules[__name__]  # type: ignore[attr-defined]
    for _sub in (
        "types", "bus", "slots", "store", "gateway", "embed_cache", "io_runner", "panel", "hub",
        "config_schema", "qq_sticker", "turn_context",
    ):
        if (_mod := sys.modules.get(f"{__name__}.{_sub}")) is not None:
            sys.modules[f"chat_dynamics.sdk.{_sub}"] = _mod

__all__ = [
    "BUILTIN_PROVIDER_ID", "EVENT_NAMES", "MIDDLEWARE_NAMES", "OFFICIAL_SLOTS", "SDK_API_VERSION", "SECRET_MASK",
    "STICKER_SUMMARY", "ActiveTurnStaging", "ApiRoute", "CapabilityInfo", "ConfigSchemaManager", "DynamicsHub",
    "EventBus", "EmbedCache", "ExtensionHandle", "IORunner", "IdleTickEvent", "LLMGateway", "PanelRouter", "PersonaChangedEvent",
    "ReplyContext", "ReplyDraft", "ReplySentEvent", "SQLiteStore", "SlotCandidate", "SlotHealth", "SlotRegistry",
    "SlotSpec", "TabSpec", "TokenUsageRecord", "TurnEvent", "TurnStagingRegistry", "build_qq_sticker_segments",
    "estimate_tokens", "extract_or_estimate_usage", "get_hub", "is_in_active_turn", "is_sticker_attachment",
    "parse_aiocqhttp_umo", "register_extension", "reset_hub", "resolve_aiocqhttp_client",
    "resolve_sticker_file_value", "stage_turn_attachment", "try_send_qq_sticker", "try_send_qq_sticker_for_event",
]
