"""M2 group-profile tests: outcome rates, hour rhythm, fatigue and candidate ranking."""

from __future__ import annotations

from datetime import datetime, timezone

from chat_dynamics.services.autonomy_gate import candidate_groups
from chat_dynamics.services.autonomy_group_profile import (
    is_fatigued,
    profile_for,
    profile_view,
    refresh_profile,
    score_group,
)
from chat_dynamics.store import CoreSessionStore
from chat_dynamics.store.autonomy_store import AutonomyRepository


class _Cfg:
    def is_scope_enabled(self, group_id: str, *, is_private: bool = False) -> bool:
        return bool(group_id)


class _Sched:
    def __init__(self, store: CoreSessionStore) -> None:
        self.store = store
        self.runtime_tuning: dict = {"autonomy_mode": "shadow"}
        self.config = _Cfg()
        self._sessions: dict = {}
        self._outreach_timestamps: dict = {}

    def is_shadow_mode_for(self, gid: str) -> bool:
        return False


def _seed(store: CoreSessionStore, umo: str, gid: str, *, now: float, idle: float = 3600.0) -> None:
    store.upsert_session(
        umo, group_id=gid, persona_id="anan", vibe_mode="chill_fade", cooldown_until=0.0,
        last_activity=now - idle, turn_count=8, reply_count=4, state={},
    )


def _decide(store: CoreSessionStore, umo: str, ts: float) -> None:
    store.record_decision(umo=umo, msg_id=f"m-{ts}", user_id="u", should_reply=False, action="ignore",
                          reason="test", backend="test", confidence=0.0, created_at=ts)


def _outcome(repo: AutonomyRepository, cid: str, umo: str, outcome: str, now: float, detail: dict | None = None) -> None:
    repo.add_outcome(cid, umo, f"intent-{cid}", now - 100.0, now - 1.0)
    assert repo.finish_outcome(cid, outcome, now=now - 1.0, detail=detail)


def test_group_profile_aggregates_outcomes_and_hour_histogram(tmp_path) -> None:
    store = CoreSessionStore(tmp_path / "profile.db")
    store.init()
    now = datetime(2026, 1, 1, 12, 30, tzinfo=timezone.utc).timestamp()
    umo = "qq:group:1"
    _seed(store, umo, "1", now=now)
    repo = AutonomyRepository(store)
    _outcome(repo, "c1", umo, "replied", now)
    _outcome(repo, "c2", umo, "replied", now)
    _outcome(repo, "c3", umo, "ignored", now)
    _decide(store, umo, now - 300.0)
    _decide(store, umo, now - 200.0)
    _decide(store, umo, now - 10 * 3600.0)

    profile = refresh_profile(_Sched(store), repo, umo, now=now, tz_name="UTC")
    assert profile["replied_14d"] == 2 and profile["ignored_14d"] == 1
    assert abs(profile["reply_rate"] - 2 / 3) < 1e-3
    assert profile["hour_hist"][12] == 2 and profile["hour_hist"][2] == 1
    assert profile["recent_15m"] == 2

    cached = profile_for(_Sched(store), repo, umo, now=now + 10.0, tz_name="UTC")
    assert cached["updated_at"] == profile["updated_at"]
    good = score_group(profile, now=now, tz_name="UTC")
    bad = score_group({**profile, "replied_14d": 0, "ignored_14d": 4, "reply_rate": 0.0}, now=now, tz_name="UTC")
    assert good > bad > 0.0


def test_silent_windows_are_neutral_and_do_not_mask_a_refusal(tmp_path) -> None:
    store = CoreSessionStore(tmp_path / "feedback.db")
    store.init()
    now, umo = 1_800_000_000.0, "qq:group:1"
    repo, sched = AutonomyRepository(store), _Sched(store)
    try:
        _seed(store, umo, "1", now=now)
        _outcome(repo, "legacy", umo, "replied", now, {"last_activity": now - 50})
        _outcome(repo, "quiet", umo, "ignored", now, {"signal": "no_activity"})
        repo.save_group_profile(umo, {"feedback_version": 2, "timezone": "UTC", "ignored_14d": 10}, now=now)
        quiet = profile_for(sched, repo, umo, now=now, tz_name="UTC")
        assert quiet["sent_14d"] == quiet["no_activity_14d"] == 1
        assert quiet["scored_14d"] == quiet["ignored_14d"] == quiet["replied_14d"] == 0
        assert quiet["last_outcome"] == "" and score_group(quiet, now=now) == 1.0
        _outcome(repo, "active", umo, "ignored", now - 5, {"signal": "no_direct_response"})
        weak = refresh_profile(sched, repo, umo, now=now)
        assert weak["ignored_14d"] == weak["no_direct_response_14d"] == weak["scored_14d"] == 1
        _outcome(repo, "stop", umo, "negative", now - 3, {"signal": "quoted_id"})
        stopped = refresh_profile(sched, repo, umo, now=now)
        assert stopped["last_outcome"] == "negative"
        assert score_group(stopped, now=now) < score_group(weak, now=now) < score_group(quiet, now=now)
        _outcome(repo, "real", umo, "replied", now - 7, {"signal": "quoted_text"})
        _outcome(repo, "old", umo, "ignored", now - 8)
        view = profile_view(refresh_profile(sched, repo, umo, now=now), now=now)
        assert view["sent_14d"] == 5 and view["scored_14d"] == 4 and view["reply_rate"] == 0.25
        assert view["no_activity_14d"] == view["no_direct_response_14d"] == view["negative_14d"] == 1
        assert view["ignored_14d"] == 2
        weak_history = {"ignored_14d": 3, "turn_count": 10}
        stops = {"negative_14d": 3, "turn_count": 10}
        assert score_group(stops, now=now) < score_group(weak_history, now=now) < 1
    finally:
        store.close()


def test_group_profile_fatigue_filters_candidate_and_ranking_prefers_responsive_group(tmp_path) -> None:
    store = CoreSessionStore(tmp_path / "rank.db")
    store.init()
    now = 1_800_000_000.0
    umo1, umo2 = "qq:group:1", "qq:group:2"
    _seed(store, umo1, "1", now=now, idle=3600.0)
    _seed(store, umo2, "2", now=now, idle=7200.0)
    repo = AutonomyRepository(store)
    for i in range(3):
        _outcome(repo, f"a{i}", umo1, "replied", now)
        _outcome(repo, f"b{i}", umo2, "ignored", now)
    _decide(store, umo1, now - 300.0)
    _decide(store, umo2, now - 300.0)
    sched = _Sched(store)
    clock = {"state": "awake", "quiet_now": False, "timezone": "UTC"}
    groups = candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock)
    assert [g["group_id"] for g in groups] == ["1", "2"]
    assert groups[0]["score"] > groups[1]["score"]
    assert groups[0]["autonomy_profile"]["reply_rate"] == 1.0

    for i in range(30):
        _decide(store, umo1, now - 10.0 - i * 2.0)
    live = profile_for(sched, repo, umo1, now=now, tz_name="UTC")
    assert live["recent_15m"] == 31 and is_fatigued(live)
    groups_after = candidate_groups(sched, repo, "anan", tuning=sched.runtime_tuning, now=now, clock=clock)
    assert [g["group_id"] for g in groups_after] == ["2"]
