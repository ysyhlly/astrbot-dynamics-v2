"""Social & expression learning service with persona redlines and versioned rollback."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from ..defaults import (
    LEARNING_CATEGORIES,
    PERSONA_REDLINE_FORBIDDEN_PHRASES,
    PERSONA_REDLINE_POLICY,
)
from ..models import EvidenceTurn, LearningTrait, ReviewItem
from ..store import UnifiedMemoryStore
from .text_utils import jargon_matches

_EXPRESSION_PREFIX = "仅在轻松闲聊且意思已说清楚时，可参考："
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF]|\[(?:表情|Emoji|Face:[^\]]+)\]")
_PUNCT_RE = re.compile(r"[，。！？!?~～….,;；]")


class PersonaRedlineError(ValueError):
    """Raised when a proposed learning trait violates core persona immutability redlines."""


def validate_persona_redlines(
    category: str,
    trait_key: str,
    value: dict[str, Any],
    *,
    extra_forbidden: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Enforce persona redlines and qualify expression guidance."""
    if category not in LEARNING_CATEGORIES:
        raise PersonaRedlineError(f"Unsupported learning category '{category}'.")
    if not str(trait_key or "").strip() or len(str(trait_key)) > 80:
        raise PersonaRedlineError("trait_key must be 1..80 characters.")
    if not isinstance(value, dict):
        raise PersonaRedlineError("Learning trait value must be a JSON object.")

    blob = " ".join(str(v) for v in value.values()).casefold()
    for phrase in (*PERSONA_REDLINE_FORBIDDEN_PHRASES, *extra_forbidden):
        clean_p = str(phrase or "").strip()
        if clean_p and clean_p.casefold() in blob:
            raise PersonaRedlineError(f"Persona redline violated by forbidden directive '{clean_p}'.")

    cleaned = dict(value)
    if category == "expression_style":
        guidance = str(cleaned.get("guidance") or cleaned.get("text") or "").strip()
        if not guidance:
            raise PersonaRedlineError("expression_style requires non-empty guidance.")
        if not guidance.startswith(_EXPRESSION_PREFIX):
            guidance = _EXPRESSION_PREFIX + guidance
        if len(guidance) > 260:
            raise PersonaRedlineError("expression_style guidance exceeds 260 characters.")
        cleaned["guidance"] = guidance
        cleaned["applicability"] = {
            "group_chat": True,
            "task_support_correction": "excluded",
            "optional_not_every_turn": True,
        }
    elif category == "preference":
        stance = str(cleaned.get("stance", "like")).strip().lower()
        if stance not in {"like", "dislike", "boundary"}:
            raise PersonaRedlineError("preference stance must be like, dislike, or boundary.")
        cleaned["stance"] = stance
    return cleaned


def compute_member_balanced_stats(turns: list[EvidenceTurn]) -> dict[str, Any]:
    """Compute member-balanced typing & expression statistics so flooding cannot dominate."""
    by_member: dict[str, list[EvidenceTurn]] = defaultdict(list)
    for t in turns:
        if t.role == "user" and not t.hidden and t.text.strip():
            by_member[t.sender_id].append(t)
    if not by_member:
        return {"members": 0, "messages": 0, "balanced": {}}
    per_member_stats: list[dict[str, float]] = []
    used_msgs = 0
    for msgs in by_member.values():
        sample = msgs[-10:]  # Cap 10 messages per contributor (balanced)
        used_msgs += len(sample)
        n = len(sample)
        mean_chars = sum(len(m.text.strip()) for m in sample) / n
        short_rate = sum(1 for m in sample if len(m.text.strip()) <= 12) / n
        punct_rate = sum(1 for m in sample if _PUNCT_RE.search(m.text)) / n
        emoji_rate = sum(1 for m in sample if _EMOJI_RE.search(m.text)) / n
        per_member_stats.append(
            {
                "mean_chars": mean_chars,
                "short_rate": short_rate,
                "punctuation_rate": punct_rate,
                "emoji_rate": emoji_rate,
            }
        )
    dims = ("mean_chars", "short_rate", "punctuation_rate", "emoji_rate")
    balanced = {d: round(sum(s[d] for s in per_member_stats) / len(per_member_stats), 4) for d in dims}
    return {"members": len(by_member), "messages": used_msgs, "balanced": balanced}


