"""Hybrid Recall Engine (BM25/FTS5 + Vector + Rerank + Evidence Traceability + Conflict Detection)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import re
import time
from collections.abc import Sequence
from typing import Any

from chat_dynamics.sdk import BUILTIN_PROVIDER_ID, ExtensionHandle

from ..defaults import DEFAULT_CONFIG
from ..models import DecayType, MemoryRecord, RecallHit, compute_decay_score
from ..store import UnifiedMemoryStore
from .speaker_recall import (
    apply_protagonist_weighting,
    build_speaker_rerank_query,
    detect_speaker_recall_intent,
    extract_query_person_focus,
    is_private_umo,
    merge_speaker_hits,
    resolve_mentioned_members,
    resolve_recall_umos,
    resolve_speaker_identities,
)
from .text_utils import (
    assemble_balanced_hits,
    build_fts_query,
    context_excerpt,
    format_memory_time_tag,
    has_negation_polarity,
    scoring_excerpt,
    tokenize,
)
from .vector_cache import MemoryVectorCache

logger = logging.getLogger("dynamics_memory.recall")

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_has_negation_polarity = has_negation_polarity


def estimate_tokens(text: str) -> int:
    """Fast bilingual token estimate (~0.7 tok/CJK char, ~0.25 tok/other char)."""
    if not text:
        return 0
    cjk = len(_CJK_CHAR_RE.findall(text))
    other = len(text) - cjk
    return max(1, int(round(cjk * 0.7 + other * 0.25)))


def normalize_bm25_scores(rows: list[tuple[MemoryRecord, float]]) -> list[tuple[MemoryRecord, float]]:
    """Normalize SQLite FTS5 bm25() scores (lower/more-negative is better) into [0, 1]."""
    if not rows:
        return []
    raw_scores = [score for _, score in rows]
    max_s, min_s = max(raw_scores), min(raw_scores)
    if abs(max_s - min_s) < 1e-9:
        out: list[tuple[MemoryRecord, float]] = []
        for rec, raw in rows:
            val = max(0.05, min(0.85, abs(raw) / (abs(raw) + 2.0))) if raw < 0 else 0.5
            out.append((rec, val))
        return out
    span = max_s - min_s
    return [(rec, 0.2 + 0.8 * (max_s - raw) / span) for rec, raw in rows]


def fuse_scores(
    bm25_hits: list[tuple[MemoryRecord, float]],
    vector_hits: list[tuple[MemoryRecord, float]],
    *,
    top_k: int = 8,
    bm25_weight: float = 0.5,
    vector_weight: float | None = None,
    agreement_bonus: float = 0.15,
    temporal_weight: float = 0.12,
    decay_half_life_days: float | None = None,
    protected_importance_threshold: float = 0.0,
    now: float | None = None,
) -> list[RecallHit]:
    """Score-level hybrid fusion with cross-route agreement bonus and temporal decay."""
    if not bm25_hits and not vector_hits:
        return []
    bw = max(0.0, float(bm25_weight))
    if vector_weight is not None:
        vw = max(0.0, float(vector_weight))
        tot_w = bw + vw
        weight = (bw / tot_w) if tot_w > 1e-9 else 0.5
    else:
        weight = min(1.0, bw)
    t_weight = min(1.0, max(0.0, float(temporal_weight)))
    bm25_rank = {rec.id: idx for idx, (rec, _) in enumerate(bm25_hits)}
    vec_rank = {rec.id: idx for idx, (rec, _) in enumerate(vector_hits)}
    bm25_map = {rec.id: score for rec, score in bm25_hits}
    vec_map = {rec.id: score for rec, score in vector_hits}
    records: dict[int, MemoryRecord] = {rec.id: rec for rec, _ in bm25_hits}
    for rec, _ in vector_hits:
        records.setdefault(rec.id, rec)

    def _norm(items: list[tuple[MemoryRecord, float]]) -> dict[int, float]:
        if not items:
            return {}
        vals = {r.id: float(s) for r, s in items}
        lo, hi = min(vals.values()), max(vals.values())
        if 0.0 <= lo and hi <= 1.0:
            return vals
        if hi - lo < 1e-9:
            return {k: (v / (v + 1.0) if v > 0 else 0.5) for k, v in vals.items()}
        return {k: 0.15 + 0.85 * (v - lo) / (hi - lo) for k, v in vals.items()}

    b_norm, v_norm = _norm(bm25_hits), _norm(vector_hits)
    span = max(len(bm25_hits), len(vector_hits), 1)
    ref_time = time.time() if now is None else now
    fused: list[RecallHit] = []

    both_routes = bool(b_norm) and bool(v_norm)
    for mid, rec in records.items():
        if both_routes:
            base = weight * b_norm.get(mid, 0.0) + (1.0 - weight) * v_norm.get(mid, 0.0)
        elif mid in b_norm:
            base = b_norm[mid]
        else:
            base = v_norm.get(mid, 0.0)
        if agreement_bonus > 0 and mid in bm25_rank and mid in vec_rank:
            gap = abs(bm25_rank[mid] - vec_rank[mid])
            base += agreement_bonus * (1.0 - gap / span)
        if decay_half_life_days is not None and float(decay_half_life_days) > 0:
            anchor_ts = rec.created_at if rec.created_at and rec.created_at > 0 else rec.last_accessed_at
            age_days = max(0.0, (ref_time - anchor_ts) / 86400.0)
            t_score = compute_decay_score(DecayType.EXPONENTIAL, float(decay_half_life_days) * 2.0, age_days)
        else:
            t_score = rec.temporal_score(ref_time)
        if protected_importance_threshold > 0 and rec.importance >= protected_importance_threshold and t_score < 0.7:
            t_score = 0.7
        final = base * ((1.0 - t_weight) + t_weight * t_score) * (0.85 + 0.3 * max(0.0, min(1.0, rec.importance)))
        fused.append(
            RecallHit(
                memory_id=mid,
                content=rec.content,
                score=round(final, 6),
                bm25_score=round(bm25_map[mid], 6) if mid in bm25_map else None,
                vector_score=round(vec_map[mid], 6) if mid in vec_map else None,
                temporal_score=round(t_score, 6),
                atom_type=rec.atom_type,
                evidence_ids=list(rec.evidence_ids),
                metadata=dict(rec.metadata),
                created_at=float(rec.created_at or 0.0),
            )
        )

    fused.sort(key=lambda h: (-h.score, h.memory_id))
    return fused[: max(1, int(top_k))]


def passes_group_threshold(hit: RecallHit, query: str, sender_id: str) -> bool:
    if hit.score >= 0.40 or (hit.rerank_score or 0) >= 0.35:
        return True
    # Narrow rescue only when the speaker's own words overlap the question.
    if hit.score < 0.35 or not sender_id or "我" not in query:
        return False
    terms = set(re.findall(r"(?=([\u4e00-\u9fff]{2}))", query)) - {"我上", "上次", "的是", "我说", "我的", "之前"}
    return any(str(e.get("sender_id")) == str(sender_id)
               and len([t for t in terms if t in str(e.get("text") or "")]) >= 2
               for e in hit.evidence)


def grounded_hits(hits: list[RecallHit], query: str, sender_id: str) -> list[RecallHit]:
    """Only attributable evidence can enter group prompts or recall tools."""
    personal = bool(re.search(r"我(?!们)|本人|答应过?我", query))
    selected = []
    for hit in hits:
        if hit.conflicts:
            continue
        evidence = [e for e in hit.evidence if str(e.get("text") or "").strip()
                    and e.get("sender_id") and e.get("role") != "assistant" and e["sender_id"] != "bot"]
        if personal:
            evidence = [e for e in evidence if sender_id and str(e["sender_id"]) == str(sender_id)]
        if not evidence:
            continue
        # Never attribute a combined narrative to just one participant.
        mixed = len({e.get("sender_id") for e in hit.evidence}) > 1
        content = hit.content
        if mixed or personal:
            best = HybridRecallService._pick_supporting_evidence(evidence, body=hit.content, query=query)
            content = str(best["text"])
            evidence = [best]
        selected.append(replace(hit, content=content, evidence=evidence,
                                evidence_ids=[e["id"] for e in evidence if e.get("id")]))
    return sorted(selected, key=lambda h: h.metadata.get("source") != "quoted_self_correction")


class HybridRecallService:
    """Provides builtin `memory.retriever` and `memory.reranker` slot handlers and SDK-routed recall."""

    def __init__(
        self,
        store: UnifiedMemoryStore,
        handle: ExtensionHandle,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.handle = handle
        if config is not None:
            for k, v in DEFAULT_CONFIG.items():
                config.setdefault(k, v)
            self.config = config
        else:
            self.config = dict(DEFAULT_CONFIG)
        self._embed_warned = False
        max_mb = float(self.config.get("memory_vector_cache_max_mb", 64) or 64)
        self.vector_cache = MemoryVectorCache(max_mb=max_mb)
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def close_background_tasks(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        self.vector_cache.clear()

    def schedule_touch(self, ids: Sequence[int]) -> None:
        """Record access without treating retrieval as confirmation."""
        cleaned = [int(i) for i in ids if int(i) > 0]
        self._schedule_touch(cleaned)

    def _schedule_touch(self, ids: list[int]) -> None:
        if not ids or self.handle.disposed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _do_touch() -> None:
            try:
                if not self.handle.disposed:
                    await self.store.arun(lambda: self.store.touch_memories(ids, reinforce=False))
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("Background touch_memories skipped: %s", exc)

        task = loop.create_task(_do_touch(), name="dynamics-memory-touch")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def builtin_retrieve(
        self, umo: str, query: str, *, persona_id: str = "", top_k: int | None = None,
        use_vector: bool | None = None, bm25_weight: float | None = None, vector_weight: float | None = None,
        agreement_bonus: float | None = None, temporal_weight: float | None = None,
        decay_half_life_days: float | None = None,
    ) -> list[RecallHit]:
        """Builtin hybrid retriever combining FTS5/BM25, lazy-numpy Vector search, evidence & conflicts."""
        limit = max(1, int(top_k or self.config["recall_top_k"]))
        fetch_k = max(limit * 3, 36)
        umos = resolve_recall_umos(umo, persona_id=persona_id, config=self.config)
        if not umos:
            return []
        tokenizer = str(self.config.get("tokenizer", "builtin"))
        clean_q = str(query or "").strip()
        fts_q = build_fts_query(clean_q, tokenizer=tokenizer)

        async def _run_bm25() -> list[tuple[MemoryRecord, float]]:
            bm25_raw = (
                await self.store.arun(lambda: self.store.search_memories_fts(umos, fts_q, persona_id=persona_id, limit=fetch_k))
                if fts_q
                else []
            )
            if not bm25_raw and len(clean_q) == 1 and _CJK_CHAR_RE.fullmatch(clean_q):
                def _like_search() -> list[tuple[MemoryRecord, float]]:
                    umo_sql, umo_params = self.store._umo_clause(umos)
                    cl = [
                        umo_sql, "status = 'active'", "content LIKE ?",
                        "NOT EXISTS (SELECT 1 FROM json_each(memories.evidence_ids_json) je "
                        "JOIN evidence e ON e.id = CAST(je.value AS INTEGER) WHERE e.umo = memories.umo AND e.hidden = 1)",
                    ]
                    ps: list[Any] = [*umo_params, f"%{clean_q}%"]
                    if persona_id:
                        cl.append("(persona_id = '' OR persona_id = ?)")
                        ps.append(persona_id)
                    ps.append(fetch_k)
                    rows = self.store.fetchall(
                        f"SELECT * FROM memories WHERE {' AND '.join(cl)} ORDER BY last_accessed_at DESC LIMIT ?", ps
                    )
                    return [(self.store._row_to_memory(r), -1.0) for r in rows]

                bm25_raw = await self.store.arun(_like_search)
            return normalize_bm25_scores(bm25_raw)

        vectors_enabled = self.config.get("enable_vectors", True) if use_vector is None else bool(use_vector)

        async def _run_vec() -> list[tuple[MemoryRecord, float]]:
            if not (vectors_enabled and clean_q):
                return []
            return await self._vector_search(umos, clean_q, persona_id=persona_id, limit=fetch_k)

        bm25_hits, vec_hits = await asyncio.gather(_run_bm25(), _run_vec())

        raw_pth = self.config.get("importance_decay_protected_importance_threshold", 0.6)
        protected_th = 0.6 if raw_pth is None or raw_pth == "" else max(0.0, float(raw_pth))
        hits = fuse_scores(
            bm25_hits,
            vec_hits,
            top_k=max(limit * 2, 36),
            bm25_weight=float(self.config.get("bm25_weight", 0.5) if bm25_weight is None else bm25_weight),
            vector_weight=vector_weight if vector_weight is not None else self.config.get("vector_weight"),
            agreement_bonus=float(self.config.get("agreement_bonus", 0.15) if agreement_bonus is None else agreement_bonus),
            temporal_weight=float(self.config.get("temporal_weight", 0.12) if temporal_weight is None else temporal_weight),
            decay_half_life_days=decay_half_life_days,
            protected_importance_threshold=protected_th,
        )
        rec_map = {rec.id: rec for rec, _ in (*bm25_hits, *vec_hits)}
        if len(umos) > 1:
            for h in hits:
                rec = rec_map.get(h.memory_id)
                if rec is not None and rec.umo != umo:
                    h.metadata.setdefault("source_umo", rec.umo)
        # Apply runtime retrieval filters from config_schema.json
        min_imp = float(self.config.get("recall_engine_min_importance_for_retrieval", 0.0) or 0.0)
        type_filter = str(self.config.get("recall_engine_memory_type_filter", "all") or "all").strip().lower()
        if min_imp > 0 or (type_filter and type_filter != "all"):
            filtered: list[RecallHit] = []
            for h in hits:
                rec = rec_map.get(h.memory_id)
                if rec is not None and min_imp > 0 and rec.importance < min_imp:
                    continue
                if type_filter == "event_only":
                    if h.atom_type.lower() in {"preference", "relational"}:
                        continue
                elif type_filter and type_filter != "all" and h.atom_type.lower() != type_filter:
                    continue
                filtered.append(h)
            hits = filtered
        hits = hits[:limit]
        await self._attach_evidence_and_conflicts(umos, hits)
        return hits

    async def _vector_search(
        self, umo: str | Sequence[str], query: str, *, persona_id: str = "", limit: int = 24
    ) -> list[tuple[MemoryRecord, float]]:
        self.vector_cache.configure(max_mb=self.config.get("memory_vector_cache_max_mb", 64))
        provider_id = str(self.config.get("embedding_provider_id", "")).strip()
        try:
            vectors = await self.handle.llm.embed([query], provider_id=provider_id)
        except Exception as exc:
            if not self._embed_warned:
                self._embed_warned = True
                logger.warning("Vector recall unavailable (provider_id=%r): %s; falling back to BM25-only.", provider_id, exc)
            return []
        if not vectors or not vectors[0]:
            return []
        query_vec = vectors[0]
        raw_min_sim = self.config.get("recall_engine_min_similarity_for_retrieval", 0.05)
        min_sim = 0.05 if raw_min_sim is None or raw_min_sim == "" else float(raw_min_sim)
        return await self.store.arun(
            lambda: self.vector_cache.search(self.store, umo, query_vec, persona_id=persona_id, limit=limit, min_sim=min_sim)
        )

    async def builtin_rerank(
        self, query: str, hits: list[RecallHit], *, top_k: int | None = None,
        fast_skip: bool = False, force_full: bool = False,
    ) -> list[RecallHit]:
        """Builtin reranker using SDK LLMGateway.rerank with smart fast-skip, tight timeout, and local fallback."""
        if not hits:
            return []
        limit = max(1, int(top_k or self.config["recall_top_k"]))
        if not self.config.get("enable_rerank", True):
            return hits[:limit]
        excerpt_chars = max(120, int(self.config.get("recall_engine_rerank_excerpt_max_chars", 360) or 360))
        has_conflicts = any(bool(h.conflicts) for h in hits)
        fast_skip_enabled = bool(self.config.get("memory_rerank_fast_skip_enabled", True))
        can_fast_skip = (
            fast_skip_enabled
            and not force_full
            and not has_conflicts
            and (
                len(hits) <= 2
                or (fast_skip and (float(hits[0].score) - float(hits[1].score)) >= 0.12)
            )
        )
        if len(hits) > 1 and not can_fast_skip:
            docs = [scoring_excerpt(query, h.content, target_chars=excerpt_chars) for h in hits]
            rerank_pid = str(self.config.get("rerank_provider_id", "")).strip()
            try:
                ranked = await self.handle.llm.rerank(
                    query, docs, top_n=min(limit, len(hits)), provider_id=rerank_pid, timeout=1.2
                )
                if isinstance(ranked, list) and ranked:
                    reordered: list[RecallHit] = []
                    seen: set[int] = set()
                    for item in ranked:
                        idx = int(item.get("index", -1))
                        if 0 <= idx < len(hits) and idx not in seen:
                            seen.add(idx)
                            hit = hits[idx]
                            r_score = float(item.get("score", item.get("relevance_score", 0.0)))
                            hit.rerank_score = round(r_score, 6)
                            hit.score = round(0.65 * r_score + 0.35 * hit.score, 6)
                            reordered.append(hit)
                    for idx, hit in enumerate(hits):
                        if idx not in seen:
                            reordered.append(hit)
                    return reordered[:limit]
            except RuntimeError:
                pass
            except Exception as exc:
                logger.debug("LLM rerank fallback to local scoring: %s", exc)

        # Deterministic local fallback: token coverage boost on qualifier-preserving excerpt
        q_terms = set(tokenize(query, remove_stopwords=True))
        if q_terms:
            for hit in hits:
                ex_low = scoring_excerpt(query, hit.content, target_chars=360).casefold()
                cov = sum(1 for t in q_terms if t in ex_low) / len(q_terms)
                hit.rerank_score = round(cov, 6)
                hit.score = round(0.75 * hit.score + 0.25 * cov, 6)
            hits.sort(key=lambda h: (-h.score, h.memory_id))
        return hits[:limit]

    async def recall(
        self, umo: str, query: str, *, persona_id: str = "", sender_id: str = "", sender_name: str = "",
        top_k: int | None = None, touch: bool = True, bm25_weight: float | None = None,
        vector_weight: float | None = None, agreement_bonus: float | None = None,
        temporal_weight: float | None = None, decay_half_life_days: float | None = None,
        use_vector: bool | None = None, use_rerank: bool | None = None, fast_skip: bool | None = None,
    ) -> list[RecallHit]:
        """Run full slot-mediated hybrid recall: `memory.retriever` -> `memory.reranker` (with speaker augmentation)."""
        limit = max(1, int(top_k or self.config["recall_top_k"]))
        candidate_limit = min(max(limit * 3, 30), max(limit * 2, 48))
        ret_kwargs: dict[str, Any] = {"persona_id": persona_id, "top_k": candidate_limit}
        if bm25_weight is not None:
            ret_kwargs["bm25_weight"] = bm25_weight
        if vector_weight is not None:
            ret_kwargs["vector_weight"] = vector_weight
        if agreement_bonus is not None:
            ret_kwargs["agreement_bonus"] = agreement_bonus
        if temporal_weight is not None:
            ret_kwargs["temporal_weight"] = temporal_weight
        if decay_half_life_days is not None:
            ret_kwargs["decay_half_life_days"] = decay_half_life_days
        if use_vector is not None:
            ret_kwargs["use_vector"] = use_vector

        raw_hits = await self.handle.slots.invoke("memory.retriever", umo, query, **ret_kwargs)
        hits = [h if isinstance(h, RecallHit) else RecallHit(**h) for h in (raw_hits or [])]
        rerank_query = query
        focus_terms: list[str] = []
        focus_sender_id = ""
        umos = resolve_recall_umos(umo, persona_id=persona_id, config=self.config)

        intent = detect_speaker_recall_intent(query, sender_id=sender_id, sender_name=sender_name)
        if intent != "none":
            identities = await self.store.arun(
                lambda: resolve_speaker_identities(
                    self.store, umos, sender_id=sender_id, sender_name=sender_name, config=self.config
                )
            )
            if intent == "check_alias":
                q_cf = str(query or "").casefold()
                matched_any = any(ident.casefold() in q_cf for ident in identities)
                has_extra = any(ident.casefold() not in q_cf for ident in identities)
                intent = "weak" if (matched_any and has_extra) else "none"
            if intent in {"strong", "weak"} and identities:
                spk_limit = candidate_limit if intent == "strong" else max(6, min(candidate_limit, candidate_limit // 2 + 2))
                spk_raw = await self.handle.slots.invoke(
                    "memory.retriever", umo, " ".join(identities), **{**ret_kwargs, "top_k": spk_limit}
                )
                spk_hits = [h if isinstance(h, RecallHit) else RecallHit(**h) for h in (spk_raw or [])]
                hits = merge_speaker_hits(
                    hits, spk_hits, identities=identities, sender_id=sender_id, intent=intent, limit=limit
                )
                rerank_query = build_speaker_rerank_query(query, identities, intent=intent)
                focus_terms = list(identities)
                focus_sender_id = sender_id

        if intent == "none" and hits and umos:
            mentioned = await self.store.arun(
                lambda: resolve_mentioned_members(
                    self.store, umos, query, exclude_member_ids=[sender_id] if sender_id else ()
                )
            )
            if mentioned:
                for m in mentioned:
                    focus_terms.extend(m.get("aliases") or [])
                    if m.get("member_id"):
                        focus_terms.append(str(m["member_id"]))
                focus_terms = list(dict.fromkeys(focus_terms))
            else:
                focus_terms = extract_query_person_focus(query)
            if focus_terms:
                hits = apply_protagonist_weighting(hits, focus_terms, strength=1.0)

        if hits and (use_rerank is None or use_rerank):
            rerank_k = min(len(hits), candidate_limit)
            is_private = is_private_umo(umo)
            has_conflicts = any(bool(h.conflicts) for h in hits)
            force_full = is_private or (intent != "none") or has_conflicts
            eff_fast_skip = False if force_full else (
                bool(fast_skip) if fast_skip is not None else (not focus_terms and len(str(query or "").strip()) <= 24)
            )
            rerank_kw: dict[str, Any] = {"top_k": rerank_k}
            if self.handle.slots.get_active("memory.reranker") == BUILTIN_PROVIDER_ID:
                rerank_kw["fast_skip"] = eff_fast_skip
                rerank_kw["force_full"] = force_full
            reranked = await self.handle.slots.invoke("memory.reranker", rerank_query, hits, **rerank_kw)
            hits = [h if isinstance(h, RecallHit) else RecallHit(**h) for h in (reranked or hits)]
            if focus_terms:
                hits = apply_protagonist_weighting(hits, focus_terms, sender_id=focus_sender_id, strength=0.5)

        hits = self._assemble_final_hits(hits, query=query, limit=limit)
        if touch and hits:
            ids = [h.memory_id for h in hits[:limit] if h.memory_id > 0]
            self._schedule_touch(ids)
        return hits[:limit]

    def _assemble_final_hits(
        self, hits: list[RecallHit], *, query: str, limit: int, now: float | None = None
    ) -> list[RecallHit]:
        """Suppress recent short-term echoes, deduplicate near-duplicates, and enforce aged soft floor."""
        raw_win = self.config.get("recent_echo_suppress_seconds", 1800.0)
        echo_win = 1800.0 if raw_win is None or raw_win == "" else float(raw_win)
        return assemble_balanced_hits(hits, query=query, limit=limit, echo_window_seconds=echo_win, now=now)

    async def _attach_evidence_and_conflicts(self, umo: str | Sequence[str], hits: list[RecallHit]) -> None:
        if not hits:
            return
        umos = [umo] if isinstance(umo, str) else [str(u).strip() for u in dict.fromkeys(umo) if str(u).strip()]
        all_eids = [eid for h in hits for eid in h.evidence_ids]
        def _fetch_ev_and_conflicts() -> tuple[list[Any], list[dict[str, Any]]]:
            ev_rows_local = self.store.get_evidence_by_ids(umos, all_eids)
            items: list[dict[str, Any]] = []
            for u in umos:
                offset = 0
                while True:
                    page = self.store.list_reviews(u, domain="memory", status="pending", limit=100, offset=offset)
                    items.extend(page["items"])
                    offset += len(page["items"])
                    if not page["items"] or offset >= page.get("total", offset):
                        break
            return ev_rows_local, items

        ev_rows, pending_conflicts = await self.store.arun(_fetch_ev_and_conflicts)
        ev_map = {e.id: e for e in ev_rows}
        conflict_by_target: dict[int, list[dict[str, Any]]] = {}
        for item in pending_conflicts:
            if item["kind"] == "memory_conflict" and str(item["target_id"]).isdigit():
                for target in (item["target_id"], (item.get("payload") or {}).get("new_memory_id")):
                    if str(target).isdigit():
                        conflict_by_target.setdefault(int(target), []).append(
                            {"review_id": item["id"], "title": item["title"], "reason": item["reason"]}
                        )

        # Also detect inline polarity contradictions among recalled hits sharing significant lexical overlap
        hit_tokens = [
            {t for t in tokenize(h.content, remove_stopwords=True) if len(t) >= 2}
            for h in hits
        ]
        hit_neg = [_has_negation_polarity(h.content) for h in hits]

        for idx, hit in enumerate(hits):
            hit.evidence = [
                {
                    "id": ev_map[eid].id,
                    "sender_id": ev_map[eid].sender_id,
                    "sender_name": ev_map[eid].sender_name,
                    "role": str(ev_map[eid].role or "user"),
                    "text": ev_map[eid].text[:240],
                    "timestamp": ev_map[eid].timestamp,
                }
                for eid in hit.evidence_ids
                if eid in ev_map
            ]
            conflicts = list(conflict_by_target.get(hit.memory_id, []))
            for j, other in enumerate(hits):
                if j == idx or hit_neg[idx] == hit_neg[j]:
                    continue
                overlap = hit_tokens[idx] & hit_tokens[j]
                if len(overlap) >= 2:
                    conflicts.append(
                        {
                            "other_memory_id": other.memory_id,
                            "reason": "polarity_conflict",
                            "overlap": sorted(overlap)[:5],
                        }
                    )
            hit.conflicts = conflicts

    def format_context_block(
        self, hits: list[RecallHit], *, query: str = "", focus_terms: Sequence[str] = (),
        max_chars: int = 5400, now: float | None = None, header: str = "", rendered_ids: list[int] | None = None,
    ) -> str:
        """Render recalled memories with time labels, evidence grading & attribution, conflict warnings."""
        if not hits:
            return ""
        budget = max(200, int(max_chars or 5400))
        lines: list[str] = []
        used = 0
        if header:
            header_line = header.strip()
            if used + len(header_line) <= budget:
                lines.append(header_line)
                used += len(header_line) + 1
        for h in hits:
            t_label = format_memory_time_tag(h.created_at, now=now)
            t_tag = f" {t_label}" if t_label else ""
            body = (
                context_excerpt(h.content, query=query, focus_terms=focus_terms, max_chars=260)
                if len(h.content) > 260
                else h.content
            )
            ev_quote = ""
            if h.evidence:
                ev = self._pick_supporting_evidence(h.evidence, body=body, query=query)
                qtext = str(ev.get("text") or "").strip()
                if qtext:
                    if len(qtext) > 90:
                        qtext = qtext[:90].rstrip() + "…"
                    if body == str(ev.get("text") or "").strip():
                        body = ""
                    who = str(ev.get("sender_name") or ev.get("sender_id") or "").strip()
                    is_bot = str(ev.get("role") or "") == "assistant" or str(ev.get("sender_id") or "") == "bot"
                    if is_bot:
                        ev_quote = f" 原话[机器人自身发言]:「{qtext}」"
                    elif who:
                        ev_quote = f" 原话[{who}]:「{qtext}」"
                    else:
                        ev_quote = f" 原话:「{qtext}」"
            else:
                body = f"{body} [摘要·无原文]"
            ev_tag = f" [ev:{','.join(str(i) for i in h.evidence_ids[:3])}]" if h.evidence_ids else ""
            warn = " [存在待审冲突·不确定]" if h.conflicts else ""
            line = f"- ({h.atom_type}){t_tag} {body}{ev_quote}{ev_tag}{warn}"
            if used + len(line) > budget:
                if not lines:
                    lines.append(line[: max(1, budget - 1)].rstrip() + "…")
                break
            lines.append(line)
            if rendered_ids is not None and h.memory_id > 0:
                rendered_ids.append(h.memory_id)
            used += len(line) + 1
        return "\n".join(lines)

    @staticmethod
    def _pick_supporting_evidence(
        evidence: list[dict[str, Any]], *, body: str, query: str = "",
    ) -> dict[str, Any]:
        """Pick the evidence quote that best supports the memory body (token overlap), not merely the first."""
        if len(evidence) == 1:
            return evidence[0]
        ref_text = f"{body} {query}".strip()
        ref_tokens = {t for t in tokenize(ref_text, remove_stopwords=True) if len(t) >= 2}
        best: dict[str, Any] | None = None
        best_score = -1
        for ev in evidence:
            ev_tokens = {t for t in tokenize(str(ev.get("text") or ""), remove_stopwords=True) if len(t) >= 2}
            score = len(ref_tokens & ev_tokens)
            if score > best_score:
                best, best_score = ev, score
        return best if best is not None else evidence[0]
