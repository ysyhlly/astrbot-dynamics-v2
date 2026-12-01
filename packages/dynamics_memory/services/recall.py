"""Hybrid Recall Engine (BM25/FTS5 + Vector + Rerank + Evidence Traceability + Conflict Detection)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from ..defaults import DEFAULT_CONFIG
from ..models import DecayType, MemoryRecord, RecallHit, compute_decay_score
from ..store import UnifiedMemoryStore
from .text_utils import build_fts_query, cosine_similarities, scoring_excerpt, tokenize

logger = logging.getLogger("dynamics_memory.recall")

_NEGATION_RE = re.compile(r"不|没|未|否|取消|改为|不再|讨厌|\b(?:not|never|no|cancel|hate)\b", re.IGNORECASE)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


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
    return [(rec, (max_s - raw) / span) for rec, raw in rows]


def fuse_scores(
    bm25_hits: list[tuple[MemoryRecord, float]],
    vector_hits: list[tuple[MemoryRecord, float]],
    *,
    top_k: int = 8,
    bm25_weight: float = 0.5,
    vector_weight: float | None = None,
    agreement_bonus: float = 0.15,
    temporal_weight: float = 0.3,
    decay_half_life_days: float | None = None,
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
        if hi - lo < 1e-9:
            return {k: max(0.0, min(1.0, v)) if 0.0 <= v <= 1.0 else (v / (v + 1.0) if v > 0 else 0.5) for k, v in vals.items()}
        return {k: (v - lo) / (hi - lo) for k, v in vals.items()}

    b_norm, v_norm = _norm(bm25_hits), _norm(vector_hits)
    span = max(len(bm25_hits), len(vector_hits), 1)
    ref_time = time.time() if now is None else now
    fused: list[RecallHit] = []

    for mid, rec in records.items():
        w_sum, w_tot = 0.0, 0.0
        if mid in b_norm:
            w_sum += weight * b_norm[mid]
            w_tot += weight
        if mid in v_norm:
            w_sum += (1.0 - weight) * v_norm[mid]
            w_tot += 1.0 - weight
        base = w_sum / w_tot if w_tot > 0 else 0.0
        if agreement_bonus > 0 and mid in bm25_rank and mid in vec_rank:
            gap = abs(bm25_rank[mid] - vec_rank[mid])
            base += agreement_bonus * (1.0 - gap / span)
        if decay_half_life_days is not None and float(decay_half_life_days) > 0:
            age_days = max(0.0, (ref_time - rec.last_accessed_at) / 86400.0)
            t_score = compute_decay_score(DecayType.EXPONENTIAL, float(decay_half_life_days) * 2.0, age_days)
        else:
            t_score = rec.temporal_score(ref_time)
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
            )
        )

    fused.sort(key=lambda h: (-h.score, h.memory_id))
    return fused[: max(1, int(top_k))]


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
        self.config = {**DEFAULT_CONFIG, **(config or {})}
        self._embed_warned = False

    async def builtin_retrieve(
        self,
        umo: str,
        query: str,
        *,
        persona_id: str = "",
        top_k: int | None = None,
        use_vector: bool | None = None,
        bm25_weight: float | None = None,
        vector_weight: float | None = None,
        agreement_bonus: float | None = None,
        temporal_weight: float | None = None,
        decay_half_life_days: float | None = None,
    ) -> list[RecallHit]:
        """Builtin hybrid retriever combining FTS5/BM25, lazy-numpy Vector search, evidence & conflicts."""
        limit = max(1, int(top_k or self.config["recall_top_k"]))
        tokenizer = str(self.config.get("tokenizer", "builtin"))
        fts_q = build_fts_query(query, tokenizer=tokenizer)
        bm25_raw = (
            await self.store.arun(lambda: self.store.search_memories_fts(umo, fts_q, persona_id=persona_id, limit=limit * 3))
            if fts_q
            else []
        )
        bm25_hits = normalize_bm25_scores(bm25_raw)

        vec_hits: list[tuple[MemoryRecord, float]] = []
        vectors_enabled = self.config.get("enable_vectors", True) if use_vector is None else bool(use_vector)
        if vectors_enabled and query.strip():
            vec_hits = await self._vector_search(umo, query, persona_id=persona_id, limit=limit * 3)

        hits = fuse_scores(
            bm25_hits,
            vec_hits,
            top_k=limit * 2,
            bm25_weight=float(self.config.get("bm25_weight", 0.5) if bm25_weight is None else bm25_weight),
            vector_weight=vector_weight if vector_weight is not None else self.config.get("vector_weight"),
            agreement_bonus=float(self.config.get("agreement_bonus", 0.15) if agreement_bonus is None else agreement_bonus),
            temporal_weight=float(self.config.get("temporal_weight", 0.3) if temporal_weight is None else temporal_weight),
            decay_half_life_days=decay_half_life_days,
        )
        # Apply runtime retrieval filters from config_schema.json
        min_imp = float(self.config.get("recall_engine_min_importance_for_retrieval", 0.0) or 0.0)
        type_filter = str(self.config.get("recall_engine_memory_type_filter", "all") or "all").strip().lower()
        protected_th = float(self.config.get("importance_decay_protected_importance_threshold", 0.6) or 0.6)
        if min_imp > 0 or (type_filter and type_filter != "all") or protected_th > 0:
            rec_map = {rec.id: rec for rec, _ in (*bm25_hits, *vec_hits)}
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
                if rec is not None and rec.importance >= protected_th and h.temporal_score < 0.7:
                    h.temporal_score = 0.7
                filtered.append(h)
            hits = filtered
        await self._attach_evidence_and_conflicts(umo, hits)
        return hits[:limit]

    async def _vector_search(
        self, umo: str, query: str, *, persona_id: str = "", limit: int = 24
    ) -> list[tuple[MemoryRecord, float]]:
        provider_id = str(self.config.get("embedding_provider_id", "")).strip()
        try:
            vectors = await self.handle.llm.embed([query], provider_id=provider_id)
        except Exception as exc:
            if not self._embed_warned:
                self._embed_warned = True
                logger.warning(
                    "Vector recall unavailable (provider_id=%r): %s; falling back to BM25-only.",
                    provider_id,
                    exc,
                )
            return []
        if not vectors or not vectors[0]:
            return []
        query_vec = vectors[0]
        rows = await self.store.arun(lambda: self.store.fetch_memories_with_vectors(umo, persona_id=persona_id))
        if not rows:
            return []
        min_sim = float(self.config.get("recall_engine_min_similarity_for_retrieval", 0.05) or 0.05)
        sims = cosine_similarities(query_vec, [blob for _, blob in rows])
        scored = [(rec, max(0.0, float(sim))) for (rec, _), sim in zip(rows, sims, strict=False) if sim > min(0.95, max(0.05, min_sim))]
        scored.sort(key=lambda pair: (-pair[1], pair[0].id))
        return scored[:limit]

    async def builtin_rerank(
        self,
        query: str,
        hits: list[RecallHit],
        *,
        top_k: int | None = None,
    ) -> list[RecallHit]:
        """Builtin reranker using SDK LLMGateway.rerank with qualifier-preserving excerpts and local fallback."""
        if not hits:
            return []
        limit = max(1, int(top_k or self.config["recall_top_k"]))
        excerpt_chars = max(120, int(self.config.get("recall_engine_rerank_excerpt_max_chars", 360) or 360))
        if self.config.get("enable_rerank", True) and len(hits) > 1:
            docs = [scoring_excerpt(query, h.content, target_chars=excerpt_chars) for h in hits]
            rerank_pid = str(self.config.get("rerank_provider_id", "")).strip()
            try:
                ranked = await self.handle.llm.rerank(query, docs, top_n=min(limit, len(hits)), provider_id=rerank_pid)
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
        self,
        umo: str,
        query: str,
        *,
        persona_id: str = "",
        top_k: int | None = None,
        touch: bool = True,
        bm25_weight: float | None = None,
        vector_weight: float | None = None,
        agreement_bonus: float | None = None,
        temporal_weight: float | None = None,
        decay_half_life_days: float | None = None,
        use_vector: bool | None = None,
        use_rerank: bool | None = None,
    ) -> list[RecallHit]:
        """Run full slot-mediated hybrid recall: `memory.retriever` -> `memory.reranker`."""
        limit = max(1, int(top_k or self.config["recall_top_k"]))
        ret_kwargs: dict[str, Any] = {"persona_id": persona_id, "top_k": limit}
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
        if hits and (use_rerank is None or use_rerank):
            reranked = await self.handle.slots.invoke("memory.reranker", query, hits, top_k=limit)
            hits = [h if isinstance(h, RecallHit) else RecallHit(**h) for h in (reranked or hits)]
        if touch and hits:
            ids = [h.memory_id for h in hits if h.memory_id > 0]
            await self.store.arun(lambda: self.store.touch_memories(ids))
        return hits[:limit]

    async def _attach_evidence_and_conflicts(self, umo: str, hits: list[RecallHit]) -> None:
        if not hits:
            return
        all_eids = [eid for h in hits for eid in h.evidence_ids]
        ev_rows = await self.store.arun(lambda: self.store.get_evidence_by_ids(umo, all_eids))
        ev_map = {e.id: e for e in ev_rows}

        pending_conflicts = await self.store.arun(
            lambda: self.store.list_reviews(umo, domain="memory", status="pending", limit=100)["items"]
        )
        conflict_by_target: dict[int, list[dict[str, Any]]] = {}
        for item in pending_conflicts:
            if item["kind"] == "memory_conflict" and str(item["target_id"]).isdigit():
                conflict_by_target.setdefault(int(item["target_id"]), []).append(
                    {"review_id": item["id"], "title": item["title"], "reason": item["reason"]}
                )

        # Also detect inline polarity contradictions among recalled hits sharing significant lexical overlap
        hit_tokens = [set(tokenize(h.content, remove_stopwords=True)) for h in hits]
        hit_neg = [bool(_NEGATION_RE.search(h.content)) for h in hits]

        for idx, hit in enumerate(hits):
            hit.evidence = [
                {
                    "id": ev_map[eid].id,
                    "sender_id": ev_map[eid].sender_id,
                    "sender_name": ev_map[eid].sender_name,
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

    def format_context_block(self, hits: list[RecallHit]) -> str:
        """Render recalled memories with evidence provenance & conflict warnings for ReplyContext."""
        if not hits:
            return ""
        lines: list[str] = []
        for h in hits:
            ev_tag = f" [ev:{','.join(str(i) for i in h.evidence_ids[:3])}]" if h.evidence_ids else ""
            warn = " [存在待审冲突]" if h.conflicts else ""
            lines.append(f"- ({h.atom_type}) {h.content}{ev_tag}{warn}")
        return "\n".join(lines)
