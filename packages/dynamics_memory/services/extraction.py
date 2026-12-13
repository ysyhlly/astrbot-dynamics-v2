"""Unified Turn-Extraction Pipeline & Cross-Domain Review/Rollback Coordinator."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from ..defaults import DEFAULT_CONFIG, UNIFIED_EXTRACTION_SYSTEM_PROMPT
from ..models import EvidenceTurn, MemoryRecord, ReviewItem, compute_ttl
from ..store import UnifiedMemoryStore
from .chronicle import ChronicleService
from .learning import LearningService, PersonaRedlineError
from .text_utils import build_fts_query, has_substantive_signal, index_text, parse_json_object

logger = logging.getLogger("dynamics_memory.extraction")

_MAX_BATCH_POISON_RETRIES = 2
_EXTRACTION_CHAT_TIMEOUT_S = 90.0
_EXTRACTION_EMBED_TIMEOUT_S = 12.0


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any, default: float, *, low: float = 0.0, high: float = 1.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(low, min(high, num))


def _valid_evidence_ids(raw_ids: Any, valid_ids: set[int]) -> list[int]:
    if not isinstance(raw_ids, list):
        return []
    out: list[int] = []
    for raw in raw_ids:
        parsed = _safe_int(raw)
        if parsed is not None and parsed in valid_ids and parsed not in out:
            out.append(parsed)
    return out


class UnifiedExtractionService:
    """Single batched LLM pass extracting Memory facts, Learning traits, and Chronicle moments/culture."""

    def __init__(
        self,
        store: UnifiedMemoryStore,
        learning: LearningService,
        chronicle: ChronicleService,
        handle: ExtensionHandle,
        config: dict[str, Any] | None = None,
        *,
        feedback_distill: Any = None,
        followup_queue: Any = None,
    ) -> None:
        self.store = store
        self.learning = learning
        self.chronicle = chronicle
        self.handle = handle
        self.feedback_distill = feedback_distill
        self.followup_queue = followup_queue
        if config is not None:
            for k, v in DEFAULT_CONFIG.items():
                config.setdefault(k, v)
            self.config = config
        else:
            self.config = dict(DEFAULT_CONFIG)
        self._embed_warned = False
        self._poison_counts: dict[tuple[int, ...], int] = {}
        self._umo_locks: dict[str, asyncio.Lock] = {}
        self.last_error: str = ""
        self.last_error_at: float = 0.0

    def _get_umo_lock(self, umo: str) -> asyncio.Lock:
        if len(self._umo_locks) > 512:
            self._umo_locks = {k: v for k, v in self._umo_locks.items() if v.locked()}
        lock = self._umo_locks.get(umo)
        if lock is None:
            lock = asyncio.Lock()
            self._umo_locks[umo] = lock
        return lock

    def _record_poison(self, batch_key: tuple[int, ...]) -> bool:
        """Increment failure count for a batch; return True once retry budget is exhausted."""
        if len(self._poison_counts) > 256:
            self._poison_counts.clear()
        count = self._poison_counts.get(batch_key, 0) + 1
        self._poison_counts[batch_key] = count
        return count >= _MAX_BATCH_POISON_RETRIES

    async def extract_pending_turns(
        self,
        umo: str,
        *,
        persona_id: str = "",
        batch_size: int | None = None,
        min_turns: int | None = None,
    ) -> dict[str, Any]:
        """Run a single unified extraction pass over unextracted evidence turns for one UMO."""
        async with self._get_umo_lock(umo):
            return await self._extract_pending_turns_unlocked(
                umo, persona_id=persona_id, batch_size=batch_size, min_turns=min_turns
            )

    async def _extract_pending_turns_unlocked(
        self,
        umo: str,
        *,
        persona_id: str = "",
        batch_size: int | None = None,
        min_turns: int | None = None,
    ) -> dict[str, Any]:
        limit = max(1, int(batch_size or self.config["extraction_batch_size"]))
        threshold = max(1, int(min_turns if min_turns is not None else self.config["extraction_min_turns"]))
        turns = await self.store.arun(lambda: self.store.list_unextracted_evidence(umo, limit=limit))
        if len(turns) < threshold:
            return {"skipped": True, "reason": "below_min_turns", "pending_turns": len(turns)}

        # Keep the activation threshold independent from the size of a generation.
        # Retry only a smaller prefix after invalid JSON. The suffix stays pending.
        route = (self.config.get("provider_settings_background_llm_provider_id")
                 or self.config.get("learning_analysis_provider")
                 or self.config.get("provider_settings_llm_provider_id") or "")
        if "qwen4-35b-a3b-cyber" in str(route).lower():
            turns = turns[:7]
        while len(turns) > 1 and tuple(t.id for t in turns) in self._poison_counts:
            turns = turns[:max(1, len(turns) // 2)]
        turn_ids = [t.id for t in turns]
        batch_key = tuple(turn_ids)
        if not has_substantive_signal(turns):
            await self.store.arun(lambda: self.store.mark_evidence_extracted(turn_ids))
            self._poison_counts.pop(batch_key, None)
            return {"skipped": True, "reason": "no_substantive_signal", "processed_turns": len(turn_ids)}

        effective_persona = persona_id or next((t.persona_id for t in reversed(turns) if t.persona_id), "")
        tok = str(self.config.get("tokenizer", "builtin"))

        def _load_existing() -> list[dict[str, Any]]:
            batch_q = build_fts_query(" ".join(t.text[:160] for t in turns), tokenizer=tok, max_terms=16)
            matched = (
                [rec.to_dict() for rec, _ in self.store.search_memories_fts(umo, batch_q, persona_id=effective_persona, limit=6)]
                if batch_q
                else []
            )
            recent = self.store.list_memories(umo, persona_id=effective_persona, limit=6)["items"]
            merged: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for m in (*matched, *recent):
                mid = int(m.get("id") or 0)
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    merged.append(m)
            return merged[:10]

        existing = await self.store.arun(_load_existing)
        prompt = self._build_batch_prompt(turns, existing)

        llm_pid = str(route).strip()
        try:
            raw_reply = await self.handle.llm.chat(
                prompt,
                system=UNIFIED_EXTRACTION_SYSTEM_PROMPT,
                provider_id=llm_pid,
                timeout=_EXTRACTION_CHAT_TIMEOUT_S,
                umo=umo,
            )
            extracted = parse_json_object(raw_reply)
            for key in ("memories", "traits", "events", "culture"):
                if key in extracted and not isinstance(extracted[key], list):
                    raise ValueError(f"Invalid extraction list: {key}")
        except Exception as exc:
            import time as _t

            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self.last_error = err_msg[:240]
            self.last_error_at = _t.time()
            # Only poison-count deterministic JSON/payload parse errors; never silently drop turns on transient LLM outage.
            is_parse_err = isinstance(exc, (ValueError, json.JSONDecodeError, TypeError))
            poisoned = self._record_poison(batch_key) if is_parse_err else False
            if poisoned and len(turn_ids) > 1:
                poisoned = False
            if poisoned:
                logger.warning("Marking poisoned extraction batch for %s after repeated parse failure: %s", umo, err_msg)
                await self.store.arun(lambda: self.store.mark_evidence_extracted(turn_ids))
                self._poison_counts.pop(batch_key, None)
            else:
                logger.warning("Unified extraction failed for %s (will retry): %s", umo, err_msg)
            return {
                "skipped": False,
                "error": err_msg,
                "poisoned": poisoned,
                "processed_turns": len(turn_ids) if poisoned else 0,
            }
        self.last_error = ""
        self.last_error_at = 0.0

        try:
            summary = await self.apply_extraction_payload(umo, effective_persona, turns, extracted)
        except Exception as exc:
            logger.warning("Unexpected error applying extraction payload for %s: %s", umo, exc)
            summary = {"error": str(exc)}
        finally:
            await self.store.arun(lambda: self.store.mark_evidence_extracted(turn_ids))
            for key in list(self._poison_counts):
                if key and key[0] == turn_ids[0]:
                    self._poison_counts.pop(key, None)
        summary["processed_turns"] = len(turn_ids)
        return summary

    def _build_batch_prompt(self, turns: list[EvidenceTurn], existing_memories: list[dict[str, Any]]) -> str:
        payload = {
            "existing_memories": [
                {"id": m["id"], "atom_type": m["atom_type"], "content": str(m["content"])[:200]}
                for m in existing_memories[:10]
            ],
            "evidence": [
                {
                    "id": t.id,
                    "uid": t.sender_id,
                    "name": t.sender_name or t.sender_id,
                    "role": t.role,
                    "ts": round(t.timestamp, 1),
                    "text": t.text[:400],
                }
                for t in turns
            ],
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    async def apply_extraction_payload(
        self,
        umo: str,
        persona_id: str,
        turns: list[EvidenceTurn],
        extracted: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist validated memories, learning trait proposals, chronicle events, and culture items."""
        valid_ids = {t.id for t in turns}
        tokenizer = str(self.config.get("tokenizer", "builtin"))
        stats = {
            "memories_added": 0,
            "conflicts_queued": 0,
            "traits_queued": 0,
            "traits_rejected_redline": 0,
            "events_admitted": 0,
            "events_queued": 0,
            "culture_approved": 0,
            "culture_queued": 0,
            "items_skipped": 0,
        }

        # 1. Memories + optional batch embedding + supersede conflict queueing
        raw_mem_list = extracted.get("memories")
        raw_memories = (
            [m for m in raw_mem_list if isinstance(m, dict) and str(m.get("content") or "").strip()]
            if isinstance(raw_mem_list, list)
            else []
        )
        embeddings: list[list[float] | None] = [None] * len(raw_memories)
        if raw_memories and self.config.get("enable_vectors", True):
            embed_pid = str(self.config.get("embedding_provider_id", "")).strip()
            try:
                vecs = await self.handle.llm.embed(
                    [str(m["content"]).strip() for m in raw_memories],
                    provider_id=embed_pid,
                    timeout=_EXTRACTION_EMBED_TIMEOUT_S,
                    umo=umo,
                )
                if len(vecs) == len(raw_memories):
                    embeddings = vecs
            except Exception as exc:
                if not self._embed_warned:
                    self._embed_warned = True
                    logger.warning(
                        "Memory embedding unavailable during extraction (provider_id=%r): %s; storing BM25-only.",
                        embed_pid,
                        exc,
                    )

        saved_memories: list[MemoryRecord] = []
        for idx, item in enumerate(raw_memories):
            try:
                eids = _valid_evidence_ids(item.get("evidence_ids"), valid_ids)
                if not eids:
                    stats["items_skipped"] += 1
                    continue
                atom_type = str(item.get("atom_type") or "factual").strip().lower()
                importance = _safe_float(item.get("importance"), 0.5)
                confidence = _safe_float(item.get("confidence"), 0.7)
                ttl_days, decay_type = compute_ttl(atom_type, importance)
                content = str(item["content"]).strip()[:1000]
                raw_entities = item.get("entities")
                entities = (
                    [str(e).strip() for e in raw_entities if str(e or "").strip()][:12]
                    if isinstance(raw_entities, list)
                    else []
                )
                record = MemoryRecord(
                    umo=umo,
                    persona_id=persona_id,
                    atom_type=atom_type,
                    content=content,
                    entities=entities,
                    evidence_ids=eids,
                    importance=importance,
                    confidence=confidence,
                    decay_type=decay_type.value,
                    ttl_days=ttl_days,
                )
                saved = await self.store.arun(
                    lambda r=record, emb=embeddings[idx]: self.store.add_memory(
                        r, indexed_tokens=index_text(r.content, tokenizer=tokenizer), embedding=emb
                    )
                )
                saved_memories.append(saved)
                stats["memories_added"] += 1

                raw_supersedes = item.get("supersedes")
                if isinstance(raw_supersedes, list):
                    for raw_old in raw_supersedes:
                        old_id = _safe_int(raw_old)
                        if old_id is None or old_id <= 0:
                            continue
                        old_mem = await self.store.arun(lambda oid=old_id: self.store.get_memory(oid))
                        if old_mem is None or old_mem.umo != umo or old_mem.status != "active":
                            continue
                        await self.store.arun(
                            lambda om=old_mem, nm=saved: self.store.enqueue_review(
                                ReviewItem(
                                    umo=umo,
                                    persona_id=persona_id,
                                    domain="memory",
                                    kind="memory_conflict",
                                    target_id=str(om.id),
                                    title=f"记忆冲突取代 #{om.id} -> #{nm.id}",
                                    payload={"old_memory_id": om.id, "new_memory_id": nm.id, "new_content": nm.content},
                                    before={"status": om.status, "superseded_by": om.superseded_by},
                                    evidence_ids=nm.evidence_ids,
                                    reason="新记忆与旧记忆冲突，待确认是否取代旧记忆",
                                )
                            )
                        )
                        stats["conflicts_queued"] += 1
            except Exception as exc:
                logger.debug("Skipped malformed memory candidate: %s", exc)
                stats["items_skipped"] += 1

        # 2. Social & Expression Learning Traits (strictly redline-checked -> review_queue)
        raw_traits = extracted.get("traits")
        for item in raw_traits if isinstance(raw_traits, list) else []:
            if not isinstance(item, dict):
                stats["items_skipped"] += 1
                continue
            eids = _valid_evidence_ids(item.get("evidence_ids"), valid_ids)
            if not eids:
                stats["items_skipped"] += 1
                continue
            try:
                val = item.get("value") if isinstance(item.get("value"), dict) else {"text": str(item.get("value") or "")}
                await self.store.arun(
                    lambda it=item, ids=eids, v=val: self.learning.propose_trait(
                        umo=umo,
                        persona_id=persona_id,
                        category=str(it.get("category") or ""),
                        trait_key=str(it.get("trait_key") or ""),
                        value=v,
                        evidence_ids=ids,
                        member_id=str(it.get("member_id") or ""),
                        reason=str(it.get("reason") or ""),
                        auto_approve=False,
                    )
                )
                stats["traits_queued"] += 1
            except (PersonaRedlineError, ValueError, TypeError) as exc:
                logger.debug("Dropped learning trait candidate: %s", exc)
                stats["traits_rejected_redline"] += 1

        # 3. Chronicle Events
        raw_events = extracted.get("events")
        for item in raw_events if isinstance(raw_events, list) else []:
            if not isinstance(item, dict):
                stats["items_skipped"] += 1
                continue
            try:
                res = await self.store.arun(lambda it=item: self.chronicle.submit_event(umo, it, turns))
                if res["status"] == "admitted":
                    stats["events_admitted"] += 1
                else:
                    stats["events_queued"] += 1
            except (ValueError, TypeError) as exc:
                logger.debug("Dropped chronicle event candidate: %s", exc)
                stats["items_skipped"] += 1

        # 4. Chronicle Culture / Memes
        raw_culture = extracted.get("culture")
        for item in raw_culture if isinstance(raw_culture, list) else []:
            if not isinstance(item, dict):
                stats["items_skipped"] += 1
                continue
            try:
                res = await self.store.arun(lambda it=item: self.chronicle.submit_culture(umo, it, turns))
                if res["status"] == "approved":
                    stats["culture_approved"] += 1
                else:
                    stats["culture_queued"] += 1
            except (ValueError, TypeError) as exc:
                logger.debug("Dropped chronicle culture candidate: %s", exc)
                stats["items_skipped"] += 1

        if saved_memories and self.followup_queue is not None:
            try:
                stats["followups_captured"] = await self.store.arun(
                    lambda: self.followup_queue.capture_from_extraction(
                        umo, turns, saved_memories, persona_id=persona_id
                    )
                )
            except Exception as exc:
                logger.debug("Followup cue capture skipped: %s", exc)

        return stats

    # ---- Unified Review Queue Actions (Approve / Reject / Rollback) -------

    def approve_review(self, review_id: int, *, actor: str = "admin") -> dict[str, Any]:
        item = self.store.get_review(review_id)
        if item is None:
            raise KeyError(f"Review item {review_id} not found.")
        if item.status != "pending":
            raise ValueError(f"Review item {review_id} is '{item.status}', expected 'pending'.")

        if item.kind == "memory_conflict":
            old_id = int(item.payload["old_memory_id"])
            new_id = int(item.payload["new_memory_id"])
            old_mem = self.store.get_memory(old_id)
            before = {"status": old_mem.status, "superseded_by": old_mem.superseded_by} if old_mem else {}
            self.store.update_memory_status(old_id, "superseded", superseded_by=new_id)
            self.store.set_review_status(item.id, "approved", actor=actor, before=before)
            return {"review_id": item.id, "domain": "memory", "status": "approved", "superseded_memory_id": old_id}

        if item.kind == "learning_trait":
            trait = self.learning.apply_review(item, actor=actor)
            return {"review_id": item.id, "domain": "learning", "status": "approved", "trait": trait.to_dict()}

        if item.kind == "expression_lesson":
            if self.feedback_distill is None:
                raise ValueError("Expression lesson review handler is not configured.")
            return self.feedback_distill.apply_review(item, actor=actor)

        if item.kind in {"chronicle_event", "chronicle_culture"}:
            return self.chronicle.apply_review(item, actor=actor)

        raise ValueError(f"Unsupported review kind '{item.kind}'.")

    def reject_review(self, review_id: int, *, actor: str = "admin") -> dict[str, Any]:
        item = self.store.get_review(review_id)
        if item is None:
            raise KeyError(f"Review item {review_id} not found.")
        if item.status != "pending":
            raise ValueError(f"Review item {review_id} is '{item.status}', expected 'pending'.")
        if item.kind in {"chronicle_event", "chronicle_culture"}:
            return self.chronicle.reject_review(item, actor=actor)
        self.store.set_review_status(item.id, "rejected", actor=actor)
        return {"review_id": item.id, "domain": item.domain, "status": "rejected"}

    def rollback_review(self, review_id: int, *, actor: str = "admin") -> dict[str, Any]:
        item = self.store.get_review(review_id)
        if item is None:
            raise KeyError(f"Review item {review_id} not found.")
        if item.status != "approved":
            raise ValueError(f"Only approved review items can be rolled back (got '{item.status}').")

        if item.kind in {"memory_conflict", "memory_self_correction"}:
            old_id = int(item.payload["old_memory_id"])
            prev_status = str(item.before.get("status", "active"))
            prev_sup = item.before.get("superseded_by") if isinstance(item.before, dict) else None
            self.store.update_memory_status(
                old_id,
                prev_status,
                superseded_by=int(prev_sup) if prev_sup is not None else None,
                clear_superseded=prev_sup is None,
            )
            if item.kind == "memory_self_correction":
                new_id = _safe_int(item.payload.get("new_memory_id"))
                if new_id is not None and new_id > 0:
                    self.store.update_memory_status(new_id, "rolled_back")
            self.store.set_review_status(item.id, "rolled_back", actor=actor)
            return {"review_id": item.id, "domain": "memory", "status": "rolled_back", "restored_memory_id": old_id}

        if item.kind == "learning_trait":
            return self.learning.rollback_review(item, actor=actor)

        if item.kind == "expression_lesson":
            if self.feedback_distill is None:
                raise ValueError("Expression lesson review handler is not configured.")
            return self.feedback_distill.rollback_review(item, actor=actor)

        if item.kind in {"chronicle_event", "chronicle_culture"}:
            return self.chronicle.rollback_review(item, actor=actor)

        raise ValueError(f"Unsupported review kind '{item.kind}'.")

    def run_maintenance(self, umo: str) -> dict[str, int]:
        """Run periodic forgetting/archiving and exact-duplicate memory cleanup per runtime config."""
        import time

        archived = 0
        deduped = 0
        if self.config.get("forgetting_agent_auto_cleanup_enabled", True):
            days_th = max(1.0, float(self.config.get("forgetting_agent_cleanup_days_threshold", 120) or 120))
            raw_imp = self.config.get("forgetting_agent_cleanup_importance_threshold")
            imp_th = max(0.0, 0.25 if raw_imp is None or raw_imp == "" else float(raw_imp))
            target_status = "dormant" if self.config.get("forgetting_agent_auto_archived_enabled", True) else "forgotten"
            cutoff = time.time() - days_th * 86400.0
            cur = self.store.execute(
                "UPDATE memories SET status = ? WHERE umo = ? AND status = 'active' AND last_accessed_at < ? AND importance < ?",
                (target_status, umo, cutoff, imp_th),
            )
            archived = int(cur.rowcount or 0)
        if self.config.get("memory_dedup_enabled", True):
            rows = self.store.fetchall(
                "SELECT id, content FROM memories WHERE umo = ? AND status = 'active' ORDER BY importance DESC, id DESC LIMIT 400",
                (umo,),
            )
            seen: set[str] = set()
            for r in rows:
                norm = " ".join(str(r["content"] or "").strip().casefold().split())
                if not norm:
                    continue
                if norm in seen:
                    self.store.update_memory_status(int(r["id"]), "superseded")
                    deduped += 1
                else:
                    seen.add(norm)
        return {"archived": archived, "deduped": deduped}
