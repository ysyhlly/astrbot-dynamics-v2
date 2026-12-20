#!/usr/bin/env python3
"""Synthetic M18 scheduling and foreground context measurements without a provider or transport.

Uses real core and extension services with temporary SQLite stores and the test fixtures.
The simulation assumes every admitted growth opportunity consumes one action. It reports
hours since the first group visit, never a prediction of when the bot will send a message.
"""

from __future__ import annotations

import asyncio
import json
import random
import statistics
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "packages"), str(ROOT / "tests/chat_dynamics")]
from test_agency import FOCUS, NEW, PID, TASTE, UMO, WRITE, Agency  # noqa: E402

from chat_dynamics.models import DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult  # noqa: E402
from chat_dynamics.services.agency_attention import choose  # noqa: E402
from chat_dynamics.services.autonomy_actions import action_budget_left  # noqa: E402
from chat_dynamics.services.decision_codec import build_decision_state  # noqa: E402
from chat_dynamics.services.growth_cycle import _next_scope  # noqa: E402


async def simulate(s: Agency) -> dict:
    rooms = {f"demo:GroupMessage:{101 + i}": str(101 + i) for i in range(11)}
    start = 1800000000
    s.sched.config.takeover_groups = list(rooms.values())
    s.sched.runtime_tuning.update(
        autonomy_groups=list(rooms.values()), autonomy_actions_daily_limit=3, autonomy_growth_interval_hours=4
    )
    for i, (u, gid) in enumerate(rooms.items()):
        s.seed(u, gid, start - 1000 - i)
    results = {}
    for scenario in ("base", "single", "competition"):
        cases = []
        for seed in range(20):
            rng = random.Random(seed)
            s.core.execute("delete from autonomy_cycles")
            # Equal date, pull and visit time are broken by thread ID. Give each seed
            # its own reproducible IDs and reuse them across the three matched cases.
            s.world.store.execute("DELETE FROM life_threads WHERE origin='self_goal'")
            s.sched.runtime_tuning["autonomy_agency_enabled"] = scenario != "base"
            ids = random.Random(10000 + seed)
            with patch(
                "dynamics_world.services.goal_book.uuid.uuid4",
                side_effect=lambda source=ids: UUID(int=source.getrandbits(128)),
            ):
                for i, u in enumerate(list(rooms)[:6]):
                    s.book.commit(
                        PID,
                        u,
                        {
                            **NEW,
                            "title": "待观察的场景" + str(i),
                            "operation": "create",
                            "attention": {**FOCUS, "pull": 0 if scenario == "single" and i else 3},
                            "after_hours": 12,
                            "refs": [],
                            "event_id": "fixture" + str(i),
                        },
                        now=start,
                    )
            t = start
            visits = []
            hourly = []
            res = []
            while t < start + 28 * 86400:
                hour = (t - start) / 3600
                if 8 <= (8 + hour) % 24 < 23:
                    lane = _next_scope(s.svc, PID, "live", t, rooms)
                    if lane is not None:
                        assert action_budget_left(s.svc, PID, t) > 0
                        pick = await choose(s.svc, PID, "live", t, rooms, lane)
                        assert lane or not pick["scope"]
                        if pick["priority"]:
                            assert not res or t - res[-1] > 86400
                            res.append(t)
                        key = "cyc_" + str(len(hourly))
                        scope = pick["scope"]
                        s.svc.repo.insert_cycle(
                            cycle_id=key,
                            persona_id=PID,
                            mode="live",
                            trigger="growth",
                            started_at=t,
                            state={
                                "sampled_umo": scope,
                                "priority": pick["priority"],
                                "focus": pick["focus"],
                                "focus_revision": pick.get("revision"),
                            },
                        )
                        s.svc.repo.finish_cycle(key, action="grow", umo=scope, reason="grow:consider", finished_at=t)
                        if scope:
                            visits.append((scope, hour))
                            s.world.store.execute(
                                "update autonomy_goals set revisit_at=?,revision=revision+1 where umo=?",
                                (t + 43200, scope),
                            )
                        hourly.append(hour)
                t += 60 * rng.uniform(20, 60)
            bygroup = {u: [(j, h) for j, (v, h) in enumerate(visits) if v == u] for u in rooms}
            assert all(bygroup.values())
            assert bygroup[next(iter(rooms))][0][1] == 0
            assert all(len(row) > 1 for row in bygroup.values())
            maxgap = max(
                max(
                    [row[0][0] + 1]
                    + [b[0] - a[0] for a, b in zip(row, row[1:], strict=False)]
                    + [len(visits) - row[-1][0]]
                )
                for row in bygroup.values()
            )
            cases.append(
                dict(
                    again=bygroup[next(iter(rooms))][1][1],
                    coverage=max(x[0][1] for x in bygroup.values()),
                    private=len(hourly) - len(visits),
                    maxgap=maxgap,
                    cycles=len(hourly),
                    priorities=len(res),
                )
            )
        summary = {k: round(statistics.median([c[k] for c in cases]), 2) for k in cases[0]}
        summary["early_revisits"] = sum(c["again"] < 48 for c in cases)
        summary["worst_gap"] = max(c["maxgap"] for c in cases)
        results[scenario] = summary
        assert max(c["maxgap"] for c in cases) <= 13
        if scenario == "single":
            assert summary["again"] < 48
    assert not s.prompts and not s.captured
    assert results["single"]["again"] < results["base"]["again"]
    assert results["base"]["private"] == results["single"]["private"] == results["competition"]["private"]
    return results


async def measure_middleware(s: Agency) -> dict:
    await s.drive({**NEW, "attention": FOCUS})
    await s.work(WRITE)
    await s.work(TASTE)
    await s.work({"operation": "open"})
    s.prompts.clear()
    results = {}
    for enabled in (False, True):
        s.sched.runtime_tuning["autonomy_agency_enabled"] = enabled
        rows = []
        seen = 0
        for i in range(126):
            msg = "明天新车站开工，有没有人来合照" if i % 2 else "谁知道衣服干了没"
            dc = DecisionInput(
                UMO,
                "101",
                "visitor",
                "甲",
                msg,
                "mid" + str(i),
                PID,
                GroupChatMode.CHILL_FADE,
                RoomTelemetrics(),
                RoutingResult(),
            )
            t = time.perf_counter()
            updated = await s.hub.bus.run_middleware("before_decision_context", dc, concurrent=True, timeout=0.5)
            elapsed = (time.perf_counter() - t) * 1000
            encoded = json.dumps(
                build_decision_state(updated)["persona_context"], ensure_ascii=False, separators=(",", ":")
            )
            hit = "agency" in encoded
            assert hit == bool(enabled and i % 2), str(encoded)[:200]
            if i >= 6:
                rows.append(elapsed)
                seen += hit
        results[str(enabled)] = {
            "n": len(rows),
            "median_ms": round(statistics.median(rows), 2),
            "p95_ms": round(sorted(rows)[113], 2),
            "hits": seen,
        }
    assert not s.prompts and not s.captured
    return results


async def main() -> None:
    report = {}
    for name, check in (("scheduler", simulate), ("before_decision", measure_middleware)):
        with TemporaryDirectory() as path:
            scene = Agency(Path(path))
            try:
                report[name] = await check(scene)
            finally:
                await scene.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
