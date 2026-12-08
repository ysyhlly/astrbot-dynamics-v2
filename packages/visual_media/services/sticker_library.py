"""Sticker / meme library: collection, hash/pHash dedup, hybrid search, and media policies."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import LLMGateway

from ..defaults import (
    DEFAULT_COOLDOWN_SECONDS,
    MAX_DESC_CHARS,
    MAX_EMOTIONS,
    MAX_IMAGE_BYTES,
    MAX_OVERLAY_CHARS,
    MAX_SCENES,
    MAX_TAGS,
    PHASH_HAMMING_THRESHOLD,
    VALID_FREQUENCIES,
    VALID_SCOPE_MODES,
    scopes_match,
)
from ..models import MediaPreference, StickerEntry, StickerSearchResult
from ..store import VisualStore
from .sticker_utils import (
    build_search_document,
    cosine_similarity,
    hamming_distance,
    inspect_image_bytes,
    normalize_labels,
    tokenize_text,
)


class StickerLibraryService:
    """Manages sticker ingestion, deduplication, metadata, hybrid search, and policies."""

    def __init__(
        self,
        store: VisualStore,
        data_dir: str | Path,
        *,
        llm: LLMGateway | None = None,
        default_frequency: str = "auto",
        enable_embeddings: bool = True,
        embedding_provider_id: str = "",
        allowed_dirs: list[str | Path] | None = None,
        config_getter: Any = None,
    ) -> None:
        self.store = store
        self.data_dir = Path(data_dir)
        self.stickers_dir = self.data_dir / "stickers"
        self.stickers_dir.mkdir(parents=True, exist_ok=True)
        self.allowed_dirs: list[Path] = [self.data_dir.resolve()]
        for d in allowed_dirs or []:
            self.allowed_dirs.append(Path(d).resolve())
        self.llm = llm
        self.default_frequency = default_frequency if default_frequency in VALID_FREQUENCIES else "auto"
        self.enable_embeddings = enable_embeddings
        self.embedding_provider_id = str(embedding_provider_id or "").strip()
        self._config_getter = config_getter

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    def _validate_local_path(self, file_path: str | Path) -> Path:
        resolved = Path(file_path).resolve()
        if not any(resolved.is_relative_to(root) for root in self.allowed_dirs):
            raise PermissionError(f"Access denied outside allowed directories: {file_path}")
        if not resolved.is_file():
            raise FileNotFoundError(f"Sticker source file not found: {resolved}")
        return resolved

    def _decode_input(
        self,
        *,
        image_bytes: bytes | None = None,
        image_base64: str = "",
        file_path: str | Path | None = None,
    ) -> tuple[bytes, str]:
        if image_bytes is not None:
            if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
                raise ValueError("image_bytes must be raw bytes.")
            data = bytes(image_bytes)
            ext = ""
        elif image_base64:
            raw = image_base64.strip()
            if "," in raw and raw.lower().startswith("data:"):
                raw = raw.split(",", 1)[1]
            data = base64.b64decode(raw, validate=False)
            ext = ""
        elif file_path:
            path = self._validate_local_path(file_path)
            data = path.read_bytes()
            ext = path.suffix.lstrip(".").lower()
        else:
            raise ValueError("Provide image_bytes, image_base64, or file_path.")
        if not data:
            raise ValueError("Empty sticker image data.")
        max_mb = max(1, min(64, int(self._cfg().get("upload_max_mb", 20) or 20)))
        max_bytes = max(MAX_IMAGE_BYTES if max_mb >= 20 else 0, max_mb * 1024 * 1024)
        if len(data) > max_bytes:
            raise ValueError(f"图片体积超过上限（{max_mb} MB）。")
        return data, ext

    async def collect_sticker(
        self,
        *,
        image_bytes: bytes | None = None,
        image_base64: str = "",
        file_path: str | Path | None = None,
        category: str = "general",
        description: str = "",
        overlay_text: str = "",
        tags: Any = None,
        scenes: Any = None,
        emotions: Any = None,
        character: str = "",
        scope_mode: str = "public",
        origin_scope: str = "",
        allow_visual_dup: bool = False,
        phash_threshold: int | None = None,
    ) -> tuple[StickerEntry, bool]:
        """Ingest a sticker with SHA-256 and pHash deduplication.

        Returns ``(entry, created)`` where ``created=False`` indicates an existing duplicate.
        """
        data, ext_hint = await asyncio.to_thread(
            self._decode_input,
            image_bytes=image_bytes,
            image_base64=image_base64,
            file_path=file_path,
        )
        scope = scope_mode if scope_mode in VALID_SCOPE_MODES else "public"
        sha256 = hashlib.sha256(data).hexdigest()
        existing = self.store.get_sticker_by_sha256(sha256)
        if existing is not None:
            if scope == "public" and existing.scope_mode in {"group", "pending"}:
                existing.scope_mode = "public"
                existing.updated_at = time.time()
                self.store.upsert_sticker(existing)
            return existing, False

        width, height, fmt, phash = await asyncio.to_thread(inspect_image_bytes, data)
        eff_threshold = (
            int(self._cfg().get("phash_hamming_threshold", PHASH_HAMMING_THRESHOLD))
            if phash_threshold is None
            else int(phash_threshold)
        )
        if phash and not allow_visual_dup:
            for item in self.store.all_stickers():
                if not item.phash or hamming_distance(phash, item.phash) > eff_threshold:
                    continue
                if scope == "public" and item.scope_mode != "public":
                    continue
                if scope == "group" and item.scope_mode != "public" and not (
                    item.scope_mode == "group" and (not item.origin_scope or not origin_scope or scopes_match(item.origin_scope, origin_scope))
                ):
                    continue
                if scope in {"reference", "pending"} and item.scope_mode != scope:
                    continue
                return item, False

        ext = ext_hint or fmt or "png"
        if ext in {"jpeg", "mpo"}:
            ext = "jpg"
        sticker_id = f"stk_{uuid.uuid4().hex[:12]}"
        dest = self.stickers_dir / f"{sticker_id}.{ext}"
        await asyncio.to_thread(dest.write_bytes, data)

        now = time.time()
        entry = StickerEntry(
            sticker_id=sticker_id, sha256=sha256, file_path=str(dest),
            category=(str(category or "general").strip() or "general")[:32],
            description=str(description or "").strip()[:MAX_DESC_CHARS],
            overlay_text=str(overlay_text or "").strip()[:MAX_OVERLAY_CHARS],
            tags=normalize_labels(tags, max_items=MAX_TAGS),
            scenes=normalize_labels(scenes, max_items=MAX_SCENES),
            emotions=normalize_labels(emotions, max_items=MAX_EMOTIONS),
            character=str(character or "").strip()[:64], scope_mode=scope,
            origin_scope=str(origin_scope or "").strip()[:128], phash=phash,
            width=width, height=height, img_format=fmt or ext, byte_size=len(data),
            created_at=now, updated_at=now,
        )
        self.store.upsert_sticker(entry)
        await self.refresh_embedding(entry)
        await asyncio.to_thread(self._enforce_storage_limits, entry.sticker_id, scope in {"group", "pending"})
        return entry, True

    def _enforce_storage_limits(self, keep_id: str = "", enforce_count: bool = False) -> None:
        cfg = self._cfg()
        raw_disk, raw_reg = cfg.get("max_disk_mb"), cfg.get("max_reg_num")
        max_disk_mb = 256 if raw_disk is None or raw_disk == "" else int(raw_disk)
        max_reg = (100 if raw_reg is None or raw_reg == "" else int(raw_reg)) if enforce_count else 0
        if max_disk_mb <= 0 and max_reg <= 0:
            return
        candidates = [
            e for e in self.store.all_stickers(scope_modes=("group",) if enforce_count else ("public", "group"))
            if not e.is_favorite and e.sticker_id != keep_id
        ]
        if not candidates:
            return
        raw_w = cfg.get("eviction_usage_weight")
        w_use = 0.7 if raw_w is None or raw_w == "" else max(0.0, min(1.0, float(raw_w)))
        now, max_u = time.time(), max((e.use_count for e in candidates), default=1) or 1
        candidates.sort(
            key=lambda e: w_use * (e.use_count / max_u) + (1.0 - w_use) / (1.0 + max(0.0, (now - (e.last_used_at or e.created_at)) / 86400.0))
        )
        total_bytes = sum(e.byte_size for e in self.store.all_stickers())
        max_bytes, count = (max_disk_mb * 1024 * 1024 if max_disk_mb > 0 else 0), len(candidates)
        for item in candidates:
            if not ((max_bytes > 0 and total_bytes > max_bytes) or (max_reg > 0 and count > max_reg)):
                break
            if self.delete_sticker(item.sticker_id, remove_file=True):
                total_bytes, count = max(0, total_bytes - item.byte_size), count - 1

    async def refresh_embedding(self, entry: StickerEntry) -> bool:
        if not self.enable_embeddings or self.llm is None:
            return False
        doc = build_search_document(entry, for_bm25=False)
        if not doc:
            return False
        try:
            vectors = await self.llm.embed([doc], provider_id=self.embedding_provider_id)
        except Exception:
            return False
        if vectors and isinstance(vectors[0], list) and vectors[0]:
            self.store.save_embedding(entry.sticker_id, [float(v) for v in vectors[0]])
            return True
        return False

    async def update_sticker(self, sticker_id: str, changes: dict[str, Any]) -> StickerEntry:
        entry = self.store.get_sticker(sticker_id)
        if entry is None:
            raise KeyError(f"Sticker not found: {sticker_id}")
        if "category" in changes and changes["category"]:
            entry.category = str(changes["category"]).strip()[:32]
        if "description" in changes:
            entry.description = str(changes["description"] or "").strip()[:MAX_DESC_CHARS]
        if "overlay_text" in changes:
            entry.overlay_text = str(changes["overlay_text"] or "").strip()[:MAX_OVERLAY_CHARS]
        if "tags" in changes:
            entry.tags = normalize_labels(changes["tags"], max_items=MAX_TAGS)
        if "scenes" in changes:
            entry.scenes = normalize_labels(changes["scenes"], max_items=MAX_SCENES)
        if "emotions" in changes:
            entry.emotions = normalize_labels(changes["emotions"], max_items=MAX_EMOTIONS)
        if "character" in changes:
            entry.character = str(changes["character"] or "").strip()[:64]
        if "scope_mode" in changes and changes["scope_mode"] in VALID_SCOPE_MODES:
            entry.scope_mode = str(changes["scope_mode"])
        if "is_favorite" in changes:
            entry.is_favorite = bool(changes["is_favorite"])
        entry.updated_at = time.time()
        self.store.upsert_sticker(entry)
        await self.refresh_embedding(entry)
        return entry

    def delete_sticker(self, sticker_id: str, *, remove_file: bool = False) -> bool:
        entry = self.store.get_sticker(sticker_id)
        if entry is None:
            return False
        deleted = self.store.delete_sticker(sticker_id)
        if deleted:
            self.store.remove_sticker_from_characters(sticker_id)
        if deleted and remove_file and entry.file_path:
            path = Path(entry.file_path)
            if path.is_file() and path.resolve().is_relative_to(self.stickers_dir.resolve()):
                path.unlink(missing_ok=True)
        return deleted

    def _bm25_scores(self, query_tokens: list[str], docs: list[list[str]]) -> list[float]:
        n = len(docs)
        if not n or not query_tokens:
            return [0.0] * n
        avgdl = sum(len(d) for d in docs) / max(1, n)
        if avgdl <= 0:
            return [0.0] * n
        df: Counter[str] = Counter()
        doc_counters = [Counter(d) for d in docs]
        for counts in doc_counters:
            for term in counts:
                df[term] += 1
        k1, b = 1.5, 0.75
        scores = [0.0] * n
        for term in query_tokens:
            freq_df = df.get(term, 0)
            if not freq_df:
                continue
            idf = math.log((n - freq_df + 0.5) / (freq_df + 0.5) + 1.0)
            for idx, counts in enumerate(doc_counters):
                tf = counts.get(term, 0)
                if tf:
                    denom = tf + k1 * (1.0 - b + b * len(docs[idx]) / avgdl)
                    scores[idx] += idf * (tf * (k1 + 1.0)) / denom
        max_s = max(scores) if scores else 0.0
        return [s / max_s for s in scores] if max_s > 0 else scores

    async def search_stickers(
        self,
        query: str,
        *,
        character: str = "",
        scope_modes: tuple[str, ...] = ("public", "group"),
        scope_key: str = "",
        persona_id: str = "",
        limit: int = 8,
        use_embeddings: bool = True,
    ) -> list[StickerSearchResult]:
        """Hybrid tag/BM25 + optional semantic embedding search with repetition cooldown."""
        entries = self.store.all_stickers(
            scope_modes=scope_modes,
            character=character,
            origin_scope=scope_key if ("group" in scope_modes and scope_key) else (None if "group" not in scope_modes else ""),
        )
        if not entries:
            return []

        q_clean = str(query or "").strip()
        q_tokens = tokenize_text(q_clean)
        q_set = set(q_tokens)
        docs = [tokenize_text(build_search_document(e, for_bm25=True)) for e in entries]
        bm25_norm = self._bm25_scores(q_tokens, docs)

        query_vec: list[float] | None = None
        embeddings: dict[str, list[float]] = {}
        if use_embeddings and self.enable_embeddings and q_clean and self.llm is not None:
            embeddings = self.store.get_embeddings([e.sticker_id for e in entries])
            if embeddings:
                try:
                    vecs = await self.llm.embed([q_clean], provider_id=self.embedding_provider_id)
                    if vecs and isinstance(vecs[0], list) and vecs[0]:
                        query_vec = [float(v) for v in vecs[0]]
                except Exception:
                    query_vec = None

        cfg = self._cfg()
        repeat_guard = bool(cfg.get("repeat_guard_enabled", True))
        similar_demotion = bool(cfg.get("similar_demotion_enabled", True))
        raw_sd, raw_rw = cfg.get("similar_distance"), cfg.get("repeat_window_seconds")
        similar_dist = 8 if raw_sd is None or raw_sd == "" else int(raw_sd)
        repeat_win = 1800.0 if raw_rw is None or raw_rw == "" else float(raw_rw)
        preset = str(cfg.get("sim_weight_preset", "balanced"))
        lex_w, emb_w = {"keyword": (0.75, 0.25), "semantic": (0.35, 0.65), "strict": (0.80, 0.20)}.get(preset, (0.55, 0.45))

        recent_ids: set[str] = set()
        recent_phashes: list[str] = []
        if scope_key and repeat_guard:
            policy = self.get_policy(scope_key, persona_id)
            window_s = max(float(policy.cooldown_seconds), repeat_win)
            since_ts = time.time() - max(0.0, window_s)
            for rec in self.store.recent_receipts(scope_key, since_ts=since_ts):
                recent_ids.add(rec["sticker_id"])
                if rec.get("phash"):
                    recent_phashes.append(rec["phash"])

        results: list[StickerSearchResult] = []
        q_lower = q_clean.casefold()
        for idx, entry in enumerate(entries):
            doc_set = set(docs[idx])
            overlap = sorted(q_set & doc_set)
            jaccard = len(overlap) / max(1, len(q_set | doc_set)) if q_set else 0.0
            tag_boost = 0.0
            if q_lower:
                if entry.overlay_text and q_lower in entry.overlay_text.casefold():
                    tag_boost += 0.25
                if any(q_lower in t.casefold() or t.casefold() in q_lower for t in entry.tags):
                    tag_boost += 0.20
                if entry.category and entry.category.casefold() in q_lower:
                    tag_boost += 0.10
            lexical = min(1.0, 0.55 * bm25_norm[idx] + 0.25 * jaccard + tag_boost)

            emb_score = 0.0
            if query_vec is not None and entry.sticker_id in embeddings:
                emb_score = max(0.0, cosine_similarity(query_vec, embeddings[entry.sticker_id]))

            if query_vec is not None and entry.sticker_id in embeddings:
                score = lex_w * lexical + emb_w * emb_score
            else:
                score = lexical

            if not q_clean:
                score = 0.2 + (0.1 if entry.is_favorite else 0.0)
            elif entry.is_favorite and score > 0.0:
                score += 0.05

            # Penalize recently sent stickers or visually similar ones in this scope
            if repeat_guard and (
                entry.sticker_id in recent_ids
                or (
                    similar_demotion
                    and entry.phash
                    and any(hamming_distance(entry.phash, rp) <= similar_dist for rp in recent_phashes)
                )
            ):
                score *= 0.25

            if score > 0.0:
                results.append(StickerSearchResult(
                    sticker=entry, score=score, lexical_score=lexical, embedding_score=emb_score, matched_terms=overlap[:6],
                ))

        results.sort(key=lambda r: (r.score, r.sticker.is_favorite, -r.sticker.use_count), reverse=True)
        return results[: max(1, min(int(limit), 50))]

    def find_duplicate_clusters(self, *, threshold: int = PHASH_HAMMING_THRESHOLD) -> list[list[str]]:
        """Cluster visually similar stickers using Union-Find over pHash Hamming distance."""
        entries = [e for e in self.store.all_stickers() if e.phash]
        n = len(entries)
        if n < 2:
            return []
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(n):
            for j in range(i + 1, n):
                if hamming_distance(entries[i].phash, entries[j].phash) <= threshold:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[rj] = ri

        groups: dict[int, list[str]] = {}
        for idx, entry in enumerate(entries):
            groups.setdefault(find(idx), []).append(entry.sticker_id)
        return sorted([g for g in groups.values() if len(g) >= 2], key=len, reverse=True)

    def duplicate_clusters_detailed(self, *, threshold: int = PHASH_HAMMING_THRESHOLD) -> list[dict[str, Any]]:
        """Return duplicate clusters with full sticker metadata and recommended keeper."""
        raw_clusters = self.find_duplicate_clusters(threshold=threshold)
        out: list[dict[str, Any]] = []
        for ids in raw_clusters:
            members = [e for sid in ids if (e := self.store.get_sticker(sid)) is not None]
            if len(members) < 2:
                continue
            members.sort(
                key=lambda m: (int(m.is_favorite), m.use_count, m.width * m.height, -m.created_at),
                reverse=True,
            )
            out.append(
                {
                    "keeper_id": members[0].sticker_id,
                    "members": [{**m.to_dict(), "file_size": m.byte_size} for m in members],
                }
            )
        return out

    async def merge_duplicates(
        self,
        keeper_id: str,
        remove_ids: list[str],
        *,
        merge_tags: bool = True,
        remove_file: bool = True,
    ) -> dict[str, Any]:
        """Merge duplicate sticker metadata into keeper and delete duplicates."""
        keeper = self.store.get_sticker(keeper_id)
        if keeper is None:
            raise KeyError(f"Keeper sticker not found: {keeper_id}")
        removed: list[str] = []
        for sid in list(dict.fromkeys(str(x).strip() for x in remove_ids if str(x or "").strip())):
            if sid == keeper_id:
                continue
            dup = self.store.get_sticker(sid)
            if dup is None:
                continue
            if merge_tags:
                keeper.tags = normalize_labels([*keeper.tags, *dup.tags], max_items=MAX_TAGS)
                keeper.scenes = normalize_labels([*keeper.scenes, *dup.scenes], max_items=MAX_SCENES)
                keeper.emotions = normalize_labels([*keeper.emotions, *dup.emotions], max_items=MAX_EMOTIONS)
                if not keeper.description and dup.description:
                    keeper.description = dup.description
                if not keeper.overlay_text and dup.overlay_text:
                    keeper.overlay_text = dup.overlay_text
                if not keeper.character and dup.character:
                    keeper.character = dup.character
                keeper.is_favorite = keeper.is_favorite or dup.is_favorite
                keeper.use_count += dup.use_count
            if self.delete_sticker(sid, remove_file=remove_file):
                removed.append(sid)
        keeper.updated_at = time.time()
        self.store.upsert_sticker(keeper)
        await self.refresh_embedding(keeper)
        return {"keeper": keeper.to_dict(), "removed_count": len(removed), "removed_ids": removed}

    async def batch_operate(
        self,
        sticker_ids: list[str],
        *,
        action: str,
        changes: dict[str, Any] | None = None,
        remove_file: bool = True,
    ) -> dict[str, Any]:
        """Batch delete or batch update metadata across selected stickers."""
        ids = list(dict.fromkeys(str(x).strip() for x in sticker_ids if str(x or "").strip()))
        if not ids:
            raise ValueError("sticker_ids must be a non-empty list.")
        affected: list[str] = []
        if action == "delete":
            for sid in ids:
                if self.delete_sticker(sid, remove_file=remove_file):
                    affected.append(sid)
            return {"action": "delete", "affected": len(affected), "sticker_ids": affected}
        if action == "update":
            patch = dict(changes or {})
            add_tags = normalize_labels(patch.pop("add_tags", None), max_items=MAX_TAGS)
            for sid in ids:
                entry = self.store.get_sticker(sid)
                if entry is None:
                    continue
                item_patch = dict(patch)
                if add_tags and "tags" not in item_patch:
                    item_patch["tags"] = normalize_labels([*entry.tags, *add_tags], max_items=MAX_TAGS)
                await self.update_sticker(sid, item_patch)
                affected.append(sid)
            return {"action": "update", "affected": len(affected), "sticker_ids": affected}
        raise ValueError(f"Unsupported batch action: {action}")

    async def reindex_embeddings(self, *, force: bool = False, limit: int = 200) -> dict[str, Any]:
        """Compute or refresh semantic embeddings for stickers in the library."""
        entries = self.store.all_stickers()
        existing = set() if force else set(self.store.get_embeddings().keys())
        targets = [e for e in entries if e.sticker_id not in existing][: max(1, min(int(limit), 1000))]
        indexed = 0
        failed = 0
        for entry in targets:
            ok = await self.refresh_embedding(entry)
            if ok:
                indexed += 1
            else:
                failed += 1
        return {
            "total": len(entries),
            "targeted": len(targets),
            "indexed": indexed,
            "failed": failed,
            "embeddings_enabled": self.enable_embeddings,
        }

    # ── Preference Policies ───────────────────────────────────────────────

    def get_policy(self, scope_key: str, persona_id: str = "") -> MediaPreference:
        pref = self.store.get_preference(scope_key, persona_id)
        if pref is not None:
            return pref
        return MediaPreference(
            scope_key=scope_key or "global", persona_id=persona_id, frequency=self.default_frequency,
            allow_stickers=self.default_frequency != "off", allow_generation=True,
            auto_collect=False, cooldown_seconds=DEFAULT_COOLDOWN_SECONDS,
        )

    def set_policy(
        self, *, scope_key: str, persona_id: str = "", frequency: str = "auto", allow_stickers: bool = True,
        allow_generation: bool = True, auto_collect: bool = False,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS, preferred_character: str = "",
    ) -> MediaPreference:
        if not scope_key.strip():
            raise ValueError("scope_key is required.")
        freq = frequency if frequency in VALID_FREQUENCIES else "auto"
        pref = MediaPreference(
            scope_key=scope_key.strip()[:128], persona_id=str(persona_id or "").strip()[:64],
            frequency=freq, allow_stickers=bool(allow_stickers) and freq != "off",
            allow_generation=bool(allow_generation), auto_collect=bool(auto_collect),
            cooldown_seconds=max(0.0, min(86400.0, float(cooldown_seconds))),
            preferred_character=str(preferred_character or "").strip()[:64], updated_at=time.time(),
        )
        return self.store.upsert_preference(pref)

    def record_sent(self, sticker_id: str, scope_key: str = "") -> None:
        self.store.record_sticker_use(sticker_id, scope_key=scope_key)
        cfg = self._cfg()
        self.store.prune_old_receipts(
            retention_days=int(cfg.get("record_retention_days", 30) or 30),
            max_records=int(cfg.get("max_records", 5000) or 5000),
        )
