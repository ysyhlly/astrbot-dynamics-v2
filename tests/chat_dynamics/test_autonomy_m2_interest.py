"""M2 interest-migration tests: repeated group topics -> World staged interests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from chat_dynamics.services import autonomy_interest


class _Sched:
    def __init__(self) -> None:
        self._sessions = {}


def _topic(label: str, count: int, updated: float) -> SimpleNamespace:
    return SimpleNamespace(label=label, message_ids=[f"m{i}" for i in range(count)], updated_at=updated)


def test_active_group_topics_requires_repetition_and_recency() -> None:
    sched = _Sched()
    sched._sessions["qq:group:1"] = SimpleNamespace(dag=SimpleNamespace(topics={
        "a": _topic("那本讲海边的书", 4, 9800.0),
        "b": _topic("只出现一次", 1, 9800.0),
        "c": _topic("陈旧话题", 5, 1000.0),
    }))
    topics = autonomy_interest.active_group_topics(sched, "qq:group:1", now=10_000.0)
    assert [t["label"] for t in topics] == ["那本讲海边的书"]


def test_interest_migration_reinforces_once_and_updates_curiosity() -> None:
    async def run() -> None:
        sched = _Sched()
        topic = _topic("海边的书", 4, 9_800.0)
        sched._sessions["qq:group:1"] = SimpleNamespace(dag=SimpleNamespace(topics={"a": topic}))
        calls: list[tuple[str, str, dict]] = []
        adjustments: list[dict] = []

        async def fake_call(method: str, path: str, **kwargs):
            calls.append((method, path, kwargs.get("body") or {}))
            return {"ok": True, "data": {}}

        async def fake_adjust(pid: str, deltas: dict, now: float) -> None:
            adjustments.append({"pid": pid, "deltas": deltas, "now": now})

        svc = SimpleNamespace(scheduler=sched, _call=fake_call, _adjust_state=fake_adjust, _interest_seen={})
        got = await autonomy_interest.migrate_group_interests(svc, "anan", [{"umo": "qq:group:1"}], now=10_000.0)
        assert got == 1
        assert len(calls) == 1 and calls[0][1].endswith("/horizons/interests")
        assert calls[0][2]["topic"] == "海边的书" and calls[0][2]["persona_id"] == "anan"
        assert adjustments and adjustments[0]["deltas"].get("curiosity", 0) > 0

        assert await autonomy_interest.migrate_group_interests(svc, "anan", [{"umo": "qq:group:1"}], now=10_000.0) == 0
        assert len(calls) == 1

        topic.updated_at = 10_500.0
        assert await autonomy_interest.migrate_group_interests(svc, "anan", [{"umo": "qq:group:1"}], now=10_600.0) == 1
        assert len(calls) == 2

    asyncio.run(run())
