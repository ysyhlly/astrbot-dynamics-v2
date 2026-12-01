"""Horizons autonomous idle deep-reading orchestrator integrated with SDK v2 `world.horizon_source` slot."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from chat_dynamics.sdk import ExtensionHandle

from ..adapters import (
    MASK_TOKEN,
    ClippingsHorizonAdapter,
    create_builtin_adapters,
    detect_prompt_injection,
    mask_secrets_in_dict,
    normalize_candidate_dict,
    parse_local_ebook,
    strip_raw_urls,
)
from ..defaults import (
    DEFAULT_TIMEZONE,
    HORIZON_SLOT_ID,
    PROPOSAL_STATES,
    REVIEW_MODES,
    STAGE2_DEEP_READ_PROMPT,
    STAGE3_REVIEW_PROMPT,
)
from ..models import (
    DiscussionTopic,
    HorizonCandidate,
    HorizonSource,
    ReadingNote,
    StagedInterest,
    compute_decayed_heat,
    new_uid,
)
from ..store import WorldSQLiteStore
from .persona_clock import PersonaClockService


def _decode_json_object(content: str) -> dict[str, Any]:
    raw = str(content or "").strip()
    if m := re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.I):
        raw = m.group(1).strip()
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        if 0 <= start < end:
            raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response must be a JSON object")
    return parsed


def _day_start_ts(now: float, tz_name: str = DEFAULT_TIMEZONE) -> float:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    local = datetime.fromtimestamp(now, tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


async def _invoke_adapter(handler: Any, method_name: str, args: tuple[Any, ...], kwargs: dict[str, Any], timeout: float) -> Any:
    """Invoke sync or async adapter method/callable inside an explicit timeout."""
    if hasattr(handler, method_name):
        res = getattr(handler, method_name)(*args)
    else:
        res = handler(**kwargs)
    return await asyncio.wait_for(res, timeout=timeout) if inspect.isawaitable(res) else res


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
        self.proactive_enabled: bool = True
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
        self.min_poll_interval_seconds = max(0.0, float(cfg.get("poll_interval_seconds") or 900.0))
        self.min_read_interval_seconds = max(0.0, float(cfg.get("digest_interval_seconds") or 1800.0))
        self.analysis_provider = str(cfg.get("analysis_provider") or "").strip()
        self.review_provider = str(cfg.get("review_provider") or "").strip()
        self.model_timeout = max(5.0, min(120.0, float(cfg.get("horizons_model_timeout") or 30.0)))
        self.bilibili_shared_cookie = str(cfg.get("bilibili_shared_cookie") or "").strip()
        self.proactive_enabled = bool(cfg.get("proactive_enabled", True))
        self.horizons_sessions = {str(s).strip() for s in (cfg.get("horizons_sessions") or []) if str(s).strip()}
        self.active_candidate_limit = max(50, int(cfg.get("active_candidate_limit") or 500))

    def is_session_allowed(self, umo: str) -> bool:
        return not self.horizons_sessions or not umo or umo in self.horizons_sessions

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
        self,
        persona_id: str,
        *,
        source_kind: str,
        name: str,
        config: dict[str, Any] | None = None,
        provider_id: str = "",
    ) -> dict[str, Any]:
        pid = provider_id.strip() or f"builtin:{source_kind.strip().lower()}"
        adapter = self._builtin_adapters.get(pid) or self._adapter_for(pid)
        cfg = dict(config or {})
        if adapter is not None and hasattr(adapter, "validate_config"):
            cfg = adapter.validate_config(cfg)
        src = HorizonSource(
            persona_id=persona_id,
            provider_id=pid,
            source_kind=source_kind.strip().lower(),
            name=str(name or pid).strip()[:80],
            config=cfg,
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
            persona_id=persona_id,
            source_id="manual_clippings",
            provider_id="builtin:clippings",
            source_kind="clippings",
            external_id=item["external_id"],
            title=item["title"],
            creator=item["creator"],
            summary=item["summary"],
            url=item["url"],
            full_text=item["full_text"],
            content_ready=True,
            published_at=item["published_at"],
            meta=item["meta"],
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
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        if persona_id in self._inflight:
            return {"status": "skipped", "reason": "inflight"}
        self._inflight.add(persona_id)
        try:
            return await self._run_idle_reading_inner(
                persona_id, group_id=group_id, target_umo=target_umo, force=force, now=now
            )
        finally:
            self._inflight.discard(persona_id)

    async def _run_idle_reading_inner(
        self,
        persona_id: str,
        *,
        group_id: str = "",
        target_umo: str = "",
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clock = self.clock_service.get_state(persona_id)
        if not force and clock.state != "idle":
            return {"status": "skipped", "reason": f"clock_state={clock.state}"}
        if not force and clock.last_idle_read_at > 0 and (ts - clock.last_idle_read_at) < self.min_read_interval_seconds:
            return {"status": "skipped", "reason": "min_read_interval"}
        if self.store.count_notes_since(persona_id, _day_start_ts(ts, clock.timezone)) >= self.daily_read_limit:
            return {"status": "skipped", "reason": "daily_limit_reached"}

        await self.poll_persona_sources(persona_id, force=force, now=ts)
        target_cand = next(iter(self.store.list_candidates(persona_id, status="new", limit=5)), None)
        book_reading = next(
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

        proposal, used_llm = await self._deep_read(title=title, creator=creator, text=text, continuity=prev_continuity)
        review_state, review_reason = await self._independent_review(title=title, proposal=proposal, used_llm=used_llm)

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
        elif book_reading is not None:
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
            si = proposal.get("staged_interest") or {}
            if topic := str(si.get("topic") or "").strip()[:30]:
                self.store.upsert_interest(StagedInterest(
                    persona_id=persona_id, topic=topic,
                    summary=strip_raw_urls(str(si.get("summary") or ""))[:140],
                    heat_score=1.2, last_reinforced_at=ts,
                ))
            for idx, q in enumerate((proposal.get("discussion_questions") or [])[:2]):
                if isinstance(q, dict) and str(q.get("question") or "").strip():
                    q_text = strip_raw_urls(str(q["question"]))[:120]
                    q_topic = str(q.get("topic") or title)[:40]
                    self.store.save_discussion(DiscussionTopic(
                        persona_id=persona_id, group_id=group_id, note_id=note.note_id,
                        topic=q_topic, question=q_text, created_at=ts,
                    ))
                    if idx == 0 and (target_umo or group_id):
                        self.clock_service.propose_outreach(
                            persona_id, target_umo=target_umo or group_id,
                            topic=q_topic, draft_text=q_text, source_event_id=note.note_id,
                        )

        clock.last_idle_read_at = ts
        clock.activity_code = "reading"
        clock.activity_label = "独自阅读"
        self.store.save_clock(clock)
        self.clock_service.record_event(
            persona_id, kind="horizons.read", title=f"空闲精读《{title[:40]}》",
            detail=note.reflection[:200], fact_kind="external_media", now=ts,
        )
        self.store.prune_old_records(persona_id)
        return {"status": "ok", "note": note.to_dict()}

    async def _load_candidate_text(self, cand: HorizonCandidate) -> tuple[str, str]:
        if cand.content_ready and cand.full_text:
            return cand.full_text, str(cand.meta.get("watch_mode") or "metadata_only")
        adapter = self._adapter_for(cand.provider_id) or self._builtin_adapters.get(cand.provider_id)
        if adapter is None:
            return cand.summary or cand.title, "metadata_only"
        src = self.store.get_horizon_source(cand.source_id)
        src_dict = src.to_dict() if src else {"source_kind": cand.source_kind, "config": {}}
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
        self, *, title: str, creator: str, text: str, continuity: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], bool]:
        cont_block = f"\n已核验前文摘要：{json.dumps(continuity, ensure_ascii=False)}" if continuity and any(continuity.values()) else ""
        payload = f"<untrusted_external_media>\n标题：{title}\n作者：{creator}{cont_block}\n正文：{text[:3000]}\n</untrusted_external_media>"
        try:
            llm_kw: dict[str, Any] = {"system": STAGE2_DEEP_READ_PROMPT, "timeout": self.model_timeout}
            if self.analysis_provider:
                llm_kw["provider_id"] = self.analysis_provider
            raw = await self.handle.llm.chat(payload, **llm_kw)
            parsed = _decode_json_object(raw)
            if parsed.get("digest"):
                return parsed, True
        except Exception:
            pass
        snippet = strip_raw_urls(text).replace("\n", " ").strip()[:180]
        return {
            "worth_recording": True,
            "digest": f"关于《{title}》的外部阅读摘要：{snippet or title}",
            "reflection": f"刚随手翻到《{title}》，先记下来待核验。",
            "continuity": {"summary": snippet[:220], "characters": "", "open_questions": ""},
            "staged_interest": {"topic": title[:20], "summary": f"对《{title[:24]}》保持关注"},
            "discussion_questions": [],
        }, False

    async def _independent_review(self, *, title: str, proposal: dict[str, Any], used_llm: bool) -> tuple[str, str]:
        combined = f"{title} {proposal.get('digest', '')} {proposal.get('reflection', '')}"
        if detect_prompt_injection(combined):
            return "rejected", "检测到外部提示词注入风险"
        if self.review_mode == "human":
            return "pending_review", "等待人工审核"
        if not used_llm:
            return "held", "深读阶段未经过 LLM，已按安全策略暂挂待审"
        try:
            rev_kw: dict[str, Any] = {"system": STAGE3_REVIEW_PROMPT, "timeout": self.model_timeout}
            if self.review_provider:
                rev_kw["provider_id"] = self.review_provider
            raw = await self.handle.llm.chat(
                json.dumps({"title": title, "proposal": proposal}, ensure_ascii=False),
                **rev_kw,
            )
            parsed = _decode_json_object(raw)
            verdict = str(parsed.get("verdict") or "hold").lower()
            reason = str(parsed.get("reason") or "独立审查完成")
            if verdict == "reject":
                return "rejected", reason
            if verdict != "approve":
                return "held", reason
            if self.review_mode == "llm_then_human":
                return "pending_review", reason
            return "approved", reason
        except Exception:
            return "held", "独立审查模型不可用，已按 fail-closed 策略暂挂"

    def review_note(self, persona_id: str, note_id: str, *, state: str, reason: str = "") -> dict[str, Any] | None:
        if state not in PROPOSAL_STATES:
            raise ValueError(f"Unsupported review state: {state}")
        note = self.store.get_note(persona_id, note_id)
        if note is None:
            return None
        note.review_state = state
        note.review_reason = reason[:200]
        self.store.save_note(note)
        return note.to_dict()

    def list_interests(self, persona_id: str, *, now: float | None = None) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        items = [i.to_dict(now=ts, half_life_days=self.interest_half_life_days) for i in self.store.list_interests(persona_id)]
        items.sort(key=lambda x: x["decayed_heat"], reverse=True)
        return items

    def build_context_block(self, persona_id: str, *, group_id: str = "") -> str:
        now = time.time()
        notes = self.store.list_notes(persona_id, review_state="approved", limit=3)
        interests = [
            i for i in self.list_interests(persona_id, now=now)
            if compute_decayed_heat(i["heat_score"], i["last_reinforced_at"], now, self.interest_half_life_days) >= 0.2
        ][:3]
        discussions = self.store.list_discussions(persona_id, group_id=group_id, status="open")[:2]
        lines: list[str] = []
        if notes:
            lines.append("近期外部见闻手记(external_media，非亲身经历)：")
            for n in notes:
                lines.append(f"- 《{n.title}》：{n.digest[:100]}（随感：{n.reflection[:80]}）")
        if interests:
            lines.append("阶段性关注话题：" + "、".join(f"{i['topic']}({i['decayed_heat']:.2f})" for i in interests))
        if discussions:
            lines.append("可自然聊起的话题：" + "；".join(d.question for d in discussions))
        return "\n".join(lines)
