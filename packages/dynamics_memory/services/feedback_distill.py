"""Expression lesson distillation, cross-group desensitization, and review/rollback governance."""

from __future__ import annotations

import asyncio
import json
import logging
from .feedback_quality import uncertain
import re
import time
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from ..defaults import (
    DEFAULT_CONFIG,
    FEEDBACK_DISTILL_SYSTEM_PROMPT,
    LESSON_KINDS,
    PERSONA_REDLINE_FORBIDDEN_PHRASES,
)
from ..models import ExpressionLesson, ReviewItem, UtteranceFeedback
from ..store import UnifiedMemoryStore
from .feedback_eval import _cfg_float, _cfg_int, _safe_int, find_redline_violation
from .feedback_utils import find_duplicate_lesson, is_timing_miss
from .learning import LearningService, PersonaRedlineError, _clip
from .text_utils import parse_json_object

logger = logging.getLogger("dynamics_memory.feedback_distill")

_DISTILL_CHAT_TIMEOUT_S = 90.0
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_QQ_ID_RE = re.compile(r"(?<!\d)[1-9]\d{5,11}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_GENERIC_STOP = frozenset({
    "bot", "assistant", "system", "user", "admin", "default", "group", "private", "qq",
    "aiocqhttp", "onebot", "groupmessage", "friendmessage", "群友", "大家", "群主", "管理员",
})


def _normalize_lesson_key(raw: str, fallback: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "_", str(raw or "").strip().lower()).strip("_")
    return (clean or fallback)[:64]


def _extract_umo_tokens(umo: str) -> set[str]:
    raw = str(umo or "").strip()
    if not raw:
        return set()
    tokens: set[str] = {raw}
    parts = [p.strip() for p in re.split(r"[:/|]+", raw) if p.strip()]
    for idx, part in enumerate(parts):
        if part.casefold() in _GENERIC_STOP:
            continue
        if len(part) >= 4 or (idx == len(parts) - 1 and len(part) >= 2):
            tokens.add(part)
    return tokens