class LearningService:
    """Manages redline-checked social/expression traits, unified review submission, and rollback."""

    def __init__(self, store: UnifiedMemoryStore) -> None:
        self.store = store

    def get_redlines(self) -> dict[str, Any]:
        saved = self.store.get_setting("persona_redlines", {}) or {}
        policy = str(saved.get("policy") or PERSONA_REDLINE_POLICY)
        custom = [str(p).strip() for p in (saved.get("custom_phrases") or []) if str(p).strip()]
        builtin = list(PERSONA_REDLINE_FORBIDDEN_PHRASES)
        return {
            "policy": policy,
            "builtin_phrases": builtin,
            "custom_phrases": custom,
            "forbidden_phrases": list(dict.fromkeys([*builtin, *custom])),
        }

    def update_redlines(self, *, policy: str | None = None, custom_phrases: list[str] | None = None) -> dict[str, Any]:
        cur = self.get_redlines()
        new_policy = cur["policy"] if policy is None else (str(policy).strip() or PERSONA_REDLINE_POLICY)
        new_custom = (
            cur["custom_phrases"]
            if custom_phrases is None
            else list(dict.fromkeys(str(p).strip()[:80] for p in custom_phrases if str(p).strip()))[:50]
        )
        self.store.set_setting("persona_redlines", {"policy": new_policy, "custom_phrases": new_custom})
        return self.get_redlines()

    def _extra_forbidden(self) -> tuple[str, ...]:
        saved = self.store.get_setting("persona_redlines", {}) or {}
        return tuple(str(p).strip() for p in (saved.get("custom_phrases") or []) if str(p).strip())

    def create_manual_trait(
        self,
        *,
        umo: str,
        persona_id: str,
        category: str,
        trait_key: str,
        value: dict[str, Any],
        member_id: str = "",
        evidence_ids: list[int] | None = None,
        reason: str = "admin_manual",
        auto_approve: bool = True,
        actor: str = "admin",
    ) -> dict[str, Any]:
        """Admin-facing trait creation enforcing persona redlines while allowing optional evidence_ids."""
        checked_value = validate_persona_redlines(
            category, trait_key, value, extra_forbidden=self._extra_forbidden()
        )
        clean_eids = [int(i) for i in dict.fromkeys(evidence_ids or []) if int(i) > 0]
        if category in {"slang", "expression_style"}:
            member_id = ""
        trait = LearningTrait(
            umo=umo,
            persona_id=persona_id,
            member_id=member_id,
            category=category,
            trait_key=trait_key.strip(),
            value=checked_value,
            evidence_ids=clean_eids,
        )
        if auto_approve:
            saved, _ = self.store.upsert_trait(trait, reason=reason, actor=actor)
            return {"status": "active", "trait": saved.to_dict()}
        review = self.store.enqueue_review(
            ReviewItem(
                umo=umo,
                persona_id=persona_id,
                domain="learning",
                kind="learning_trait",
                title=f"[{category}] {trait.trait_key}",
                payload={
                    "category": trait.category,
                    "member_id": trait.member_id,
                    "trait_key": trait.trait_key,
                    "value": trait.value,
                    "evidence_ids": trait.evidence_ids,
                },
                evidence_ids=trait.evidence_ids,
                reason=reason or self.get_redlines()["policy"],
            )
        )
        return {"status": "pending_review", "review": review.to_dict()}

    def update_trait(
        self,
        trait_id: int,
        *,
        value: dict[str, Any] | None = None,
        status: str | None = None,
        reason: str = "manual_edit",
        actor: str = "admin",
    ) -> dict[str, Any]:
        existing = self.store.get_trait(trait_id)
        if existing is None:
            raise KeyError(f"Learning trait {trait_id} not found.")
        checked_value = (
            validate_persona_redlines(
                existing.category, existing.trait_key, value, extra_forbidden=self._extra_forbidden()
            )
            if value is not None
            else None
        )
        updated = self.store.traits.update_trait(
            trait_id, value=checked_value, status=status, reason=reason, actor=actor
        )
        if updated is None:
            raise KeyError(f"Learning trait {trait_id} not found.")
        return {"trait": updated.to_dict(), "revisions": self.store.list_trait_revisions(trait_id)}

    def propose_trait(
        self,
        *,
        umo: str,
        persona_id: str,
        category: str,
        trait_key: str,
        value: dict[str, Any],
        evidence_ids: list[int],
        member_id: str = "",
        reason: str = "",
        auto_approve: bool = False,
    ) -> dict[str, Any]:
        """Validate persona redlines + evidence traceability, then enqueue review or apply directly."""
        clean_eids = [int(i) for i in dict.fromkeys(evidence_ids) if int(i) > 0]
        if not clean_eids:
            raise ValueError("Learning trait proposal requires at least one evidence_id.")
        valid_turns = self.store.get_evidence_by_ids(umo, clean_eids)
        if not valid_turns:
            raise ValueError("None of the cited evidence_ids exist in this UMO.")
        checked_value = validate_persona_redlines(
            category, trait_key, value, extra_forbidden=self._extra_forbidden()
        )
        if category in {"typing_habit", "preference", "relationship"} and not member_id:
            member_id = valid_turns[0].sender_id
        if category in {"slang", "expression_style"}:
            member_id = ""  # Group-level traits are never bound to one member
            if category == "expression_style":
                checked_value["statistics"] = compute_member_balanced_stats(valid_turns)

        trait = LearningTrait(
            umo=umo,
            persona_id=persona_id,
            member_id=member_id,
            category=category,
            trait_key=trait_key.strip(),
            value=checked_value,
            evidence_ids=[t.id for t in valid_turns],
        )
        if auto_approve:
            saved, _ = self.store.upsert_trait(trait, reason=reason or "auto", actor="system")
            return {"status": "active", "trait": saved.to_dict()}

        review = self.store.enqueue_review(
            ReviewItem(
                umo=umo,
                persona_id=persona_id,
                domain="learning",
                kind="learning_trait",
                title=f"[{category}] {trait.trait_key}",
                payload={
                    "category": trait.category,
                    "member_id": trait.member_id,
                    "trait_key": trait.trait_key,
                    "value": trait.value,
                    "evidence_ids": trait.evidence_ids,
                },
                evidence_ids=trait.evidence_ids,
                reason=reason or PERSONA_REDLINE_POLICY,
            )
        )
        return {"status": "pending_review", "review": review.to_dict()}

    def apply_review(self, review: ReviewItem, *, actor: str = "admin") -> LearningTrait:
        """Apply an approved learning_trait review item and record pre-state for rollback."""
        payload = review.payload
        checked_value = validate_persona_redlines(
            str(payload["category"]), str(payload["trait_key"]), dict(payload["value"])
        )
        trait = LearningTrait(
            umo=review.umo,
            persona_id=review.persona_id,
            member_id=str(payload.get("member_id", "")),
            category=str(payload["category"]),
            trait_key=str(payload["trait_key"]),
            value=checked_value,
            evidence_ids=[int(i) for i in payload.get("evidence_ids", review.evidence_ids)],
        )
        saved, before = self.store.upsert_trait(trait, reason=review.reason, actor=actor)
        self.store.set_review_status(
            review.id,
            "approved",
            actor=actor,
            before=before,
            target_id=str(saved.id),
        )
        return saved

    def rollback_review(self, review: ReviewItem, *, actor: str = "admin") -> dict[str, Any]:
        """Roll back an approved learning_trait review using its recorded trait_id/revision."""
        if not str(review.target_id).isdigit():
            raise ValueError("Review has no applied trait target_id to roll back.")
        trait_id = int(review.target_id)
        prev_rev = review.before.get("revision") if isinstance(review.before, dict) else None
        rolled = self.store.rollback_trait(trait_id, target_revision=prev_rev, actor=actor)
        self.store.set_review_status(review.id, "rolled_back", actor=actor)
        return {"review_id": review.id, "trait": rolled.to_dict() if rolled else None}

    def rollback_trait(self, trait_id: int, *, target_revision: int | None = None, actor: str = "admin") -> dict[str, Any]:
        rolled = self.store.rollback_trait(trait_id, target_revision=target_revision, actor=actor)
        if rolled is None:
            raise KeyError(f"Learning trait {trait_id} not found.")
        return rolled.to_dict()

    def build_reply_context_block(
        self,
        umo: str,
        *,
        persona_id: str = "",
        sender_id: str = "",
        query: str = "",
        config: dict[str, Any] | None = None,
    ) -> str:
        """Project active redline-safe learning traits into ReplyContext respecting runtime config."""
        cfg = config or {}
        if cfg.get("learning_enabled") is False:
            return ""
        allow_jargon = cfg.get("learning_jargon_enabled", True) is not False
        allow_expr = cfg.get("learning_expression_style_enabled", True) is not False
        max_jargon = max(0, int(cfg.get("learning_max_jargon_per_turn", 4) or 4))
        budget = max(200, int(cfg.get("learning_reply_projection_budget", 4000) or 4000))
        traits = self.store.list_traits(umo, persona_id=persona_id, status="active")
        if not traits:
            return ""
        lines: list[str] = []
        used_chars = 0
        jargon_used = 0
        for t in traits:
            line = ""
            if t.category == "slang":
                if not allow_jargon or jargon_used >= max_jargon:
                    continue
                if not query or jargon_matches(t.trait_key, query):
                    meaning = t.value.get("meaning") or t.value.get("text") or ""
                    line = f"- 群黑话「{t.trait_key}」: {meaning}"
                    jargon_used += 1
            elif t.category == "expression_style":
                if not allow_expr:
                    continue
                guidance = t.value.get("guidance") or ""
                if guidance:
                    line = f"- 群聊表达参考: {guidance}"
            elif t.member_id and (not sender_id or t.member_id == sender_id):
                summary = t.value.get("text") or t.value.get("topic") or str(t.value)
                line = f"- 成员({t.member_id})[{t.category}] {t.trait_key}: {summary}"
            if line:
                if used_chars + len(line) > budget:
                    break
                lines.append(line)
                used_chars += len(line) + 1
            if len(lines) >= 10:
                break
        return "\n".join(lines)
