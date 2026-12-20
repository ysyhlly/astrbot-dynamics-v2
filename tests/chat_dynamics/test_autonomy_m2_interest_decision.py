"""M2 follow-up: World Horizons staged interests feed autonomy curiosity and prompt."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from chat_dynamics.services.autonomy_decision import build_decision_prompt
from chat_dynamics.services.autonomy_service import WORLD_INTERESTS_PATH, AutonomyService
from chat_dynamics.store import CoreSessionStore


def test_decision_prompt_includes_staged_interests_and_marks_them_external() -> None:
    prompt = build_decision_prompt(
        state={"boredom": 10, "social_drive": 10, "curiosity": 30, "focus": 20},
        clock={"state": "awake", "quiet_now": False, "timezone": "UTC"},
        groups=[{"group_id": "1", "umo": "qq:group:1"}], intents=[],
        interests=[{"topic": "潮汐", "summary": "好奇月亮怎样牵动海水", "decayed_heat": 1.2}],
    )
    assert "群间见闻里留下的兴趣" in prompt
    assert "潮汐" in prompt and "好奇月亮怎样牵动海水" in prompt
    assert "不是你的亲身经历" in prompt


class _Cfg:
    decision_provider = ""
    reply_provider = ""

    def is_scope_enabled(self, gid: str, *, is_private: bool = False) -> bool:
        return True


class _Sched:
    def __init__(self, store: CoreSessionStore, tuning: dict[str, Any]) -> None:
        self.store = store
        self.runtime_tuning = tuning
        self.config = _Cfg()
        self._sessions: dict = {}
        self._outreach_timestamps: dict = {}

    def is_shadow_mode_for(self, gid: str) -> bool:
        return False

    def resolve_reply_provider_id(self, *, is_private: bool = False) -> str:
        return ""


def _run(tmp_path: Any, *, with_interest: bool) -> tuple[list[dict[str, Any]], list[str]]:
    async def run() -> tuple[list[dict[str, Any]], list[str]]:
        store = CoreSessionStore(tmp_path / ("interest" if with_interest else "nointerest") / "core.db")
        store.init()
        now = 95_000.0
        store.upsert_session("qq:group:1", group_id="1", persona_id="anan", vibe_mode="chill_fade",
                             cooldown_until=0.0, last_activity=now - 3600.0, turn_count=5, reply_count=2, state={})
        tuning = {"autonomy_mode": "shadow", "autonomy_allow_low_info": True, "autonomy_shadow_generate_text": True}
        sched = _Sched(store, tuning)
        svc = AutonomyService(sched, handle=None)
        prompts: list[str] = []
        interests = [{"topic": "潮汐", "summary": "好奇月亮怎样牵动海水", "decayed_heat": 1.2}] if with_interest else []

        async def fake_call(method: str, path: str, **kwargs: Any) -> Any:
            if path.endswith("/world/autonomy/state"):
                return {"ok": True, "data": {
                    "autonomy": {"boredom": 20.0, "social_drive": 20.0, "curiosity": 30.0, "focus": 40.0},
                    "clock": {"state": "awake", "activity_code": "resting", "quiet_now": False,
                              "timezone": "UTC", "energy": 70.0, "activity_label": "发呆", "mood": "平静"},
                }}
            if path.endswith("/world/autonomy/intents") or path.endswith("/world/autonomy/threads"):
                return {"ok": True, "data": {"items": []}}
            if path == WORLD_INTERESTS_PATH:
                return {"ok": True, "data": {"items": interests}}
            if "memory/autonomy/candidates" in path:
                return {"items": []}
            return {"ok": True, "data": {}}

        async def fake_llm(**kwargs: Any) -> str:
            prompts.append(str(kwargs.get("prompt") or ""))
            return json.dumps({"action": "stay", "reason": "先想想这个兴趣"}, ensure_ascii=False)

        svc._call = fake_call  # type: ignore[method-assign]
        svc._call_llm = fake_llm  # type: ignore[method-assign]
        await svc.step(force=True, only_persona="anan", now=now)
        return svc.repo.list_cycles("anan")["items"], prompts

    return asyncio.run(run())


def test_horizon_interest_enables_below_threshold_skill_decision(tmp_path: Any) -> None:
    cycles, prompts = _run(tmp_path, with_interest=False)
    assert cycles and cycles[0]["reason"] == "below_threshold"
    assert prompts == []

    cycles2, prompts2 = _run(tmp_path, with_interest=True)
    assert prompts2 and "群间见闻里留下的兴趣" in prompts2[0] and "潮汐" in prompts2[0]
    assert cycles2 and cycles2[0]["reason"] == "先想想这个兴趣"


def test_provider_selection_prefers_decision_llm_provider() -> None:
    from types import SimpleNamespace

    class Cfg:
        decision_provider = "BGE FP32"
        decision_llm_provider = "qwen-chat"
        reply_provider = ""

    svc = SimpleNamespace(tuning={"autonomy_provider_id": ""}, scheduler=SimpleNamespace(config=Cfg()))
    assert AutonomyService._provider_id(svc, speak=False) == "qwen-chat"
    svc.tuning["autonomy_provider_id"] = "explicit-chat"
    assert AutonomyService._provider_id(svc, speak=False) == "explicit-chat"