class FeedbackDistillService:
    """Distills evaluated utterance cases into group-local and desensitized persona-global lessons."""

    def __init__(
        self,
        store: UnifiedMemoryStore,
        learning: LearningService,
        handle: ExtensionHandle,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.learning = learning
        self.handle = handle
        if config is not None:
            for k, v in DEFAULT_CONFIG.items():
                config.setdefault(k, v)
            self.config = config
        else:
            self.config = dict(DEFAULT_CONFIG)
        self.last_error: str = ""
        self.last_error_at: float = 0.0
        self._umo_locks: dict[str, asyncio.Lock] = {}

    def _get_umo_lock(self, key: str) -> asyncio.Lock:
        if len(self._umo_locks) > 512:
            self._umo_locks = {k: v for k, v in self._umo_locks.items() if v.locked()}
        lock = self._umo_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._umo_locks[key] = lock
        return lock

    def _select_provider_id(self) -> str:
        return str(
            self.config.get("feedback_eval_provider_id")
            or self.config.get("provider_settings_background_llm_provider_id")
            or self.config.get("learning_analysis_provider")
            or self.config.get("provider_settings_llm_provider_id")
            or ""
        ).strip()

    def _forbidden_phrases(self) -> list[str]:
        try:
            return list(self.learning.get_redlines().get("forbidden_phrases") or ())
        except Exception:
            return list(PERSONA_REDLINE_FORBIDDEN_PHRASES)

    def _collect_desensitize_terms(self, umo: str, cases: list[UtteranceFeedback]) -> tuple[set[str], set[str]]:
        names: set[str] = {c.target_member_name.strip() for c in cases if len(c.target_member_name.strip()) >= 2}
        for sql in (
            "SELECT DISTINCT sender_name AS n FROM evidence WHERE umo = ? AND role = 'user' AND hidden = 0 LIMIT 200",
            "SELECT DISTINCT member_name AS n FROM social_members WHERE umo = ? LIMIT 200",
        ):
            for r in self.store.fetchall(sql, (umo,)):
                nm = str(r["n"] or "").strip()
                if len(nm) >= 2 and nm.casefold() not in _GENERIC_STOP:
                    names.add(nm)

        slang: set[str] = set()
        for r in self.store.fetchall(
            "SELECT trait_key FROM learning_traits WHERE umo = ? AND category IN ('slang', 'jargon') AND status = 'active'",
            (umo,),
        ):
            if len(t := str(r["trait_key"] or "").strip()) >= 2:
                slang.add(t)
        for r in self.store.fetchall(
            "SELECT name, aliases_json FROM chronicle_culture WHERE umo = ? AND status IN ('approved', 'active')",
            (umo,),
        ):
            if len(nm := str(r["name"] or "").strip()) >= 2:
                slang.add(nm)
            aliases = self.store.loads_json(r["aliases_json"], [])
            if isinstance(aliases, list):
                slang.update(s for a in aliases if len(s := str(a or "").strip()) >= 2)
        return names, slang

    def _validate_desensitized_lesson(
        self, text: str, *, umo: str, member_names: set[str], group_slang: set[str]
    ) -> bool:
        """Return True iff text contains no PII, UMO/group IDs, member names, or group-only slang."""
        raw = str(text or "").strip()
        if not raw or _PHONE_RE.search(raw) or _QQ_ID_RE.search(raw) or _EMAIL_RE.search(raw) or _URL_RE.search(raw):
            return False
        lower = raw.casefold()
        if any(tok.casefold() in lower for tok in _extract_umo_tokens(umo) if tok):
            return False
        if any(
            clean.casefold() in lower
            for name in member_names
            if len(clean := str(name or "").strip()) >= 2 and clean.casefold() not in _GENERIC_STOP
        ):
            return False
        return not any(clean.casefold() in lower for term in group_slang if len(clean := str(term or "").strip()) >= 2)

    def _build_distill_prompt(self, cases: list[UtteranceFeedback], existing: list[ExpressionLesson]) -> str:
        payload = {
            "existing_lessons": [
                {
                    "scope_type": ls.scope_type, "lesson_key": ls.lesson_key, "kind": ls.kind,
                    "member_id": ls.member_id, "situation": _clip(ls.situation, 140),
                    "guidance": _clip(ls.guidance, 200), "effectiveness_score": ls.effectiveness_score,
                }
                for ls in existing[:24]
            ],
            "cases": [
                {
                    "id": c.id, "verdict": c.effective_verdict, "signal_type": c.signal_type,
                    "is_cold_room": bool(c.is_cold_room), "confidence": c.confidence, "reward": c.reward,
                    "human_verified": bool(c.human_verified), "target_member_id": c.target_member_id,
                    "trigger_text": _clip(c.trigger_text, 220), "reply_text": _clip(c.reply_text, 260),
                    "diagnosis": _clip(c.diagnosis, 220), "rewrite": _clip(c.effective_rewrite, 220), "tags": c.tags[:6],
                }
                for c in cases
            ],
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    async def distill_lessons(self, umo: str, *, persona_id: str = "", force: bool = False) -> dict[str, Any]:
        """Distill undistilled evaluated feedback cases into group and persona-global lessons."""
        async with self._get_umo_lock(umo or "__all__"):
            return await self._distill_lessons_unlocked(umo, persona_id=persona_id, force=force)

    async def _distill_lessons_unlocked(self, umo: str, *, persona_id: str = "", force: bool = False) -> dict[str, Any]:
        def _empty(reason: str, **extra: Any) -> dict[str, Any]:
            return {"distilled_cases": 0, "group_lessons": 0, "global_lessons": 0, "queued_reviews": 0, "skipped_reason": reason, **extra}

        if not umo:
            return _empty("empty_umo")
        if not force and self.config.get("feedback_learning_enabled", True) is False:
            return _empty("disabled")

        min_cases = max(1, _cfg_int(self.config, "feedback_distill_min_cases", 10))
        raw_cases = await self.store.arun(lambda: self.store.feedback.list_undistilled_cases(umo, persona_id=persona_id, limit=40))
        timing_cases = [c for c in raw_cases if is_timing_miss(c) or uncertain(c)]
        cases = [c for c in raw_cases if not is_timing_miss(c) and not uncertain(c)][:30]
        if timing_cases:
            await self.store.arun(lambda: self.store.feedback.mark_cases_distilled([c.id for c in timing_cases]))
        if not cases:
            return _empty("only_timing_miss" if timing_cases else "below_min_cases", timing_miss_skipped=len(timing_cases))
        if not force and len(cases) < min_cases:
            return _empty("below_min_cases", timing_miss_skipped=len(timing_cases))

        eff_persona = persona_id or next((c.persona_id for c in reversed(cases) if c.persona_id), "")

        def _load_ctx() -> tuple[list[ExpressionLesson], set[str], set[str], list[str]]:
            existing = self.store.feedback.list_active_lessons(umo, persona_id=eff_persona, include_global=True)
            names, slang = self._collect_desensitize_terms(umo, cases)
            return existing, names, slang, self._forbidden_phrases()

        existing_lessons, member_names, group_slang, forbidden = await self.store.arun(_load_ctx)
        prompt = self._build_distill_prompt(cases, existing_lessons)
        try:
            raw_reply = await self.handle.llm.chat(
                prompt, system=FEEDBACK_DISTILL_SYSTEM_PROMPT, provider_id=self._select_provider_id(),
                timeout=_DISTILL_CHAT_TIMEOUT_S, umo=umo,
            )
            parsed = parse_json_object(raw_reply)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self.last_error, self.last_error_at = err_msg[:240], time.time()
            logger.warning("Feedback distillation failed for %s: %s", umo, err_msg)
            return _empty("llm_error", error=err_msg)

        self.last_error, self.last_error_at = "", 0.0
        valid_ids = {c.id for c in cases}
        fallback_ids = [c.id for c in cases[:5]]
        cross_enabled = bool(self.config.get("feedback_cross_group_lessons_enabled", True))
        review_mode = str(self.config.get("feedback_lesson_review_mode", "auto") or "auto").strip().lower()

        candidates: list[ExpressionLesson] = []
        dedup_merged = 0
        dedup_skipped = 0
        pool_for_dedup: list[ExpressionLesson] = list(existing_lessons)
        for bucket_key, target_scope in (("group_lessons", "group"), ("persona_global_lessons", "persona_global")):
            raw_list = parsed.get(bucket_key)
            if not isinstance(raw_list, list):
                continue
            for idx, entry in enumerate(raw_list):
                if not isinstance(entry, dict):
                    continue
                guidance = str(entry.get("guidance") or "").strip()[:1000]
                situation = str(entry.get("situation") or "").strip()[:500]
                if not guidance:
                    continue
                kind = str(entry.get("kind") or "do").strip().lower()
                kind = kind if kind in LESSON_KINDS else "do"
                key = _normalize_lesson_key(str(entry.get("lesson_key") or ""), f"{target_scope}_{kind}_{idx + 1}")
                if find_redline_violation(f"{key} {situation} {guidance}", forbidden):
                    logger.debug("Dropped redline-violating lesson '%s' in %s", key, umo)
                    continue

                raw_src = entry.get("source_feedback_ids")
                src_ids = ([i for x in raw_src if (i := _safe_int(x)) is not None and i in valid_ids] if isinstance(raw_src, list) else []) or fallback_ids
                scope = target_scope
                lesson_umo = "" if scope == "persona_global" else umo
                member_id = "" if scope == "persona_global" else str(entry.get("member_id") or "").strip()[:120]

                if scope == "persona_global":
                    ok = self._validate_desensitized_lesson(f"{situation} {guidance}", umo=umo, member_names=member_names, group_slang=group_slang)
                    if not cross_enabled or not ok:
                        logger.debug("Downgrading persona_global lesson '%s' to group scope in %s", key, umo)
                        scope, lesson_umo = "group", umo

                cand = ExpressionLesson(
                    scope_type=scope, umo=lesson_umo, persona_id=eff_persona, member_id=member_id,
                    lesson_key=key, kind=kind, situation=situation, guidance=guidance,
                    source_feedback_ids=list(dict.fromkeys(src_ids)),
                    confidence=max(0.0, min(1.0, _cfg_float(entry, "confidence", 0.75))),
                    status="pending_review" if review_mode == "review_queue" else "active",
                )
                dup = find_duplicate_lesson(cand, pool_for_dedup)
                if dup is not None:
                    if dup.id <= 0:
                        # Duplicate inside the same distillation batch -> merge source_feedback_ids and skip duplicate.
                        dup.source_feedback_ids = list(dict.fromkeys([*dup.source_feedback_ids, *cand.source_feedback_ids]))[:50]
                        dedup_skipped += 1
                        continue
                    # Near-duplicate of an existing active lesson -> update in-place under the existing key.
                    cand.lesson_key = dup.lesson_key
                    dedup_merged += 1
                candidates.append(cand)
                pool_for_dedup.append(cand)

        case_ev_map = {c.id: list(c.evidence_ids) for c in cases}
        max_avoid = max(1, _cfg_int(self.config, "feedback_max_active_avoid_lessons", 6))

        def _commit() -> tuple[int, int, int, int]:
            g_cnt, gl_cnt, q_cnt = 0, 0, 0
            for ls in candidates:
                if review_mode == "review_queue":
                    resolved_ev_ids = list(
                        dict.fromkeys(
                            eid
                            for fid in ls.source_feedback_ids
                            for eid in case_ev_map.get(fid, ())
                            if int(eid) > 0
                        )
                    )[:20]
                    self.store.enqueue_review(ReviewItem(
                        umo=umo, persona_id=eff_persona, domain="learning", kind="expression_lesson",
                        title=f"[{ls.scope_type}/{ls.kind}] {ls.lesson_key}", payload=ls.to_dict(),
                        evidence_ids=resolved_ev_ids, reason=f"发言效果提炼策略（{ls.scope_type}）",
                    ))
                    q_cnt += 1
                else:
                    saved, _ = self.store.feedback.upsert_lesson(ls, reason="feedback_distill", actor="system")
                    if saved.scope_type == "persona_global":
                        gl_cnt += 1
                    else:
                        g_cnt += 1
            archived_avoid = self.store.feedback.enforce_avoid_lesson_cap(
                umo, persona_id=eff_persona, max_avoid=max_avoid
            )
            self.store.feedback.mark_cases_distilled([c.id for c in cases])
            return g_cnt, gl_cnt, q_cnt, archived_avoid

        g_cnt, gl_cnt, q_cnt, archived_avoid = await self.store.arun(_commit)
        return {
            "distilled_cases": len(cases),
            "timing_miss_skipped": len(timing_cases),
            "group_lessons": g_cnt,
            "global_lessons": gl_cnt,
            "queued_reviews": q_cnt,
            "dedup_merged": dedup_merged,
            "dedup_skipped": dedup_skipped,
            "archived_avoid_lessons": archived_avoid,
            "skipped_reason": "",
        }

    # ---- Unified Review Queue Approval & Rollback -------------------------

    def apply_review(self, review: ReviewItem, *, actor: str = "admin") -> dict[str, Any]:
        """Approve a queued expression_lesson review item after persona redline verification."""
        payload = review.payload if isinstance(review.payload, dict) else {}
        guidance = str(payload.get("guidance") or "").strip()[:1000]
        situation = str(payload.get("situation") or "").strip()[:500]
        key = _normalize_lesson_key(str(payload.get("lesson_key") or ""), f"lesson_{review.id}")
        if not guidance:
            raise ValueError("Expression lesson review payload requires non-empty guidance.")
        if viol := find_redline_violation(f"{key} {situation} {guidance}", self._forbidden_phrases()):
            raise PersonaRedlineError(f"Persona redline violated by forbidden directive '{viol}'.")

        scope = "persona_global" if str(payload.get("scope_type") or "") == "persona_global" else "group"
        kind = str(payload.get("kind") or "do").strip().lower()
        kind = kind if kind in LESSON_KINDS else "do"
        raw_src = payload.get("source_feedback_ids", review.evidence_ids)
        src_ids = [i for x in (raw_src if isinstance(raw_src, list) else []) if (i := _safe_int(x)) is not None and i > 0]
        lesson = ExpressionLesson(
            scope_type=scope, umo="" if scope == "persona_global" else str(payload.get("umo") or review.umo),
            persona_id=str(payload.get("persona_id") or review.persona_id),
            member_id="" if scope == "persona_global" else str(payload.get("member_id") or ""),
            lesson_key=key, kind=kind, situation=situation, guidance=guidance,
            examples=list(payload.get("examples") or []) if isinstance(payload.get("examples"), list) else [],
            source_feedback_ids=src_ids, confidence=max(0.0, min(1.0, _cfg_float(payload, "confidence", 0.75))),
            status="active",
        )
        saved, before = self.store.feedback.upsert_lesson(lesson, reason=review.reason or "review_approved", actor=actor)
        self.store.set_review_status(review.id, "approved", actor=actor, before=before, target_id=str(saved.id))
        return {"review_id": review.id, "domain": "learning", "status": "approved", "lesson": saved.to_dict()}

    def rollback_review(self, review: ReviewItem, *, actor: str = "admin") -> dict[str, Any]:
        """Roll back an approved expression_lesson review item to its previous revision."""
        if not str(review.target_id).isdigit():
            raise ValueError("Review has no applied lesson target_id to roll back.")
        lesson_id = int(review.target_id)
        prev_rev = review.before.get("revision") if isinstance(review.before, dict) and review.before else None
        rolled = self.store.feedback.rollback_lesson(lesson_id, target_revision=prev_rev, actor=actor)
        self.store.set_review_status(review.id, "rolled_back", actor=actor)
        return {"review_id": review.id, "domain": "learning", "status": "rolled_back", "lesson": rolled.to_dict() if rolled else None}
