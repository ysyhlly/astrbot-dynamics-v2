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
    normalize_candidate_dict,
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
from ..store import WorldSQLiteStore
from .horizons_helpers import (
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
from .persona_clock import PersonaClockService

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
        self.idle_reading_enabled = True
        self.proactive_enabled: bool = True
        self.proactive_sessions: set[str] = set()
        self.allow_same_provider_for_review: bool = False
        self.horizons_sessions: set[str] = set()
        self.active_candidate_limit: int = 500
        self._builtin_adapters: dict[str, Any] = {}
        saved_pending = self.store.get_internal_state("pending_proposals", {})
        self._pending_proposals: dict[str, dict[str, Any]] = (
            dict(saved_pending) if isinstance(saved_pending, dict) else {}
        )
        self._inflight: set[str] = set()
        self.register_builtin_adapters()

    def _save_pending_proposals(self) -> None:
        while len(self._pending_proposals) > 100:
            self._pending_proposals.pop(next(iter(self._pending_proposals)), None)
        self.store.set_internal_state("pending_proposals", self._pending_proposals)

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
        self.idle_reading_enabled = bool(cfg.get("enable_idle_reading", True))
        self.proactive_enabled = bool(cfg.get("proactive_enabled", True))
        self.proactive_sessions = {str(s).strip() for s in (cfg.get("proactive_sessions") or []) if str(s).strip()}
        self.horizons_sessions = {str(s).strip() for s in (cfg.get("horizons_sessions") or []) if str(s).strip()}
        self.active_candidate_limit = max(50, int(cfg.get("active_candidate_limit") or 500))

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

    def _adapter_for(self, provider_id: str) -> Any | None:
        for cand in self.handle.slots.get_active_candidates(HORIZON_SLOT_ID):
            if cand.provider_id == provider_id:
                return cand.handler
        return None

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
        self.store.save_horizon_source(src)
        return {**src.to_dict(), "config": mask_secrets_in_dict(src.config)}

    def edit_note(
        self, persona_id: str, note_id: str, *, title: str | None = None, digest: str | None = None, reflection: str | None = None
    ) -> dict[str, Any] | None:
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
        self.store.upsert_candidate(cand)
        return cand.to_dict()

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
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        active_map = {c.provider_id: c for c in self.handle.slots.get_active_candidates(HORIZON_SLOT_ID)}
        sources = self.store.list_horizon_sources(persona_id)
        ingested = polled = 0
        errors: list[str] = []

        for src in sources:
            if not src.enabled or src.cooldown_until > ts:
                continue
            if not force and src.last_polled_at > 0 and (ts - src.last_polled_at) < self.min_poll_interval_seconds:
                continue
            cand_slot = active_map.get(src.provider_id)
            if cand_slot is None:
                continue
            polled += 1
            try:
                src_dict = src.to_dict()
                if src.source_kind == "bilibili" and self.bilibili_shared_cookie and not (src_dict.get("config") or {}).get("cookie"):
                    src_dict["config"] = {**(src_dict.get("config") or {}), "cookie": self.bilibili_shared_cookie}
                res = await _invoke_adapter(
                    cand_slot.handler,
                    "poll",
                    (src_dict, src.cursor),
                    {"action": "poll", "source": src_dict, "cursor": src.cursor},
                    timeout=15.0,
                )
                self.handle.slots.record_success(HORIZON_SLOT_ID, src.provider_id)
                res_map = res if isinstance(res, dict) else {}
                src.cursor = dict(res_map.get("next_cursor") or src.cursor)
                src.cooldown_until = float(res_map.get("cooldown_until") or 0.0)
                src.last_polled_at = ts
                status_str = str(res_map.get("status", "ok"))
                src.last_error = "" if status_str.startswith(("ok", "not_modified")) else status_str
                self.store.save_horizon_source(src)
                for raw in res_map.get("items") or []:
                    if not isinstance(raw, dict):
                        continue
                    norm = normalize_candidate_dict(
                        external_id=str(raw.get("external_id") or new_uid("ext_")),
                        source_kind=str(raw.get("source_kind") or src.source_kind),
                        title=str(raw.get("title") or "未命名"),
                        creator=str(raw.get("creator") or ""),
                        summary=str(raw.get("summary") or ""),
                        url=str(raw.get("url") or ""),
                        published_at=float(raw.get("published_at") or ts),
                        content_ready=bool(raw.get("content_ready")),
                        full_text=str(raw.get("full_text") or ""),
                        meta=dict(raw.get("meta") or {}),
                    )
                    cand = HorizonCandidate(
                        persona_id=persona_id, source_id=src.source_id, provider_id=src.provider_id, **norm
                    )
                    self.store.upsert_candidate(cand)
                    ingested += 1
            except Exception as exc:
                self.handle.slots.record_failure(HORIZON_SLOT_ID, src.provider_id, exc)
                src.last_error = str(exc)[:180]
                src.last_polled_at = ts
                self.store.save_horizon_source(src)
                errors.append(f"{src.provider_id}: {exc}")

        return {"polled": polled, "ingested": ingested, "errors": errors}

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
                force=force and not autonomous, autonomous=autonomous,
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
        clock = self.clock_service.get_state(persona_id)
        if not force and clock.state != "idle" and not (autonomous and clock.state == "awake"):
            return {"status": "skipped", "reason": f"clock_state={clock.state}"}
        if not force and clock.last_idle_read_at > 0 and (ts - clock.last_idle_read_at) < self.min_read_interval_seconds:
            return {"status": "skipped", "reason": "min_read_interval"}
        if not force and self.store.count_notes_since(persona_id, _day_start_ts(ts, clock.timezone)) >= self.daily_read_limit:
            return {"status": "skipped", "reason": "daily_limit_reached"}

        clean_book_id = str(book_id or "").strip()
        if not candidate_id and not clean_book_id:
            await self.poll_persona_sources(persona_id, force=force, now=ts)
        target_cand = (
            None
            if clean_book_id
            else (
                self.store.get_candidate(candidate_id)
                if candidate_id
                else next(iter(self.store.list_candidates(persona_id, status="new", limit=5)), None)
            )
        )
        if autonomous and candidate_id and (target_cand is None or target_cand.status != "new"):
            return {"status": "skipped", "reason": "candidate_unavailable"}
        if candidate_id and target_cand is not None and target_cand.persona_id != persona_id:
            return {"status": "skipped", "reason": "candidate_persona_mismatch"}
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
            text, watch_mode = await self._load_candidate_text(target_cand)
            title, creator, src_kind, cand_id = target_cand.title, target_cand.creator, target_cand.source_kind, target_cand.candidate_id
        else:
            assert book_reading is not None
            ch = self.store.get_book_chapter(book_reading["book_id"], int(book_reading["chapter_index"]))
            if not ch:
                return {"status": "idle_empty", "reason": "chapter_missing"}
            prev_continuity = dict(book_reading.get("continuity") or {})
            text, watch_mode = ch["text"], "metadata_only"
            title, creator, src_kind, cand_id = f"{book_reading['title']} · {ch['label']}", book_reading["author"], "ebook", book_reading["book_id"]

        proposal, used_llm = await self._deep_read(title=title, creator=creator, text=text, continuity=prev_continuity,
                                                   source_kind=src_kind, watch_mode=watch_mode)
        if target_cand is None and book_reading is not None and not used_llm:
            fresh_clock = self.clock_service.get_state(persona_id)
            fresh_clock.last_idle_read_at = ts
            self.store.save_clock(fresh_clock)
            return {"status": "retry_later", "reason": "llm_unavailable"}
        if used_llm and proposal.get("worth_recording") is False:
            if target_cand is not None:
                self.store.set_candidate_status(target_cand.candidate_id, "skipped")
            elif book_reading is not None:
                next_idx = int(book_reading["chapter_index"]) + 1
                next_status = "finished" if next_idx >= int(book_reading["total_chapters"]) else "reading"
                self.store.update_book_progress(
                    book_reading["book_id"], chapter_index=next_idx, status=next_status, continuity=prev_continuity
                )
            return {"status": "skipped", "reason": "not_worth_recording"}
        review_state, review_reason = await self._independent_review(title=title, proposal=proposal, used_llm=used_llm,
                                                                     source_kind=src_kind, watch_mode=watch_mode)

        note = ReadingNote(
            persona_id=persona_id, candidate_id=cand_id, source_kind=src_kind,
            title=title[:140], creator=creator[:80],
            digest=strip_raw_urls(str(proposal.get("digest") or ""))[:220],
            reflection=strip_raw_urls(str(proposal.get("reflection") or ""))[:180],
            watch_mode=watch_mode, review_state=review_state, review_reason=review_reason[:200],
            created_at=ts,
        )
        self.store.save_note(note)

        if target_cand is not None:
            self.store.set_candidate_status(target_cand.candidate_id, "read")
        elif book_reading is not None and used_llm:
            next_idx = int(book_reading["chapter_index"]) + 1
            next_status = "finished" if next_idx >= int(book_reading["total_chapters"]) else "reading"
            raw_cont = proposal.get("continuity") if isinstance(proposal.get("continuity"), dict) else {}
            merged_cont = {
                "summary": strip_raw_urls(str(raw_cont.get("summary") or note.digest or prev_continuity.get("summary") or ""))[:300],
                "characters": strip_raw_urls(str(raw_cont.get("characters") or prev_continuity.get("characters") or ""))[:150],
                "open_questions": strip_raw_urls(str(raw_cont.get("open_questions") or prev_continuity.get("open_questions") or ""))[:150],
            }
            self.store.update_book_progress(book_reading["book_id"], chapter_index=next_idx, status=next_status, continuity=merged_cont)

        if review_state == "approved":
            self._materialize_approved_proposal(persona_id, note, proposal, group_id=group_id, target_umo=target_umo, ts=ts)
        elif review_state in {"pending_review", "held"}:
            self._pending_proposals[note.note_id] = {"proposal": proposal, "group_id": group_id, "target_umo": target_umo}
            self._save_pending_proposals()

        fresh_clock = self.clock_service.get_state(persona_id)
        fresh_clock.last_idle_read_at = ts
        if fresh_clock.state == "idle":
            fresh_clock.activity_code = "reading"
            fresh_clock.activity_label = "独自阅读"
        self.store.save_clock(fresh_clock)
        self.clock_service.record_event(
            persona_id, kind="horizons.read", title=f"空闲精读《{title[:40]}》",
            detail=note.reflection[:200], fact_kind="external_media", now=ts,
        )
        self.store.prune_old_records(persona_id, max_candidates=self.active_candidate_limit)
        return {"status": "ok", "note": note.to_dict()}

    def _materialize_approved_proposal(
        self, persona_id: str, note: ReadingNote, proposal: dict[str, Any], *, group_id: str = "", target_umo: str = "", ts: float | None = None
    ) -> None:
        now_ts = time.time() if ts is None else float(ts)
        si = proposal.get("staged_interest") if isinstance(proposal.get("staged_interest"), dict) else {}
        topic = str(si.get("topic") or note.title or "").strip()[:30]
        if topic:
            self.store.upsert_interest(StagedInterest(
                persona_id=persona_id, topic=topic,
                summary=strip_raw_urls(str(si.get("summary") or note.reflection or note.digest))[:140],
                heat_score=1.2, last_reinforced_at=now_ts,
            ))
        for idx, q in enumerate((proposal.get("discussion_questions") or [])[:2]):
            if isinstance(q, dict) and str(q.get("question") or "").strip():
                q_text = strip_raw_urls(str(q["question"]))[:120]
                q_topic = str(q.get("topic") or note.title)[:40]
                self.store.save_discussion(DiscussionTopic(
                    persona_id=persona_id, group_id=group_id, note_id=note.note_id,
                    topic=q_topic, question=q_text, created_at=now_ts,
                ))
                if idx == 0 and (target_umo or group_id) and self.is_proactive_allowed(target_umo or group_id):
                    try:
                        self.clock_service.propose_outreach(
                            persona_id, target_umo=target_umo or group_id,
                            topic=q_topic, draft_text=q_text, source_event_id=note.note_id,
                            kind="discussion", source="reading", source_ref=note.note_id,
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
        adapter = self._adapter_for(cand.provider_id) or self._builtin_adapters.get(cand.provider_id)
        if adapter is None:
            return cand.summary or cand.title, "metadata_only"
        src = self.store.get_horizon_source(cand.source_id)
        src_dict = src.to_dict() if src else {"source_kind": cand.source_kind, "config": {}}
        if cand.source_kind == "bilibili" and self.bilibili_shared_cookie and not (src_dict.get("config") or {}).get("cookie"):
            src_dict["config"] = {**(src_dict.get("config") or {}), "cookie": self.bilibili_shared_cookie}
        try:
            fetched = await _invoke_adapter(
                adapter, "fetch_content", (src_dict, cand.to_dict()),
                {"action": "fetch", "source": src_dict, "candidate": cand.to_dict()}, timeout=30.0,
            )
            fmap = fetched if isinstance(fetched, dict) else {}
            return str(fmap.get("full_text") or cand.summary or cand.title), str(fmap.get("watch_mode") or "metadata_only")
        except Exception:
            return cand.summary or cand.title, "metadata_only"

    async def _deep_read(
        self, *, title: str, creator: str, text: str, continuity: dict[str, Any] | None = None,
        source_kind: str = "", watch_mode: str = "",
    ) -> tuple[dict[str, Any], bool]:
        return await run_deep_read(
            self.handle,
            title=title,
            creator=creator,
            text=text,
            continuity=continuity,
            source_kind=source_kind, watch_mode=watch_mode,
            analysis_provider=self.analysis_provider,
            model_timeout=self.model_timeout,
        )

    async def _independent_review(self, *, title: str, proposal: dict[str, Any], used_llm: bool,
                                  source_kind: str = "", watch_mode: str = "") -> tuple[str, str]:
        return await run_independent_review(
            self.handle,
            title=title,
            proposal=proposal,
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
        note = self.store.get_note(persona_id, note_id)
        if note is None:
            return None
        prev_state = note.review_state
        note.review_state = state
        note.review_reason = reason[:200]
        self.store.save_note(note)
        if state == "approved" and prev_state != "approved":
            pending = self._pending_proposals.pop(note.note_id, None)
            if pending is not None:
                self._save_pending_proposals()
            else:
                pending = {}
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
        muted_topics: set[str] | None = None,
        query: str = "",
        history: list[dict[str, Any]] | None = None,
    ) -> str:
        now = time.time()
        return build_horizons_context_block(
            notes=self.store.list_notes(persona_id, review_state="approved", limit=6),
            interests=self.list_interests(persona_id, now=now),
            discussions=self.store.list_discussions(persona_id, group_id=group_id, status="open"),
            interest_half_life_days=self.interest_half_life_days,
            group_id=group_id,
            muted_topics=muted_topics,
            query=query,
            history=history,
            now=now,
        )
