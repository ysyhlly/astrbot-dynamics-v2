"""M1 autonomy tests: state settlement, intent ledger, strict parsing, shadow/live cycles."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from chat_dynamics.services import autonomy_postscript as postscript
from chat_dynamics.services.autonomy_decision import parse_decision
from chat_dynamics.services.autonomy_gate import candidate_groups, intent_allows_group, local_day
from chat_dynamics.services.autonomy_service import AutonomyService
from chat_dynamics.store import CoreSessionStore
from chat_dynamics.store.autonomy_store import AutonomyRepository
from dynamics_world.services.autonomy_state import apply_deltas, default_state, in_quiet_hours, settle_state
from dynamics_world.services.intent_manager import IntentManager
from dynamics_world.store import WorldSQLiteStore


def _intent(**over: Any) -> dict[str, Any]:
    base = {
        "intent_id": "intent-1", "topic": "那本书", "draft_text": "那本书里的说法挺有意思",
        "kind": "discussion", "source": "reading", "source_ref": "note-1", "audience_scope": "group:1",
        "target_umos": ["qq:group:1"], "target_umo": "qq:group:1", "heat": 0.6, "status": "pending",
        "next_consider_after": 0.0, "created_at": 1000.0,
    }
    base.update(over)
    return base


class _FakeConfig:
    decision_provider = ""
    reply_provider = ""

    def is_scope_enabled(self, group_id: str, *, is_private: bool = False) -> bool:
        return bool(group_id)


class _FakeScheduler:
    def __init__(self, store: CoreSessionStore, tuning: dict[str, Any]) -> None:
        self.store = store
        self.runtime_tuning = tuning
        self.config = _FakeConfig()
        self._sessions: dict[str, Any] = {}
        self._outreach_timestamps: dict[str, list[float]] = {}
        self.sent: list[dict[str, Any]] = []

    def is_shadow_mode_for(self, gid: str) -> bool:
        return False

    def resolve_reply_provider_id(self, *, is_private: bool = False) -> str:
        return ""

    async def send_proactive_outreach(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"sent": True, "reason": kwargs.get("reason")}


def _seed_session(store: CoreSessionStore, *, umo: str = "qq:group:1", gid: str = "1", now: float = 10_000.0) -> None:
    store.upsert_session(
        umo, group_id=gid, persona_id="anan", vibe_mode="chill_fade", cooldown_until=0.0,
        last_activity=now - 3600.0, turn_count=4, reply_count=2, state={},
    )


def test_world_autonomy_state_is_bounded_and_sleep_calms_drives() -> None:
    start = default_state(1_000.0)
    awake = settle_state(start, clock={"state": "awake", "activity_code": "resting", "quiet_now": False, "energy": 80.0}, now=1_000.0 + 3600.0)
    assert awake["boredom"] > start["boredom"] and awake["social_drive"] > start["social_drive"]
    assert all(0.0 <= awake[k] <= 100.0 for k in ("boredom", "social_drive", "curiosity", "focus"))
    slept = settle_state(start, clock={"state": "sleep", "activity_code": "sleeping", "quiet_now": True, "energy": 80.0}, now=1_000.0 + 3600.0)
    assert slept["social_drive"] < start["social_drive"] and slept["boredom"] < start["boredom"]
    assert apply_deltas(awake, {"boredom": 500.0}, now=2_000.0)["boredom"] == 100.0
    assert in_quiet_hours("00:00-08:00", "UTC", 1_767_327_600.0) is True  # 2026-01-01 03:00 UTC
    assert in_quiet_hours("00:00-08:00", "UTC", 1_767_327_600.0 + 12 * 3600.0) is False


def test_intent_manager_lifecycle_dedupe_and_expiry(tmp_path: Any) -> None:
    store = WorldSQLiteStore(tmp_path / "world.db")
    store.init()
    mgr = IntentManager(store)
    now = 10_000.0
    made = mgr.create("anan", topic="话题", draft_text="种子", source="reading", audience_scope="group:1", target_umos=["qq:group:1"], dedupe_key="same", ttl_seconds=7200.0, now=now)
    again = mgr.create("anan", topic="话题2", draft_text="别的", source="reading", audience_scope="group:1", dedupe_key="same", now=now)
    assert made["intent_id"] == again["intent_id"]
    assert mgr.claim(made["intent_id"], "cyc-1", now=now)["status"] == "claimed"
    assert mgr.claim(made["intent_id"], "cyc-2", now=now) is None
    assert mgr.mark_sent(made["intent_id"], "qq:group:1", now=now)["status"] == "sent"
    other = mgr.create("anan", topic="延迟", draft_text="稍后说", audience_scope="group:1", now=now)
    deferred = mgr.defer(other["intent_id"], now + 600.0, now=now)
    assert deferred["status"] == "deferred"
    assert mgr.claim(other["intent_id"], "cyc-3", now=now) is None
    assert mgr.claim(other["intent_id"], "cyc-4", now=now + 601.0) is not None
    expiring = mgr.create("anan", topic="过期", draft_text="过期种子", expires_at=now - 1.0, now=now)
    assert all(it["intent_id"] != expiring["intent_id"] for it in mgr.list("anan", now=now))
    assert mgr.expire_due("anan", now=now) >= 1
    assert mgr.get(expiring["intent_id"])["status"] == "expired"
    dropped = mgr.drop(other["intent_id"], "算了", now=now + 700.0)
    assert dropped["status"] == "dropped" and dropped["drop_reason"] == "算了"


def test_intent_privacy_filter_and_decision_parser() -> None:
    assert intent_allows_group({"audience_scope": "free"}, umo="qq:group:2", group_id="2") is True
    assert intent_allows_group({"audience_scope": "group:1"}, umo="qq:group:2", group_id="2") is False
    assert intent_allows_group({"audience_scope": "umo:qq:group:1"}, umo="qq:group:1", group_id="1") is True
    assert intent_allows_group({"audience_scope": "", "target_umo": "qq:group:1"}, umo="qq:group:2", group_id="2") is False
    allowed = {"1": "qq:group:1"}
    assert parse_decision("not-json", allowed_group_ids=allowed, intent_ids=set()) is None
    assert parse_decision(json.dumps({"action": "speak", "group_id": "1", "intent_id": "nope"}), allowed_group_ids=allowed, intent_ids=set()) is None
    assert parse_decision(json.dumps({"action": "speak", "group_id": "1", "new_thought": "今天好安静"}), allowed_group_ids=allowed, intent_ids=set()) is not None
    as_umo = parse_decision(json.dumps({"action": "observe", "group_id": "qq:group:1"}), allowed_group_ids=allowed, intent_ids=set())
    assert as_umo is not None and as_umo["group_id"] == "1"


def test_candidate_gate_respects_quota_and_allowlist(tmp_path: Any) -> None:
    store = CoreSessionStore(tmp_path / "core.db")
    store.init()
    _seed_session(store, now=20_000.0)
    sched = _FakeScheduler(store, {"autonomy_mode": "shadow"})
    repo = AutonomyRepository(store)
    now = 20_000.0
    clock = {"state": "awake", "activity_code": "resting", "quiet_now": False, "state_timezone": "UTC", "timezone": "UTC"}
    groups = candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock)
    assert [g["group_id"] for g in groups] == ["1"]
    day = local_day("UTC", now)
    repo.bump_quota("qq:group:1", day, sent=3, now=now)
    assert candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock) == []
    sched.runtime_tuning["autonomy_daily_limit_per_group"] = 5
    assert [g["group_id"] for g in candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock)] == ["1"]
    sched.runtime_tuning["autonomy_daily_limit_per_group"] = 3
    repo.bump_quota("qq:group:1", day, sent=-3, now=now)
    assert candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock)
    sched.runtime_tuning["autonomy_groups"] = ["other"]
    assert candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock) == []
    sched.runtime_tuning["autonomy_groups"] = []
    assert candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock={**clock, "quiet_now": True}) == []


async def _run_shadow_scenario(tmp_path: Any, mode: str) -> tuple[_FakeScheduler, AutonomyService, list[str]]:
    store = CoreSessionStore(tmp_path / f"{mode}.db")
    store.init()
    now = 30_000.0
    _seed_session(store, now=now)
    tuning = {"autonomy_mode": mode, "autonomy_shadow_generate_text": True, "autonomy_allow_low_info": True}
    sched = _FakeScheduler(store, tuning)
    svc = AutonomyService(sched, handle=None)

    intent = _intent()

    async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
        if path.endswith("/world/autonomy/state"):
            if method == "GET":
                return {"ok": True, "data": {
                    "autonomy": {"boredom": 60.0, "social_drive": 65.0, "curiosity": 40.0, "focus": 40.0},
                    "clock": {"state": "awake", "activity_code": "resting", "quiet_now": False, "timezone": "UTC",
                              "activity_label": "发呆", "mood": "平静", "energy": 70.0, "location": "小屋"},
                }}
            return {"ok": True, "data": {}}
        if path.endswith("/world/autonomy/intents"):
            if method == "GET":
                return {"ok": True, "data": {"items": [intent]}}
            body = kwargs.get("body") or {}
            if body.get("action") == "claim":
                return {"ok": True, "data": {"intent": intent}}
            return {"ok": True, "data": {}}
        if "autonomy/candidates" in path:
            return {"items": []}
        return None

    async def fake_llm(**kwargs: Any) -> str:
        calls.append("llm")
        if "自主行动层" in str(kwargs.get("system", "")):
            return json.dumps({"action": "speak", "group_id": "1", "intent_id": "intent-1",
                               "new_thought": "", "reason": "想起那本书"}, ensure_ascii=False)
        return "突然想起那本书里的一句话，还挺有意思"

    calls: list[str] = []
    svc._call = fake_call  # type: ignore[method-assign]
    svc._call_llm = fake_llm  # type: ignore[method-assign]
    await svc.step(force=True, only_persona="anan", now=now)
    return sched, svc, calls


def test_shadow_cycle_generates_candidate_but_never_sends(tmp_path: Any) -> None:
    sched, svc, calls = asyncio.run(_run_shadow_scenario(tmp_path, "shadow"))
    cycles = svc.repo.list_cycles("anan").get("items", [])
    assert len(cycles) == 1
    cyc = cycles[0]
    assert cyc["action"] == "speak" and cyc["reason"] == "shadow_candidate"
    assert cyc["draft_text"] == "突然想起那本书里的一句话，还挺有意思"
    assert sched.sent == []
    assert len(calls) == 2


def test_live_cycle_sends_through_core_outreach_and_records_outcome(tmp_path: Any) -> None:
    sched, svc, calls = asyncio.run(_run_shadow_scenario(tmp_path, "live"))
    assert len(sched.sent) == 1
    sent = sched.sent[0]
    assert sent["umo"] == "qq:group:1" and sent["text"].startswith("突然想起")
    assert sent["metadata"]["autonomy_intent_id"] == "intent-1"
    cyc = svc.repo.list_cycles("anan").get("items", [])[0]
    assert cyc["action"] == "speak"
    assert len(svc.repo.due_outcomes(1e12)) == 1
    # Silence is unknown for learning, but still counts against the daily safety streak.
    adjust = AsyncMock()
    svc._adjust_state = adjust  # type: ignore[method-assign]
    sent_at = float(cyc["created_at"])
    now = sent_at + 1801
    asyncio.run(svc._resolve_due_outcomes(now))
    feedback = svc.repo.get_cycle(cyc["cycle_id"])["feedback"]
    assert feedback["outcome"] == "ignored" and feedback["signal"] == "no_activity"
    adjust.assert_not_awaited()
    umo, day = "qq:group:1", local_day("UTC", sent_at)
    q = svc.repo.quota(umo, day)
    assert q["ignore_streak"] == 1 and q["sent"] == q["attempts"] == 1 and q["last_attempt_at"] == sent_at
    sched.runtime_tuning.update(autonomy_min_gap_minutes=60, autonomy_ignore_streak_limit=2, autonomy_daily_limit_per_group=3)
    assert not candidate_groups(sched, svc.repo, "anan", tuning=sched.runtime_tuning, now=now, clock={"timezone": "UTC"})
    later = sent_at + 3700
    assert candidate_groups(sched, svc.repo, "anan", tuning=sched.runtime_tuning, now=later, clock={"timezone": "UTC"})
    svc.repo.bump_quota(umo, day, sent=1, attempts=1, now=later)
    svc.repo.add_outcome("again", umo, "next", later, later + 1800, detail={"day": day})
    asyncio.run(svc._resolve_due_outcomes(later + 3700))
    assert svc.repo.quota(umo, day)["ignore_streak"] == 2
    assert not candidate_groups(sched, svc.repo, "anan", tuning=sched.runtime_tuning, now=later + 3700, clock={"timezone": "UTC"})
    adjust.assert_not_awaited()


def test_mode_off_is_a_noop(tmp_path: Any) -> None:
    store = CoreSessionStore(tmp_path / "off.db")
    store.init()
    sched = _FakeScheduler(store, {"autonomy_mode": "off"})
    svc = AutonomyService(sched, handle=None)
    assert asyncio.run(svc.step(force=True, only_persona="anan"))["mode"] == "off"
    assert svc.repo.list_cycles("anan")["total"] == 0


def test_postscript_seed_detection() -> None:
    assert postscript.extract_postscript_seed("对了，我忘了说一件事。", {}) == "对了，我忘了说一件事。"
    assert postscript.extract_postscript_seed("我想了想……", {}) == "我想了想……"
    assert postscript.extract_postscript_seed("嗯嗯", {"followup_cue_id": 3}) == "嗯嗯"
    assert postscript.extract_postscript_seed("今天天气不错。", {}) == ""
    assert postscript.extract_postscript_seed("", {}) == ""


def test_postscript_shadow_candidate_and_skip_if_someone_replied(tmp_path: Any) -> None:
    async def run() -> None:
        store = CoreSessionStore(tmp_path / "postscript.db")
        store.init()
        now = 40_000.0
        _seed_session(store, now=now)
        sched = _FakeScheduler(store, {"autonomy_mode": "shadow", "autonomy_shadow_generate_text": True})
        svc = AutonomyService(sched, handle=None)

        async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
            if path.endswith("/world/autonomy/state"):
                return {"ok": True, "data": {
                    "autonomy": {"boredom": 40.0, "social_drive": 40.0, "curiosity": 30.0, "focus": 40.0},
                    "clock": {"state": "awake", "activity_code": "resting", "quiet_now": False, "timezone": "UTC",
                              "activity_label": "发呆", "mood": "平静", "energy": 70.0, "location": "小屋"},
                }}
            if path.endswith("/world/autonomy/intents"):
                body = kwargs.get("body") or {}
                if body.get("action") == "create":
                    return {"ok": True, "data": {"intent": {"intent_id": "post-1", "kind": "postscript", "source": "postscript",
                                                           "topic": "对了", "draft_text": "对了，明天有雨，我忘了说一件事。"}}}
                if body.get("action") == "claim":
                    return {"ok": True, "data": {"intent": {"intent_id": "post-1"}}}
                return {"ok": True, "data": {}}
            return None

        async def fake_llm(**kwargs: Any) -> str:
            return "还有，明天记得带伞。"

        svc._call = fake_call  # type: ignore[method-assign]
        svc._call_llm = fake_llm  # type: ignore[method-assign]
        event = SimpleNamespace(umo="qq:group:1", group_id="1", persona_id="anan",
                                reply_text="对了，明天有雨，我忘了说一件事。", timestamp=now, metadata={"bot_msg_id": "bot-1"})
        postscript.on_reply_sent(svc, event)
        assert "qq:group:1" in svc._postscripts
        svc._postscripts["qq:group:1"]["due_at"] = now
        assert await postscript.run_due(svc, now) == 1
        cycles = svc.repo.list_cycles("anan")["items"]
        assert len(cycles) == 1 and cycles[0]["trigger"] == "postscript"
        assert cycles[0]["action"] == "speak" and cycles[0]["reason"] == "postscript_shadow_candidate"
        assert cycles[0]["draft_text"] == "还有，明天记得带伞。"
        assert sched.sent == []

        # If someone spoke after the reply, the pending postscript is abandoned without LLM/text.
        postscript.on_reply_sent(svc, event)
        svc._postscripts["qq:group:1"]["due_at"] = now + 1.0
        store.upsert_session("qq:group:1", group_id="1", persona_id="anan", vibe_mode="chill_fade",
                             cooldown_until=0.0, last_activity=now + 10.0, turn_count=5, reply_count=2, state={})
        assert await postscript.run_due(svc, now + 1.0) == 0
        assert svc.repo.list_cycles("anan")["total"] == 1

    asyncio.run(run())
