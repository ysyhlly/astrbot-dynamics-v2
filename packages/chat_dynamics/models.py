"""Domain models for AstrBot Chat Dynamics v2 Core."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from .defaults import (
    DEFAULT_AGENT_CONCURRENCY,
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
)


class GroupChatMode(str, Enum):
    """Dominant conversational energy mode of a group session."""

    FAST_BANTER = "fast_banter"
    SERIOUS_INQUIRY = "serious_inquiry"
    CHILL_FADE = "chill_fade"


@dataclass(slots=True)
class CoreConfig:
    """Validated user-facing Core configuration (15 focused keys)."""

    enable: bool = True
    takeover_all: bool = False
    takeover_groups: list[str] = field(default_factory=list)
    exclude_groups: list[str] = field(default_factory=list)
    private_chat_enabled: bool = False
    shadow_mode: bool = False
    bot_names: list[str] = field(default_factory=list)
    presence_knob: str = "sensible"
    participation_backend: str = "jev"
    decision_provider: str = ""
    routing_backend: str = "rerank"
    rerank_provider: str = ""
    reply_provider: str = ""
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS
    max_concurrent_agents: int = DEFAULT_AGENT_CONCURRENCY

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> CoreConfig:
        data = raw or {}
        presence = str(data.get("presence_knob") or "sensible").strip().lower()
        if presence not in {"ghost", "sensible", "lively"}:
            presence = "sensible"
        p_backend = str(data.get("participation_backend") or "jev").strip().lower()
        if p_backend not in {"jev", "llm"}:
            p_backend = "jev"
        r_backend = str(data.get("routing_backend") or "rerank").strip().lower()
        if r_backend not in {"rerank", "llm"}:
            r_backend = "rerank"

        def _str_list(val: Any) -> list[str]:
            if not isinstance(val, list):
                return []
            return [str(x).strip() for x in val if str(x).strip()]

        try:
            debounce = max(0.2, min(15.0, float(data.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS))))
        except (TypeError, ValueError):
            debounce = DEFAULT_DEBOUNCE_SECONDS
        try:
            conc = max(1, min(16, int(data.get("max_concurrent_agents", DEFAULT_AGENT_CONCURRENCY))))
        except (TypeError, ValueError):
            conc = DEFAULT_AGENT_CONCURRENCY

        return cls(
            enable=bool(data.get("enable", True)),
            takeover_all=bool(data.get("takeover_all", False)),
            takeover_groups=_str_list(data.get("takeover_groups")),
            exclude_groups=_str_list(data.get("exclude_groups")),
            private_chat_enabled=bool(data.get("private_chat_enabled", False)),
            shadow_mode=bool(data.get("shadow_mode", False)),
            bot_names=_str_list(data.get("bot_names")),
            presence_knob=presence,
            participation_backend=p_backend,
            decision_provider=str(data.get("decision_provider") or "").strip(),
            routing_backend=r_backend,
            rerank_provider=str(data.get("rerank_provider") or "").strip(),
            reply_provider=str(data.get("reply_provider") or "").strip(),
            debounce_seconds=debounce,
            max_concurrent_agents=conc,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def extended_debounce_seconds(self) -> float:
        return max(self.debounce_seconds + 1.5, min(DEFAULT_DEBOUNCE_MAX_CAP, DEFAULT_EXTENDED_COOLDOWN))

    def is_scope_enabled(self, group_id: str, *, is_private: bool = False) -> bool:
        if not self.enable:
            return False
        if is_private:
            return self.private_chat_enabled
        gid = str(group_id or "").strip()
        if not gid or gid in self.exclude_groups:
            return False
        if self.takeover_all:
            return True
        return gid in self.takeover_groups


@dataclass(slots=True)
class RoomTelemetrics:
    """Rolling physical metrics for a UMO session."""

    mpm: float = 0.0
    token_density: float = 0.0
    emoji_ratio: float = 0.0
    punctuation_formality: float = 0.5
    sample_size: int = 0
    window_duration: float = 60.0
    unique_speakers: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DebounceItem:
    """Single message fragment buffered inside a debounce slot."""

    text: str
    event: Any
    timestamp: float
    msg_id: str = ""
    reply_to_id: str = ""
    mentioned_users: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DebounceResult:
    """Consolidated conversational turn flushed from a debounce window."""

    umo: str
    user_id: str
    consolidated_text: str
    items: list[DebounceItem]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def last_event(self) -> Any:
        return self.items[-1].event if self.items else None

    @property
    def last_msg_id(self) -> str:
        return self.items[-1].msg_id if self.items else ""

    @property
    def start_time(self) -> float:
        return float(self.metadata.get("start_time", 0.0))

    @property
    def end_time(self) -> float:
        return float(self.metadata.get("end_time", 0.0))

    @property
    def message_count(self) -> int:
        return len(self.items)

    @property
    def was_extended(self) -> bool:
        return bool(self.metadata.get("was_extended", False))


@dataclass(slots=True)
class ConversationNode:
    """Discrete turn node in the per-UMO ConversationDAG."""

    msg_id: str
    user_id: str
    sender_name: str
    text: str
    timestamp: float
    reply_to_id: str = ""
    mentioned_users: list[str] = field(default_factory=list)
    parent_ids: set[str] = field(default_factory=set)
    child_ids: set[str] = field(default_factory=set)
    thread_id: str = ""
    topic_id: str = ""
    edge_kinds: dict[str, str] = field(default_factory=dict)
    is_bot: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_summary(self) -> dict[str, Any]:
        return {
            "msg_id": self.msg_id,
            "user_id": self.user_id,
            "sender_name": self.sender_name,
            "text": self.text[:240],
            "timestamp": self.timestamp,
            "reply_to_id": self.reply_to_id,
            "thread_id": self.thread_id,
            "topic_id": self.topic_id,
            "is_bot": self.is_bot,
        }


@dataclass(slots=True)
class TopicRecord:
    """Active discussion cluster tracked inside a UMO session."""

    topic_id: str
    label: str
    created_at: float
    updated_at: float
    message_ids: list[str] = field(default_factory=list)
    participants: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id,
            "label": self.label,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "message_count": len(self.message_ids),
            "participants": sorted(self.participants),
        }


@dataclass(slots=True)
class RoutingResult:
    """Deterministic + attributed discussion/recipient resolution for a turn."""

    topic_id: str = ""
    topic_confidence: float = 0.0
    addressee_ids: tuple[str, ...] = ()
    addressee_confidence: float = 0.0
    bot_is_addressee: bool = False
    explicit_mention: bool = False
    explicit_reply_to_bot: bool = False
    backend_used: str = "rules"
    reason: str = "rule_default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id,
            "topic_confidence": round(self.topic_confidence, 4),
            "addressee_ids": list(self.addressee_ids),
            "addressee_confidence": round(self.addressee_confidence, 4),
            "bot_is_addressee": self.bot_is_addressee,
            "explicit_mention": self.explicit_mention,
            "explicit_reply_to_bot": self.explicit_reply_to_bot,
            "backend_used": self.backend_used,
            "reason": self.reason,
        }


@dataclass(slots=True)
class DecisionInput:
    """Immutable turn snapshot passed into the `chat.decider` slot."""

    umo: str
    group_id: str
    user_id: str
    sender_name: str
    text: str
    msg_id: str
    persona_id: str
    vibe_mode: GroupChatMode
    telemetrics: RoomTelemetrics
    routing: RoutingResult
    recent_history: list[dict[str, Any]] = field(default_factory=list)
    explicit_mention: bool = False
    explicit_reply_to_bot: bool = False
    is_private: bool = False
    presence_knob: str = "sensible"
    previous_state: str = "observing"
    bot_names: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParticipationDecision:
    """Output contract of the `chat.decider` slot."""

    should_reply: bool
    action: str = "ignore"
    state: str = "observing"
    length: str = "normal"
    reason: str = "low_value_chatter"
    confidence: float = 0.0
    join_probability: float = 0.0
    target_msg_id: str = ""
    backend: str = "builtin"
    goal: str = ""
    delay_scale: float = 1.0
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_reply": self.should_reply,
            "action": self.action,
            "state": self.state,
            "length": self.length,
            "reason": self.reason,
            "confidence": round(self.confidence, 4),
            "join_probability": round(self.join_probability, 4),
            "target_msg_id": self.target_msg_id,
            "backend": self.backend,
            "goal": self.goal,
            "delay_scale": round(self.delay_scale, 3),
            "timestamp": self.timestamp,
        }


@dataclass(slots=True)
class PacedSegment:
    """Single outgoing text segment with pre-send typing/pacing delay."""

    text: str
    delay_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "delay_seconds": round(self.delay_seconds, 3)}


@dataclass(slots=True)
class PacedPlan:
    """Output contract of the `chat.pacer` slot."""

    segments: list[PacedSegment] = field(default_factory=list)
    mode: str = GroupChatMode.CHILL_FADE.value
    total_delay_seconds: float = 0.0
    backend: str = "builtin"

    def to_dict(self) -> dict[str, Any]:
        return {
            "segments": [s.to_dict() for s in self.segments],
            "mode": self.mode,
            "total_delay_seconds": round(self.total_delay_seconds, 3),
            "backend": self.backend,
        }
