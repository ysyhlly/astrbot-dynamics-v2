"""Domain models and temporal decay helpers for dynamics_memory."""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class AtomType(str, Enum):
    EPISODIC = "episodic"
    FACTUAL = "factual"
    RELATIONAL = "relational"
    PREFERENCE = "preference"
    PLANNED = "planned"
    UNKNOWN = "unknown"


class DecayType(str, Enum):
    LINEAR = "linear"
    EXPONENTIAL = "exponential"
    STEP = "step"


_ATOM_TTL_DEFAULTS: dict[AtomType, tuple[float, DecayType]] = {
    AtomType.EPISODIC: (7.0, DecayType.EXPONENTIAL),
    AtomType.PLANNED: (2.0, DecayType.STEP),
    AtomType.FACTUAL: (180.0, DecayType.EXPONENTIAL),
    AtomType.RELATIONAL: (90.0, DecayType.LINEAR),
    AtomType.PREFERENCE: (60.0, DecayType.EXPONENTIAL),
    AtomType.UNKNOWN: (30.0, DecayType.EXPONENTIAL),
}


def compute_decay_score(decay_type: DecayType | str, ttl_days: float, days_since: float) -> float:
    """Return a temporal decay multiplier in [0.0, 1.0]."""
    effective_ttl = max(1.0, float(ttl_days))
    age = max(0.0, float(days_since))
    kind = decay_type.value if isinstance(decay_type, DecayType) else str(decay_type)
    if kind == DecayType.LINEAR.value:
        return max(0.0, 1.0 - age / effective_ttl)
    if kind == DecayType.STEP.value:
        return 1.0 if age <= effective_ttl else 0.05
    half_life = max(0.5, effective_ttl / 2.0)
    return math.exp(-math.log(2.0) * age / half_life)


def compute_ttl(
    atom_type: AtomType | str,
    importance: float = 0.5,
    reinforcement_count: int = 0,
) -> tuple[float, DecayType]:
    """Compute (ttl_days, decay_type) from atom type, importance, and reinforcements."""
    try:
        enum_type = atom_type if isinstance(atom_type, AtomType) else AtomType(str(atom_type))
    except ValueError:
        enum_type = AtomType.UNKNOWN
    base_ttl, decay = _ATOM_TTL_DEFAULTS[enum_type]
    imp_factor = 0.5 + max(0.0, min(1.0, float(importance)))
    reinf_factor = 1.0 + min(0.5, max(0, int(reinforcement_count)) * 0.1)
    return max(1.0, base_ttl * imp_factor * reinf_factor), decay


@dataclass(slots=True)
class EvidenceTurn:
    umo: str
    sender_id: str
    text: str
    group_id: str = ""
    persona_id: str = ""
    sender_name: str = ""
    role: str = "user"
    message_id: str = ""
    timestamp: float = field(default_factory=time.time)
    extracted: bool = False
    hidden: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class MemoryRecord:
    umo: str
    content: str
    persona_id: str = ""
    atom_type: str = AtomType.FACTUAL.value
    entities: list[str] = field(default_factory=list)
    evidence_ids: list[int] = field(default_factory=list)
    importance: float = 0.5
    confidence: float = 0.7
    decay_type: str = DecayType.EXPONENTIAL.value
    ttl_days: float = 60.0
    reinforcement_count: int = 0
    status: str = "active"
    superseded_by: int | None = None
    created_at: float = field(default_factory=time.time)
    last_accessed_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)
    id: int = 0

    def temporal_score(self, now: float | None = None) -> float:
        ref = time.time() if now is None else now
        days = max(0.0, (ref - self.last_accessed_at) / 86400.0)
        return compute_decay_score(self.decay_type, self.ttl_days, days)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RecallHit:
    memory_id: int
    content: str
    score: float
    bm25_score: float | None = None
    vector_score: float | None = None
    rerank_score: float | None = None
    temporal_score: float = 1.0
    atom_type: str = AtomType.FACTUAL.value
    evidence_ids: list[int] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ReviewItem:
    umo: str
    domain: str
    kind: str
    title: str
    payload: dict[str, Any]
    persona_id: str = ""
    target_id: str = ""
    before: dict[str, Any] = field(default_factory=dict)
    evidence_ids: list[int] = field(default_factory=list)
    reason: str = ""
    status: str = "pending"
    actor: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class LearningTrait:
    umo: str
    category: str
    trait_key: str
    value: dict[str, Any]
    persona_id: str = ""
    member_id: str = ""
    evidence_ids: list[int] = field(default_factory=list)
    revision: int = 1
    status: str = "active"
    updated_at: float = field(default_factory=time.time)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ChronicleEvent:
    umo: str
    kind: str
    title: str
    detail: str
    importance: int = 1
    positive: bool = True
    risk: bool = False
    corroborated: bool = False
    participants: list[dict[str, Any]] = field(default_factory=list)
    evidence_ids: list[int] = field(default_factory=list)
    status: str = "admitted"
    event_at: float = field(default_factory=time.time)
    created_at: float = field(default_factory=time.time)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CultureEntry:
    umo: str
    name: str
    kind: str
    meaning: str
    usage: str = ""
    aliases: list[str] = field(default_factory=list)
    origin: dict[str, Any] | None = None
    timeline: list[dict[str, Any]] = field(default_factory=list)
    subjects: list[str] = field(default_factory=list)
    evidence_ids: list[int] = field(default_factory=list)
    independent_count: int = 0
    risk: bool = False
    status: str = "pending"
    updated_at: float = field(default_factory=time.time)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class BiographyResult:
    umo: str
    member_id: str
    member_name: str
    tier: str
    points: int
    event_count: int
    span_days: float
    style: str
    content: str
    hidden: bool = False
    privacy_revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ChronicleVolume:
    umo: str
    volume_no: int
    title: str
    period_start: float
    period_end: float
    style: str
    content: str
    event_ids: list[int] = field(default_factory=list)
    privacy_revision: int = 0
    created_at: float = field(default_factory=time.time)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
