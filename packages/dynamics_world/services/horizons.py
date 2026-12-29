"""Horizons autonomous idle deep-reading orchestrator integrated with SDK v2 `world.horizon_source` slot."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from ..adapters import (
    MASK_TOKEN,
    ClippingsHorizonAdapter,
    create_builtin_adapters,
    mask_secrets_in_dict,
    parse_local_ebook,
    strip_raw_urls,
)
from ..defaults import (
    HORIZON_SLOT_ID,
    PROPOSAL_STATES,
    REVIEW_MODES,
)
from ..models import (
    DiscussionTopic,
    HorizonCandidate,
    HorizonSource,
    ReadingNote,
    StagedInterest,
    new_uid,
)
from ..store import WorldSQLiteStore, reading_sources
from .autonomy_reading import reading_block
from .horizons_helpers import (
    AdapterChanged,
    build_horizons_context_block,
    run_deep_read,
    run_independent_review,
)
from .horizons_helpers import (
    day_start_ts as _day_start_ts,
)
from .horizons_helpers import (
    decode_json_object as _decode_json_object,
)
from .horizons_helpers import (
    invoke_adapter as _invoke_adapter,
)
from .horizons_poll import poll_sources
from .persona_clock import PersonaClockService
from .visibility import project, submission_scope

__all__ = ["HorizonsService", "_day_start_ts", "_decode_json_object", "_invoke_adapter"]


class HorizonsService:
    """Per-persona isolated feeds, SDK slot orchestration, idle deep reading, and fail-closed review."""

    def __init__(
        self,
        store: WorldSQLiteStore,
        clock_service: PersonaClockService,
        handle: ExtensionHandle,
        *,
        daily_read_limit: int = 4,
        review_mode: str = "llm",
        interest_half_life_days: float = 6.0,
        min_read_interval_seconds: float = 1800.0,
        min_poll_interval_seconds: float = 900.0,
    ) -> None:
        self.store = store
        self.clock_service = clock_service
        self.handle = handle
        self.daily_read_limit = max(1, int(daily_read_limit))
        self.review_mode = review_mode if review_mode in REVIEW_MODES else "llm"
        self.interest_half_life_days = max(0.5, float(interest_half_life_days))
        self.min_read_interval_seconds = max(0.0, float(min_read_interval_seconds))
        self.min_poll_interval_seconds = max(0.0, float(min_poll_interval_seconds))
        self.analysis_provider: str = ""
        self.review_provider: str = ""
        self.model_timeout: float = 30.0
        self.bilibili_shared_cookie: str = ""
        self.world_enabled = True
        self.idle_reading_enabled = True
        self.proactive_enabled: bool = True
        self.proactive_sessions: set[str] = set()
        self.allow_same_provider_for_review: bool = False
        self.horizons_sessions: set[str] = set()
        self.active_candidate_limit: int = 500
        self._builtin_adapters: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self.register_builtin_adapters()

    def apply_config(self, cfg: dict[str, Any]) -> None:
        self.daily_read_limit = max(1, int(cfg.get("horizons_daily_read_limit") or 4))
        mode = str(cfg.get("horizons_review_mode") or "llm").strip()
        self.review_mode = mode if mode in REVIEW_MODES else "llm"
        self.interest_half_life_days = max(0.5, float(cfg.get("interest_half_life_days") or 6.0))
        raw_poll = cfg.get("poll_interval_seconds")
        self.min_poll_interval_seconds = max(0.0, 900.0 if raw_poll is None or raw_poll == "" else float(raw_poll))
        raw_digest = cfg.get("digest_interval_seconds")
        self.min_read_interval_seconds = max(0.0, 1800.0 if raw_digest is None or raw_digest == "" else float(raw_digest))
        self.analysis_provider = str(cfg.get("analysis_provider") or "").strip()
        self.review_provider = str(cfg.get("review_provider") or "").strip()
        self.allow_same_provider_for_review = bool(cfg.get("allow_same_provider_for_review", False))
        self.model_timeout = max(5.0, min(120.0, float(cfg.get("horizons_model_timeout") or 30.0)))
        self.bilibili_shared_cookie = str(cfg.get("bilibili_shared_cookie") or "").strip()
        self.world_enabled = bool(cfg.get("enabled", True))
        self.idle_reading_enabled = bool(cfg.get("enable_idle_reading", True))
        self.proactive_enabled = bool(cfg.get("proactive_enabled", True))
        self.proactive_sessions = {str(s).strip() for s in (cfg.get("proactive_sessions") or []) if str(s).strip()}
        self.horizons_sessions = {str(s).strip() for s in (cfg.get("horizons_sessions") or []) if str(s).strip()}
        self.active_candidate_limit = max(50, int(cfg.get("active_candidate_limit") or 500))

    @property
    def autonomous_reading_enabled(self) -> bool:
        return self.world_enabled and self.idle_reading_enabled and not self.handle.disposed

    def is_session_allowed(self, umo: str) -> bool:
        clean = str(umo or "").strip()
        return (not self.horizons_sessions) or (bool(clean) and clean in self.horizons_sessions)

    def is_proactive_allowed(self, umo: str) -> bool:
        clean = str(umo or "").strip()
        return self.proactive_enabled and ((not self.proactive_sessions) or (bool(clean) and clean in self.proactive_sessions))

    def register_builtin_adapters(self) -> None:
        for adapter in create_builtin_adapters():
            self._builtin_adapters[adapter.provider_id] = adapter
            self.handle.register_slot(
                HORIZON_SLOT_ID,
                adapter.provider_id,
                adapter,
                label=adapter.label,
                description=adapter.description,
                is_builtin=True,
            )

    def _registration(self, provider_id: str) -> Any | None:
        return next((c for c in self.handle.slots.get_active_candidates(HORIZON_SLOT_ID)
                     if c.provider_id == provider_id), None)

    def _adapter_for(self, provider_id: str) -> Any | None:
        selected = self._registration(provider_id)
        return selected.handler if selected else None

    # ---- Source & Bookshelf Management ----

    def add_source(
        self, persona_id: str, *, source_kind: str, name: str, config: dict[str, Any] | None = None, provider_id: str = ""
    ) -> dict[str, Any]:
        pid = provider_id.strip() or f"builtin:{source_kind.strip().lower()}"
        adapter = self._builtin_adapters.get(pid) or self._adapter_for(pid)
        cfg = adapter.validate_config(dict(config or {})) if (adapter is not None and hasattr(adapter, "validate_config")) else dict(config or {})
        src = HorizonSource(
            persona_id=persona_id, provider_id=pid, source_kind=source_kind.strip().lower(),
            name=str(name or pid).strip()[:80], config=cfg,
        )
        self.store.save_horizon_source(src)
        return {**src.to_dict(), "config": mask_secrets_in_dict(src.config)}

    def list_sources(self, persona_id: str) -> list[dict[str, Any]]:
        return [
            {**s.to_dict(), "config": mask_secrets_in_dict(s.config)}
            for s in self.store.list_horizon_sources(persona_id)
        ]

    def delete_source(self, source_id: str) -> bool:
        return self.store.delete_horizon_source(source_id)

    def update_source(
        self, source_id: str, *, name: str | None = None, config: dict[str, Any] | None = None, enabled: bool | None = None
    ) -> dict[str, Any] | None:
        src = self.store.get_horizon_source(source_id)
        if src is None:
            return None
        if name is not None and str(name).strip():
            src.name = str(name).strip()[:80]
        if enabled is not None:
            src.enabled = bool(enabled)
        if isinstance(config, dict):
            merged = dict(src.config)
            for k, v in config.items():
                if v != MASK_TOKEN:
                    merged[k] = v
            adapter = self._builtin_adapters.get(src.provider_id) or self._adapter_for(src.provider_id)
            src.config = adapter.validate_config(merged) if (adapter and hasattr(adapter, "validate_config")) else merged
        updated = self.store.edit_horizon_source(src)
        return {**updated.to_dict(), "config": mask_secrets_in_dict(updated.config)} if updated else None

    def edit_note(
        self, persona_id: str, note_id: str, *, title: str | None = None, digest: str | None = None, reflection: str | None = None
    ) -> dict[str, Any] | None:
        with self.store.reading_transaction():
            note = self.store.get_note(persona_id, note_id)
            if note is None:
                return None
            if title is not None and str(title).strip():
                note.title = strip_raw_urls(str(title))[:140]
            if digest is not None:
                note.digest = strip_raw_urls(str(digest))[:220]
            if reflection is not None:
                note.reflection = strip_raw_urls(str(reflection))[:180]
            self.store.save_note(note)
            return note.to_dict()

    def add_clipping(self, persona_id: str, *, title: str, text: str, creator: str = "剪报", url: str = "") -> dict[str, Any]:
        adapter = self._builtin_adapters.get("builtin:clippings") or ClippingsHorizonAdapter()
        item = adapter.build_clipping(title=title, text=text, creator=creator, url=url)
        cand = HorizonCandidate(
            persona_id=persona_id, source_id="manual_clippings", provider_id="builtin:clippings",
            source_kind="clippings", external_id=item["external_id"], title=item["title"],
            creator=item["creator"], summary=item["summary"], url=item["url"],
            full_text=item["full_text"], content_ready=True, published_at=item["published_at"], meta=item["meta"],
        )
        return self.store.upsert_candidate(cand).to_dict()

    def upload_book(self, persona_id: str, *, filename: str, raw_bytes: bytes, author: str = "") -> dict[str, Any]:
        parsed = parse_local_ebook(filename, raw_bytes)
        book = {
            "book_id": new_uid("book_"),
            "title": parsed["title"],
            "author": str(author or "").strip()[:80],
            "source_kind": "ebook",
            "status": "reading",
            "chapter_index": 0,
            "total_chapters": parsed["total_chapters"],
            "continuity": {"summary": "", "characters": "", "open_questions": ""},
            "chapters": parsed["chapters"],
        }
        return self.store.save_book(persona_id, book)

    # ---- Polling via SDK `world.horizon_source` Multi-Slot ----

    async def poll_persona_sources(
        self,
        persona_id: str,
        *,
        source_id: str = "",
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        return await poll_sources(self, persona_id, force=force, ts=ts, source_id=source_id)

    # ---- Autonomous Idle Deep Reading (Background-Safe, Per-Persona Guarded) ----

    async def run_idle_reading_cycle(
        self,
        persona_id: str,
        *,
        group_id: str = "",
        target_umo: str = "",
        candidate_id: str = "",
        book_id: str = "",
        force: bool = False,
        autonomous: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        force = force and not autonomous
        if not force and (reason := reading_block(self, persona_id, now=now, idle_only=not autonomous)):
            return {"status": "skipped", "reason": reason}
        if persona_id in self._inflight:
            return {"status": "skipped", "reason": "inflight"}
        self._inflight.add(persona_id)
        try:
            return await self._run_idle_reading_inner(
                persona_id,
                group_id=group_id,
                target_umo=target_umo,
                candidate_id=candidate_id,
                book_id=book_id,
                force=force, autonomous=autonomous,
                now=now,
            )
        finally:
            self._inflight.discard(persona_id)

    async def _run_idle_reading_inner(
        self,
        persona_id: str,
        *,
        group_id: str = "",
        target_umo: str = "",
        candidate_id: str = "",
        book_id: str = "",
        force: bool = False,
        autonomous: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clean_book_id = str(book_id or "").strip()
        if not candidate_id and not clean_book_id:
            await self.poll_persona_sources(persona_id, force=force, now=ts)
            if not force and not self.autonomous_reading_enabled:
                return {"status": "skipped", "reason": "reading_disabled"}
        target_cand = (
            None
            if clean_book_id
            else (
                self.store.get_candidate(candidate_id)
                if candidate_id
                else next(iter(self.store.list_candidates(persona_id, status="new", limit=5)), None)
            )
        )
        if candidate_id and target_cand is not None and target_cand.persona_id != persona_id:
            return {"status": "skipped", "reason": "candidate_persona_mismatch"}
        if candidate_id and (target_cand is None or target_cand.status != "new"):
            return {"status": "skipped", "reason": "candidate_unavailable"}
        if clean_book_id:
            matched_book = next((b for b in self.store.list_books(persona_id) if b["book_id"] == clean_book_id), None)
            if matched_book is None:
                return {"status": "skipped", "reason": "book_not_found"}
            if matched_book["chapter_index"] >= matched_book["total_chapters"]:
                return {"status": "skipped", "reason": "book_finished"}
            book_reading = matched_book
        else:
            book_reading = None if candidate_id else next(
                (b for b in self.store.list_books(persona_id) if b["status"] == "reading" and b["chapter_index"] < b["total_chapters"]),
                None,
            )
        if target_cand is None and book_reading is None:
            return {"status": "idle_empty", "reason": "no_unread_items"}

        prev_continuity: dict[str, Any] = {}
        if target_cand is not None:
            try:
                text, watch_mode = await self._load_candidate_text(target_cand)
            except AdapterChanged:
                return {"status": "skipped", "reason": "provider_changed"}
            if not reading_sources.current_candidate(self.store, target_cand):
                return {"status": "skipped", "reason": "candidate_changed"}
            title, creator, src_kind, cand_id = target_cand.title, target_cand.creator, target_cand.source_kind, target_cand.candidate_id
        else:
            assert book_reading is not None
            ch = self.store.get_book_chapter(book_reading["book_id"], int(book_reading["chapter_index"]))
            if not ch or not str(ch.get("text") or "").strip():
                return {"status": "idle_empty", "reason": "chapter_missing"}
            prev_continuity = self.store.verified_continuity(persona_id, book_reading["book_id"])
            text = ch["text"]
            watch_mode = "book_excerpt" if len(text) > 3000 or ch["label"].endswith("节") else "book_chapter"
            title = f"{book_reading['title'][:70]} · {ch['label'][:65]}"
            creator, src_kind, cand_id = book_reading["author"], "ebook", book_reading["book_id"]

        if not force and not self.autonomous_reading_enabled:
            return {"status": "skipped", "reason": "reading_disabled"}
        analysis_trace: dict[str, Any] = {}
        proposal, used_llm = await self._deep_read(title=title, creator=creator, text=text, continuity=prev_continuity,
                                                   analysis_trace=analysis_trace,
                                                   source_kind=src_kind, watch_mode=watch_mode)
        if not force and not self.autonomous_reading_enabled:
            return {"status": "skipped", "reason": "reading_disabled"}
        if now is None:
            ts = time.time()
        if target_cand is not None and not reading_sources.current_candidate(self.store, target_cand):
            with self.store.reading_transaction():
                self.store.record_read(persona_id, new_uid("read_"), ts)
                self._update_read_clock(persona_id, ts)
            return {"status": "skipped", "reason": "candidate_changed"}
        if target_cand is None and book_reading is not None and not used_llm:
            fresh_clock = self.clock_service.get_state(persona_id)
            fresh_clock.last_idle_read_at = ts
            self.store.save_clock(fresh_clock)
            return {"status": "retry_later", "reason": "llm_unavailable"}
        if used_llm and proposal.get("worth_recording") is False:
            with self.store.reading_transaction():
                self.store.record_read(persona_id, new_uid("read_"), ts)
                self._update_read_clock(persona_id, ts)
                if target_cand is not None:
                    if not reading_sources.complete_candidate(self.store, target_cand, "skipped"):
                        return {"status": "skipped", "reason": "candidate_changed"}
                elif book_reading is not None and not self.store.advance_book(book_reading):
                    return {"status": "skipped", "reason": "book_changed"}
            return {"status": "skipped", "reason": "not_worth_recording"}
        review_state, review_reason = await self._independent_review(title=title, proposal=proposal, used_llm=used_llm,
                                                                     analysis_trace=analysis_trace,
                                                                     source_kind=src_kind, watch_mode=watch_mode)
        if not force and not self.autonomous_reading_enabled:
            return {"status": "skipped", "reason": "reading_disabled"}

        note = ReadingNote(
            persona_id=persona_id, candidate_id=cand_id, source_kind=src_kind,
            title=title[:140], creator=creator[:80],
            digest=strip_raw_urls(str(proposal.get("digest") or ""))[:220],
            reflection=strip_raw_urls(str(proposal.get("reflection") or ""))[:180],
            watch_mode=watch_mode, review_state=review_state, review_reason=review_reason[:200],
            created_at=ts, **submission_scope(target_cand),
        )
        with self.store.reading_transaction():
            self._update_read_clock(persona_id, ts)
            if target_cand is not None:
                note.candidate_revision = reading_sources.complete_candidate(self.store, target_cand, "read")
                if not note.candidate_revision:
                    self.store.record_read(persona_id, note.note_id, ts)
                    return {"status": "skipped", "reason": "candidate_changed"}
            elif book_reading is not None:
                note.chapter_number = book_reading["chapter_index"] + 1
                note.chapter_total = book_reading["total_chapters"]
                raw = proposal.get("continuity") if isinstance(proposal.get("continuity"), dict) else {}
                # Keep only this chapter's fields. Inherited values must remain
                # tied to their own notes so that a later revocation removes them.
                fields = {
                    "summary": strip_raw_urls(str(raw.get("summary") or note.digest))[:300],
                    "characters": strip_raw_urls(str(raw.get("characters") or ""))[:150],
                    "open_questions": strip_raw_urls(str(raw.get("open_questions") or ""))[:150],
                }
                if not self.store.advance_book(
                    book_reading, note_id=note.note_id, continuity=fields if review_state != "rejected" else None
                ):
                    self.store.record_read(persona_id, note.note_id, ts)
                    return {"status": "skipped", "reason": "book_changed"}
            self.store.save_note(note)

            if review_state == "approved":
                self._materialize_approved_proposal(persona_id, note, proposal, group_id=group_id, target_umo=target_umo, ts=ts)
            elif review_state in {"pending_review", "held"}:
                self.store.update_reading_proposal(
                    note.note_id, {"proposal": proposal, "group_id": group_id, "target_umo": target_umo}
                )
            self.clock_service.record_event(
                persona_id, kind="horizons.read", cause_event_id=note.note_id,
                metadata={"origin_umo": note.origin_umo or target_umo, "review_state_at_read": review_state},
                title=f"空闲精读《{title[:40]}》" if review_state == "approved" and note.visibility == "public" else "空闲精读",
                detail=note.reflection[:200] if review_state == "approved" and note.visibility == "public" else "", fact_kind="external_media", now=ts,
            )
        self.store.prune_old_records(persona_id, max_candidates=self.active_candidate_limit)
        return {"status": "ok", "note": note.to_dict()}

    def _update_read_clock(self, persona_id: str, ts: float) -> None:
        fresh_clock = self.clock_service.get_state(persona_id)
        fresh_clock.last_idle_read_at = max(fresh_clock.last_idle_read_at, ts)
        if fresh_clock.state == "idle":
            fresh_clock.activity_code = "reading"
            fresh_clock.activity_label = "独自阅读"
        self.store.save_clock(fresh_clock)

    def _materialize_approved_proposal(
        self, persona_id: str, note: ReadingNote, proposal: dict[str, Any], *, group_id: str = "", target_umo: str = "", ts: float | None = None
    ) -> None:
        now_ts = time.time() if ts is None else float(ts)
        if note.visibility != "public":
            return
        si = proposal.get("staged_interest") if isinstance(proposal.get("staged_interest"), dict) else {}
        topic = str(si.get("topic") or note.title or "").strip()[:30]
        if topic:
            self.store.upsert_interest(StagedInterest(
                persona_id=persona_id, topic=topic,
                summary=strip_raw_urls(str(si.get("summary") or note.reflection or note.digest))[:140],
                heat_score=1.2, last_reinforced_at=now_ts,
            ), note_id=note.note_id)
        questions = proposal.get("discussion_questions")
        for idx, q in enumerate(questions[:2] if isinstance(questions, list) else []):
            if isinstance(q, dict) and str(q.get("question") or "").strip():
                q_text = strip_raw_urls(str(q["question"]))[:120]
                q_topic = str(q.get("topic") or note.title)[:40]
                discussion = self.store.save_discussion(DiscussionTopic(
                    persona_id=persona_id, group_id=group_id, note_id=note.note_id, target_umo=target_umo,
                    topic=q_topic, question=q_text, created_at=now_ts,
                ))
                if idx == 0 and (target_umo or group_id) and self.is_proactive_allowed(target_umo or group_id):
                    try:
                        self.clock_service.propose_outreach(
                            persona_id, target_umo=target_umo or group_id,
                            topic=q_topic, draft_text=q_text, source_event_id=note.note_id,
                            kind="discussion", source="reading", source_ref=note.note_id,
                            payload={"topic_id": discussion.topic_id, "topic_revision": discussion.revision,
                                     "candidate_id": note.candidate_id, "candidate_revision": note.candidate_revision},
                            audience_scope=(f"group:{group_id}" if group_id else f"umo:{target_umo or group_id}"),
                            target_umos=[target_umo or group_id], heat=0.6,
                            dedupe_key=f"reading:{note.note_id}:{idx}",
                        )
                    except ValueError:
                        pass
        try:
            from .life_threads import LifeThreadService
            LifeThreadService(self.store).enroll_from_reading(persona_id, topic=topic or note.title, note=note, now=now_ts)
        except Exception:
            pass

    async def _load_candidate_text(self, cand: HorizonCandidate) -> tuple[str, str]:
        if cand.content_ready and cand.full_text:
            return cand.full_text, str(cand.meta.get("watch_mode") or "metadata_only")
        selected = self._registration(cand.provider_id)
        if selected is None:
            return cand.summary or cand.title, "metadata_only"
        src = self.store.get_horizon_source(cand.source_id)
        src_dict = src.to_dict() if src else {"source_kind": cand.source_kind, "config": {}}
        if cand.source_kind == "bilibili" and self.bilibili_shared_cookie and not (src_dict.get("config") or {}).get("cookie"):
            src_dict["config"] = {**(src_dict.get("config") or {}), "cookie": self.bilibili_shared_cookie}
        try:
            fetched = await _invoke_adapter(
                selected.handler, "fetch_content", (src_dict, cand.to_dict()),
                {"action": "fetch", "source": src_dict, "candidate": cand.to_dict()}, timeout=30.0,
                current=lambda: not self.handle.disposed and self._registration(cand.provider_id) is selected,
            )
            fmap = fetched if isinstance(fetched, dict) else {}
            body = str(fmap.get("full_text") or "").strip()
            if not body:
                return cand.summary or cand.title, "metadata_only"
            if cand.source_kind == "ebook" and fmap.get("content_origin") in {"ebook_remote", "ebook_chapter", "ebook_remote_html"}:
                return body, "book_excerpt"
            return body, str(fmap.get("watch_mode") or "metadata_only")
        except AdapterChanged:
            raise
        except Exception as exc:
            if self.handle.disposed or self._registration(cand.provider_id) is not selected:
                raise AdapterChanged("Horizon source provider changed") from exc
            return cand.summary or cand.title, "metadata_only"

    async def _deep_read(
        self, *, title: str, creator: str, text: str, continuity: dict[str, Any] | None = None,
        analysis_trace: dict[str, Any] | None = None,
        source_kind: str = "", watch_mode: str = "",
    ) -> tuple[dict[str, Any], bool]:
        return await run_deep_read(
            self.handle,
            title=title,
            creator=creator,
            text=text,
            continuity=continuity,
            analysis_trace=analysis_trace,
            source_kind=source_kind, watch_mode=watch_mode,
            analysis_provider=self.analysis_provider,
            model_timeout=self.model_timeout,
        )

    async def _independent_review(self, *, title: str, proposal: dict[str, Any], used_llm: bool,
                                  analysis_trace: dict[str, Any] | None = None,
                                  source_kind: str = "", watch_mode: str = "") -> tuple[str, str]:
        return await run_independent_review(
            self.handle,
            title=title,
            proposal=proposal,
            analysis_trace=analysis_trace,
            used_llm=used_llm,
            source_kind=source_kind, watch_mode=watch_mode,
            review_mode=self.review_mode,
            analysis_provider=self.analysis_provider,
            review_provider=self.review_provider,
            allow_same_provider_for_review=self.allow_same_provider_for_review,
            model_timeout=self.model_timeout,
        )

    def review_note(self, persona_id: str, note_id: str, *, state: str, reason: str = "") -> dict[str, Any] | None:
        if state not in PROPOSAL_STATES:
            raise ValueError(f"Unsupported review state: {state}")
        with self.store.reading_transaction():
            note = self.store.get_note(persona_id, note_id)
            if note is None:
                return None
            prev_state = note.review_state
            if state == "approved" and not reading_sources.source_available(self.store, note):
                self.store.update_reading_proposal(note_id)
                return {**note.to_dict(), "reason": "source_unavailable"}
            note.review_state = state
            note.review_reason = reason[:200]
            self.store.save_note(note)
            if state == "approved" and prev_state != "approved":
                pending = self.store.update_reading_proposal(note.note_id)
                if not pending:
                    return note.to_dict()
                self._materialize_approved_proposal(
                    persona_id, note, pending.get("proposal") or {},
                    group_id=str(pending.get("group_id") or ""), target_umo=str(pending.get("target_umo") or ""),
                )
            return note.to_dict()

    def list_interests(self, persona_id: str, *, now: float | None = None) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        items = [i.to_dict(now=ts, half_life_days=self.interest_half_life_days) for i in self.store.list_interests(persona_id)]
        # Old unscoped group quotes were saved as global interests. Keep the records but
        # exclude them from persona-wide context and tools.
        items = [i for i in items if not str(i.get("summary") or "").startswith("群聊里反复出现的闲谈")]
        items.sort(key=lambda x: x["decayed_heat"], reverse=True)
        return items

    def build_context_block(
        self,
        persona_id: str,
        *,
        group_id: str = "",
        umo: str = "", sender_id: str = "",
        muted_topics: set[str] | None = None,
        query: str = "",
        history: list[dict[str, Any]] | None = None,
    ) -> str:
        now = time.time()
        notes, interests, discussions = project(self, persona_id, umo, group_id, sender_id)
        return build_horizons_context_block(
            notes=notes[:6], interests=interests, discussions=discussions,
            interest_half_life_days=self.interest_half_life_days,
            group_id=group_id,
            muted_topics=muted_topics,
            query=query,
            history=history,
            now=now,
        )
