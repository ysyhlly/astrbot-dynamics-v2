"""World-side autonomy state + intent-ledger HTTP handlers."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk import ExtensionHandle
from chat_dynamics.sdk.expression import preferred_self

from .api_goals import register_goals
from .defaults import API_PREFIX
from .services.autonomy_reading import match_unread, reading_block
from .services.autonomy_state import apply_deltas, clock_summary, default_state, normalize_state, settle_state
from .services.goal_book import GoalBook
from .services.intent_manager import IntentManager
from .services.life_book import LifeBook
from .services.life_threads import LifeThreadService

_STATE_SETTLE_PERSIST_SECONDS = 300.0


def _inputs(params: dict[str, Any] | None, body: dict[str, Any] | None, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    q: dict[str, Any] = {}
    if isinstance(params, dict):
        q.update(params)
    query = kwargs.get("query")
    if isinstance(query, dict):
        q.update(query)
    for k, v in kwargs.items():
        if k != "query":
            q[k] = v
    b: dict[str, Any] = dict(body) if isinstance(body, dict) else {}
    return q, b


class WorldAutonomyAPI:
    """Registers autonomy state / intent endpoints under /api/dynamics/world/autonomy/*."""

    def __init__(self, handle: ExtensionHandle, clock: Any, horizons: Any = None, *,
                 subsystems: Any = None, config_service: Any = None) -> None:
        self.horizons = horizons
        self.handle = handle
        self.clock = clock
        self.store = clock.store
        self.intents = IntentManager(self.store)
        self.threads = LifeThreadService(self.store)
        self.goals = GoalBook(self.store)
        self.life = LifeBook(clock, subsystems, config_service) if subsystems and config_service else None

    def _pid(self, q: dict[str, Any], b: dict[str, Any]) -> str:
        raw = str(b.get("persona_id") or q.get("persona_id") or "").strip()
        personas = self.store.list_personas()
        if not raw or (raw == "default" and personas and "default" not in personas):
            return personas[0] if personas else "default"
        return raw

    def _clock_dict(self, pid: str, now: float) -> dict[str, Any]:
        return clock_summary(self.clock.get_state(pid), now=now)

    def _settled(self, pid: str, now: float) -> tuple[dict[str, Any], float]:
        row = self.store.fetchone("SELECT state_json, updated_at FROM autonomy_state WHERE persona_id = ?", (pid,))
        raw = self.store.loads_json(row["state_json"], {}) if row else {}
        saved_at = float(row["updated_at"]) if row else 0.0
        base = normalize_state(raw, now=now) if raw else default_state(now)
        clock = self._clock_dict(pid, now)
        state = settle_state(base, clock=clock, now=now)
        if (not row) or (now - saved_at >= _STATE_SETTLE_PERSIST_SECONDS):
            self.store.execute(
                "INSERT OR REPLACE INTO autonomy_state(persona_id, state_json, updated_at) VALUES (?, ?, ?)",
                (pid, self.store.dumps_json(state), now),
            )
            saved_at = now
        return state, saved_at

    def _state_payload(self, pid: str, now: float) -> dict[str, Any]:
        state, saved_at = self._settled(pid, now)
        clock = self._clock_dict(pid, now)
        card = self.store.get_card_by_persona(pid)
        character = {"name": str(card.name or "")[:50], "personality": str(card.personality or "")[:600]} if card else {}
        if card and (pronoun := preferred_self({"system_prompt": card.system_prompt})):
            character["first_person"] = pronoun
        blocked = reading_block(self.horizons, pid, now=now) if self.horizons is not None else ""
        return {"persona_id": pid, "autonomy": state, "clock": clock, "character": character, "updated_at": saved_at,
                "reading_block": blocked}

    def register(self) -> None:
        register_goals(self.handle, self.goals, self.clock)
        if self.life:
            self.life.register(self.handle)
        self.handle.register_api("GET", f"{API_PREFIX}/autonomy/state", self.get_state, summary="读取角色自主状态")
        self.handle.register_api("POST", f"{API_PREFIX}/autonomy/state", self.post_state, summary="调整或重置角色自主状态")
        self.handle.register_api("GET", f"{API_PREFIX}/autonomy/intents", self.list_intents, summary="查询自主意图账本")
        self.handle.register_api("POST", f"{API_PREFIX}/autonomy/intents", self.mutate_intent, summary="创建/领取/延迟/放弃意图")
        self.handle.register_api("GET", f"{API_PREFIX}/autonomy/threads", self.list_threads, summary="查询持续生活线程")
        self.handle.register_api("POST", f"{API_PREFIX}/autonomy/threads", self.mutate_thread, summary="创建/推进/暂停/完成持续生活线程")

    async def get_state(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _inputs(params, body, kwargs)
        pid = self._pid(q, b)
        return {"ok": True, "data": self._state_payload(pid, time.time())}

    async def post_state(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _inputs(params, body, kwargs)
        pid = self._pid(q, b)
        now = time.time()
        action = str(b.get("action") or "adjust").strip().lower()
        if action == "reset":
            state = default_state(now)
            self.store.execute(
                "INSERT OR REPLACE INTO autonomy_state(persona_id, state_json, updated_at) VALUES (?, ?, ?)",
                (pid, self.store.dumps_json(state), now),
            )
            return {"ok": True, "data": self._state_payload(pid, now)}
        state, _ = self._settled(pid, now)
        deltas = b.get("deltas") if isinstance(b.get("deltas"), dict) else {}
        state = apply_deltas(state, deltas, now=now)
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_state(persona_id, state_json, updated_at) VALUES (?, ?, ?)",
            (pid, self.store.dumps_json(state), now),
        )
        return {"ok": True, "data": self._state_payload(pid, now)}

    async def list_intents(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _inputs(params, body, kwargs)
        pid = self._pid(q, b)
        raw_status = str(q.get("status") or "").strip()
        statuses = [s.strip() for s in raw_status.split(",") if s.strip()] if raw_status else None
        limit = max(1, min(500, int(q.get("limit") or 100)))
        items = self.intents.list(pid, statuses=statuses, limit=limit, include_expired=bool(q.get("include_expired")), now=time.time())
        if q.get("for_autonomy"):
            items = [it for it in items if self._with_evidence(it, pid)]
        return {"ok": True, "data": {"items": items, "persona_id": pid}}

    def _with_evidence(self, intent: dict[str, Any], pid: str) -> bool:
        if intent.get("source") == "life_action":
            return bool(self.life and self.life.valid_offer(pid, intent))
        if intent.get("source") == "goal":
            goal = self.goals.check_offer(pid, intent)
            if goal is None:
                return False
            intent["goal_refs"] = list(goal["refs"])
            return True
        if intent.get("source") != "reading":
            return True
        ref = str(intent.get("source_ref") or intent.get("source_event_id") or "")
        note = self.store.get_note(pid, ref) if ref else None
        if not note or note.review_state != "approved":
            return False
        intent["reading"] = {"watch_mode": note.watch_mode, "digest": note.digest, "reflection": note.reflection,
                             "source_kind": note.source_kind, "title": note.title}
        return True

    async def mutate_intent(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _inputs(params, body, kwargs)
        pid = self._pid(q, b)
        now = time.time()
        action = str(b.get("action") or "create").strip().lower()
        intent_id = str(b.get("intent_id") or "").strip()
        if action == "expire_due":
            return {"ok": True, "data": {"expired": self.intents.expire_due(pid, now=now)}}
        if action == "recover_stale":
            return {"ok": True, "data": {"recovered": self.intents.recover_stale_claims(now=now)}}
        if action == "create":
            if str(b.get("source") or "").strip() in {"goal", "life_action"}:
                raise ValueError("Reserved source")
            intent = self.intents.create(
                pid,
                target_umo=str(b.get("target_umo") or ""),
                topic=str(b.get("topic") or ""),
                draft_text=str(b.get("draft_text") or ""),
                kind=str(b.get("kind") or "musing"),
                source=str(b.get("source") or "manual"),
                source_ref=str(b.get("source_ref") or b.get("source_event_id") or ""),
                audience_scope=str(b.get("audience_scope") or ""),
                target_umos=b.get("target_umos") if isinstance(b.get("target_umos"), list) else None,
                payload=b.get("payload") if isinstance(b.get("payload"), dict) else None,
                heat=float(b.get("heat") or 0.5),
                dedupe_key=str(b.get("dedupe_key") or ""),
                ttl_seconds=float(b.get("ttl_seconds") or 7200.0),
                now=now,
            )
            return {"ok": True, "data": {"intent": intent}}
        current = self.intents.get(intent_id)
        if not current or current["persona_id"] != pid:
            return {"ok": False, "error": "unknown_intent"}
        if action in {"claim", "check"} and b.get("for_autonomy") and not self._with_evidence(current, pid):
            return {"ok": False, "error": "source_unavailable"}
        if action in {"release", "check", "mark_sent"} and b.get("claimed_by") and current.get("claimed_by") != b["claimed_by"]:
            return {"ok": False, "error": "claim_changed"}
        if action == "check":
            valid = current["status"] == "claimed" and (not current["expires_at"] or current["expires_at"] > now)
            return {"ok": valid, "data": {"intent": current} if valid else {}}
        if action == "claim":
            got = self.intents.claim(intent_id, str(b.get("claimed_by") or "manual"), now=now)
            if got is None:
                return {"ok": False, "error": "not_claimable"}
            return {"ok": True, "data": {"intent": got}}
        if action == "release":
            released = self.intents.release(intent_id, failed=bool(b.get("failed")), now=now)
            return {"ok": bool(released), "data": {"intent": released}}
        if action == "defer":
            until = b.get("until")
            if until is None:
                until = now + max(1.0, float(b.get("defer_minutes") or 60.0)) * 60.0
            deferred = self.intents.defer(intent_id, float(until), now=now)
            return {"ok": bool(deferred), "data": {"intent": deferred}}
        if action == "drop":
            dropped = self.intents.drop(intent_id, str(b.get("reason") or "dropped"), now=now)
            return {"ok": bool(dropped), "data": {"intent": dropped}}
        if action == "mark_sent":
            got = self.intents.mark_sent(intent_id, str(b.get("umo") or ""), now=now)
            if got is None:
                return {"ok": False, "error": "intent_not_claimed"}
            return {"ok": True, "data": {"intent": got}}
        raise ValueError(f"Unsupported intent action: {action}")


    async def list_threads(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _inputs(params, body, kwargs)
        pid = self._pid(q, b)
        items = self.threads.list_threads(pid, status=str(q.get("status") or ""), limit=int(q.get("limit") or 50))
        if q.get("readable"):
            matches = await self.store.arun(lambda: match_unread(self.store, pid, items))
            items = [{**it, "next_read": matches[it["thread_id"]]} for it in items if it["thread_id"] in matches]
        return {"ok": True, "data": {"items": items, "persona_id": pid}}

    async def mutate_thread(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _inputs(params, body, kwargs)
        pid = self._pid(q, b)
        action = str(b.get("action") or "create").strip().lower()
        now = time.time()
        thread_id = str(b.get("thread_id") or "").strip()
        if action == "create":
            if b.get("origin") == "self_goal":
                raise ValueError("Reserved origin")
            item = self.threads.create(
                pid, title=str(b.get("title") or ""), kind=str(b.get("kind") or "curiosity"),
                origin=str(b.get("origin") or "manual"),
                source_refs=b.get("source_refs") if isinstance(b.get("source_refs"), list) else None,
                note=str(b.get("note") or ""), now=now,
            )
            return {"ok": True, "data": {"thread": item}}
        existing = self.threads.get(thread_id)
        if not existing or existing.get("origin") == "self_goal" or existing["persona_id"] != pid:
            return {"ok": False, "error": "unknown_thread"}
        if action == "advance":
            if b.get("stage") == "pursue" and b.get("evidence_ref"):
                note = self.store.get_note(pid, str(b["evidence_ref"]))
                if existing["status"] != "active" or not note or note.review_state != "approved":
                    return {"ok": False, "error": "source_unavailable"}
                b["note"] = note.digest or note.title
            item = self.threads.advance(
                thread_id, stage=str(b.get("stage") or "note"), note=str(b.get("note") or ""),
                evidence_ref=str(b.get("evidence_ref") or ""), heat_delta=float(b.get("heat_delta") or 0.0), now=now,
            )
            return {"ok": bool(item), "data": {"thread": item}}
        status_map = {"pause": "paused", "resume": "active", "complete": "completed", "drop": "dropped"}
        if action in status_map:
            item = self.threads.set_status(thread_id, status_map[action], now=now, note=str(b.get("note") or ""))
            return {"ok": bool(item), "data": {"thread": item}}
        raise ValueError(f"Unsupported life-thread action: {action}")
