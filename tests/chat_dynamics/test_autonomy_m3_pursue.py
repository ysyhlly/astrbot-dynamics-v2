"""M3 tests: pursue action selects a life thread and triggers an actual reading attempt."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from chat_dynamics.services.autonomy_decision import parse_decision
from chat_dynamics.services.autonomy_service import WORLD_HORIZONS_NOTES_PATH, WORLD_THREADS_PATH, AutonomyService
from chat_dynamics.store import CoreSessionStore


class _Cfg:
    decision_provider = ""
    reply_provider = ""

    def is_scope_enabled(self, group_id: str, *, is_private: bool = False) -> bool:
        return bool(group_id)


class _Sched:
    def __init__(self, store: CoreSessionStore) -> None:
        self.store = store
        self.runtime_tuning = {"autonomy_mode": "live", "autonomy_allow_low_info": True}
        self.config = _Cfg()
        self._sessions: dict = {}
        self._outreach_timestamps: dict = {}

    def is_shadow_mode_for(self, gid: str) -> bool:
        return False

    def resolve_reply_provider_id(self, *, is_private: bool = False) -> str:
        return ""

    async def send_proactive_outreach(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("pursue must not send a group message")


def test_parse_decision_pursue_requires_known_thread() -> None:
    raw = json.dumps({"action": "pursue", "thread_id": "thr-1", "reason": "想继续看"})
    got = parse_decision(raw, allowed_group_ids={}, intent_ids=set(), thread_ids={"thr-1"})
    assert got is not None and got["action"] == "pursue" and got["thread_id"] == "thr-1"
    assert parse_decision(raw, allowed_group_ids={}, intent_ids=set(), thread_ids={"other"}) is None
    assert parse_decision(json.dumps({"action": "pursue", "thread_id": ""}), allowed_group_ids={},
                          intent_ids=set(), thread_ids={"thr-1"}) is None


def test_cycle_pursue_advances_thread_and_asks_horizons_to_read(tmp_path: Any) -> None:
    async def run() -> None:
        store = CoreSessionStore(tmp_path / "pursue.db")
        store.init()
        now = 80_000.0
        store.upsert_session("qq:group:1", group_id="1", persona_id="anan", vibe_mode="chill_fade",
                             cooldown_until=0.0, last_activity=now - 3600.0, turn_count=5, reply_count=2, state={})
        sched = _Sched(store)
        svc = AutonomyService(sched, handle=None)
        thread = {"thread_id": "thr-1", "title": "弄懂潮汐", "kind": "reading", "status": "active",
                  "next_read": {"candidate_id": "cand-1", "title": "潮汐的节律"},
                  "progress": {"entries": [{"stage": "reading:full_text", "note": "读到潮汐那章"}]}, "heat": 1.0, "note": ""}
        calls: list[tuple[str, str, dict]] = []

        async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((method, path, kwargs.get("body") or {}))
            if path.endswith("/world/autonomy/state"):
                return {"ok": True, "data": {
                    "autonomy": {"boredom": 70.0, "social_drive": 50.0, "curiosity": 70.0, "focus": 40.0},
                    "clock": {"state": "awake", "activity_code": "resting", "quiet_now": False,
                              "timezone": "UTC", "energy": 70.0, "activity_label": "发呆", "mood": "平静"},
                }}
            if path.endswith("/world/autonomy/intents"):
                return {"ok": True, "data": {"items": []}}
            if path == WORLD_THREADS_PATH and method == "GET":
                return {"ok": True, "data": {"items": [thread]}}
            if path == WORLD_THREADS_PATH:
                return {"ok": True, "data": {"thread": thread}}
            if path == WORLD_HORIZONS_NOTES_PATH:
                return {"ok": True, "data": {"status": "ok", "note": {
                    "review_state": "approved", "note_id": "note-1", "digest": "潮汐的节律", "candidate_id": "cand-1",
                    "persona_id": "anan",
                }}}
            if "memory/autonomy/candidates" in path:
                return {"items": []}
            return {"ok": True, "data": {}}

        async def fake_llm(**kwargs: Any) -> str:
            return json.dumps({"action": "pursue", "thread_id": "thr-1", "reason": "想继续看看"}, ensure_ascii=False)

        svc._call = fake_call  # type: ignore[method-assign]
        svc._call_llm = fake_llm  # type: ignore[method-assign]
        await svc.step(force=True, only_persona="anan", now=now)

        cycles = svc.repo.list_cycles("anan")["items"]
        assert len(cycles) == 1 and cycles[0]["action"] == "pursue"
        assert cycles[0]["decision"]["thread_id"] == "thr-1"
        thread_posts = [c for c in calls if c[1] == WORLD_THREADS_PATH and c[0] == "POST"]
        assert thread_posts and thread_posts[0][2]["action"] == "advance"
        assert thread_posts[0][2]["stage"] == "pursue"
        assert any(c[1] == WORLD_HORIZONS_NOTES_PATH and c[2].get("action") == "read_now" for c in calls)

        assert thread_posts[0][2]["evidence_ref"] == "note-1"
        assert thread_posts[0][2]["note"] == "潮汐的节律"
        read = next(c[2] for c in calls if c[1] == WORLD_HORIZONS_NOTES_PATH)
        assert read["candidate_id"] == "cand-1" and read["force"] is False

        # Shadow mode records the candidate but must not advance the thread or trigger a read.
        before_thread_posts = len(thread_posts)
        before_reads = len([c for c in calls if c[1] == WORLD_HORIZONS_NOTES_PATH])
        sched.runtime_tuning["autonomy_mode"] = "shadow"
        await svc.step(force=True, only_persona="anan", now=now + 1.0)
        latest = svc.repo.list_cycles("anan")["items"][0]
        assert latest["action"] == "pursue" and latest["reason"] == "shadow_candidate"
        assert len([c for c in calls if c[1] == WORLD_THREADS_PATH and c[0] == "POST"]) == before_thread_posts
        assert len([c for c in calls if c[1] == WORLD_HORIZONS_NOTES_PATH]) == before_reads

    asyncio.run(run())
