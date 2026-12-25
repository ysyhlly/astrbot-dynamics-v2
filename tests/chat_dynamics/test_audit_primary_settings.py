"""Regression coverage for rolling metrics, atomic admin writes and pending slot imports."""

from __future__ import annotations

import asyncio
import datetime
import time
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services.console_ops import build_group_matrix, load_full_core_config
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore, TokenUsageStore

GROUP = "qq:GroupMessage:123"
PRIVATE = "qq:FriendMessage:321"
SLOT = "chat.decider"
IMPORT = "/api/dynamics/core/config/import"


@contextmanager
def host_at(path):
    h = DynamicsHub()
    handle = h.register_extension("chat_dynamics", "2.5.1", official=True)
    store = CoreSessionStore(path)
    store.init()
    sc = CoreDialogueScheduler(
        handle=handle, store=store,
        config=CoreConfig(enable=True, private_chat_enabled=True, takeover_all=True, shadow_mode=True),
    )
    host = CoreWebHost(handle=handle, scheduler=sc, store=store)
    try:
        yield host
    finally:
        asyncio.run(sc.close())
        handle.dispose()
        store.close()


def post(host, path, body):
    return asyncio.run(host.dispatch_http("POST", path, body=body))


def unstable(*args, **kwargs):
    raise OSError("simulated unavailable storage")


@pytest.mark.parametrize(("key", "count", "step"), [("24h", 24, 3600), ("7d", 7, 86400), ("30d", 30, 86400)])
@pytest.mark.parametrize("minute", [0, 37])
def test_b01_partial_rolling_windows_sum_and_filter(tmp_path, key, count, step, minute):
    store = TokenUsageStore(tmp_path / "usage.db")
    try:
        now = datetime.datetime.now().replace(minute=minute, second=0, microsecond=0).timestamp()
        begin = now - count * step
        for idx, at in enumerate([begin - 0.01, begin, begin + 1, begin + step, now - 1, now, now + 1]):
            store.record(dict(created_at=at, plugin_id="a", umo=GROUP, prompt_tokens=1, completion_tokens=idx))
        store.record(dict(created_at=now, plugin_id="other", umo=GROUP, total_tokens=50))
        store.record(dict(created_at=now, plugin_id="a", umo=PRIVATE, total_tokens=60))
        data = store.query_stats(range_key=key, now=now, plugin_id="a", umo=GROUP)
        bars = data["series"]
        assert len(bars) == len({row["bucket"] for row in bars}) == count
        assert [row["calls"] for row in (bars[0], bars[1], bars[-1])] == [2, 1, 2]
        assert sum(row["calls"] for row in bars) == data["summary"]["total_calls"] == 5
        for col in ("total_tokens", "prompt_tokens", "completion_tokens"):
            assert sum(row[col] for row in bars) == data["summary"][col]
        assert data["summary"]["total_tokens"] == 20
        assert store.query_stats(range_key=key, now=now, plugin_id="missing")["summary"]["total_calls"] == 0
    finally:
        store.close()


def test_b02_distinct_identifiers_and_all_retained_days(tmp_path):
    store = TokenUsageStore(tmp_path / "usage.db")
    try:
        start, prefix = time.time() - 36 * 86400, "provider" * 58
        for provider, model in (("a", "a"), ("a", "b"), ("b", "b")):
            store.record(dict(created_at=start, provider_id=prefix + provider, model=prefix + model, total_tokens=50))
        data = store.query_stats(range_key="all")
        assert len(data["by_model"]) == 3
        assert all(len(r["provider_id"]) == len(prefix) + 1 for r in data["by_model"])
        assert sum(r["total_tokens"] for r in data["series"]) == data["summary"]["total_tokens"] == 150
    finally:
        store.close()


def test_b04_matrix_uses_group_only_counts_while_retaining_private_sessions(tmp_path):
    with host_at(tmp_path / "core.db") as host:
        sc = host.scheduler
        priv = sc._get_or_create_session(PRIVATE, group_id="", is_private=True)
        priv.cooldown_until = time.time() + 900
        assert build_group_matrix(sc)["summary"]["total_groups"] == 0
        group = sc._get_or_create_session(GROUP, group_id="123")
        m = build_group_matrix(sc)
        assert m["total"] == 2 and len(m["items"]) == 2
        assert m["summary"] == dict(total_groups=1, enabled_groups=1, active_sessions=2, cooling_groups=0)
        group.cooldown_until = time.time() + 100
        assert build_group_matrix(sc)["summary"]["cooling_groups"] == 1


@pytest.mark.parametrize("profiles", [
    {GROUP: "bad"}, {GROUP: {}}, {GROUP: None}, {" ": {"shadow_mode": True}}, {GROUP: {"shadow_mode": "no idea"}},
    {"a": {"shadow_mode": False}, " a ": {"shadow_mode": True}}, {GROUP: {"bogus": 5}},
    {GROUP: {"debounce_seconds": False}}, {GROUP: {"shadow_mode": None}}, None,
])
def test_b06_invalid_profile_rejects_entire_import(tmp_path, profiles):
    with host_at(tmp_path / "core.db") as host:
        assert post(host, IMPORT, {"group_profiles": {GROUP: {"shadow_mode": True}}})[0] == 200
        before = host.get_config_export()
        code, _ = post(host, IMPORT, {"config": {"shadow_mode": False}, "group_profiles": profiles,
                                      "slot_selections": {SLOT: "new"}})
        assert code == 400
        after = host.get_config_export()
        assert all(before[k] == after[k] for k in ("config", "group_profiles", "slot_selections"))
        assert host.scheduler.is_shadow_mode_for("123", umo=GROUP)


@pytest.mark.parametrize("failure", ["save_slot_selection", "record_audit"])
def test_b07_slot_write_rolls_back_health_active_and_desired(tmp_path, failure):
    db = tmp_path / "core.db"
    with host_at(db) as host:
        slots = host.hub.slots
        slots.register(SLOT, "old", "third", lambda: "old")
        slots.register(SLOT, "new", "third", lambda: "new")
        assert post(host, "/api/dynamics/slots", {"slot_id": SLOT, "active": "old"})[0] == 200
        for _ in range(3):
            slots.record_failure(SLOT, "new", "unit-test failure")
        assert slots.is_circuit_open(SLOT, "new")
        with patch.object(host.store, failure, side_effect=unstable):
            assert post(host, "/api/dynamics/slots", {"slot_id": SLOT, "active": "new"})[0] == 500
        assert slots.get_active(SLOT) == host.store.load_slot_selections()[SLOT] == "old"
        assert slots.is_circuit_open(SLOT, "new")
        slots.remove_plugin("third")
        slots.register(SLOT, "new", "third", lambda: None)
        assert slots.get_active(SLOT) == "builtin"
        slots.register(SLOT, "old", "third", lambda: None)
        assert slots.get_active(SLOT) == "old"
    with host_at(db) as host:
        host.hub.slots.register(SLOT, "old", "third", lambda: None)
        assert host.hub.slots.get_active(SLOT) == "old"


@pytest.mark.parametrize("failure", ["set_kv", "save_config_override", "save_slot_selection", "record_audit", "activate"])
def test_b08_failures_across_import_save_and_reload(tmp_path, failure):
    db = tmp_path / "core.db"
    with host_at(db) as host:
        sc, slots = host.scheduler, host.hub.slots
        before = load_full_core_config(sc)
        assert sc.get_group_profiles() == {}
        payload = {"config": {"shadow_mode": False, "max_concurrent_agents": 5, "debounce_seconds": 3.5,
                               "reply_prompt": "unit test"}, "group_profiles": {GROUP: {"presence_knob": "ghost"}},
                   "slot_selections": {SLOT: "old"}}
        slots.register(SLOT, "old", "third", lambda: None)
        if failure == "activate":
            from chat_dynamics.services import console_ops
            original = console_ops._sync_runtime_tuning

            def apply_then_fail(scheduler, cfg):
                original(scheduler, cfg)
                if cfg.get("reply_prompt") == "unit test":
                    unstable()

            simulate = patch.object(console_ops, "_sync_runtime_tuning", side_effect=apply_then_fail)
        else:
            simulate = patch.object(host.store, failure, side_effect=unstable)
        with simulate:
            assert post(host, IMPORT, payload)[0] == 500
        assert sc.config.shadow_mode and sc.budget.capacity == before["max_concurrent_agents"]
        assert sc.debounce.base_cooldown == before["debounce_seconds"]
        assert load_full_core_config(sc) == before
        assert not sc.get_group_profiles() and not host.store.load_slot_selections()
        assert not host.store.get_kv("full_config") and slots.get_active(SLOT) == "builtin"
    with host_at(db) as host:
        assert load_full_core_config(host.scheduler) == before
        assert post(host, IMPORT, payload)[0] == 200
        assert host.scheduler.budget.capacity == 5
        assert host.scheduler.debounce.base_cooldown == 3.5
        assert not host.scheduler.config.shadow_mode
        assert load_full_core_config(host.scheduler)["reply_prompt"] == "unit test"


@pytest.mark.parametrize("route", ["/api/dynamics/core/config", "/api/dynamics/core/config/reset"])
def test_b08_simple_save_or_reset_never_leaves_partial_values(tmp_path, route):
    with host_at(tmp_path / "core.db") as host:
        sc = host.scheduler
        before = load_full_core_config(sc)
        with patch.object(host.store, "save_config_override", side_effect=unstable):
            assert post(host, route, {"config": {"shadow_mode": False}, "include_profiles": True})[0] == 500
        assert load_full_core_config(sc) == before and not host.store.get_kv("full_config")


def test_r12_deferred_selection_stops_old_provider_and_late_registration_works(tmp_path):
    with host_at(tmp_path / "core.db") as host:
        slots = host.hub.slots
        slots.register(SLOT, "old", "third", lambda: "old")
        slots.set_active(SLOT, "old")
        multi = "world.horizon_source"
        slots.register(multi, "first", "third", lambda: "first")
        payload = {"slot_selections": {SLOT: "new", multi: ["first", "late"]}}
        code, res = post(host, IMPORT, payload)
        assert code == 200
        assert res["pending_slots"] == {SLOT: ["new"], multi: ["late"]}
        assert res["slot_selections"] == payload["slot_selections"]
        assert slots.get_active(SLOT) == "builtin"
        assert slots.get_active(multi) == ["first"]
        slots.register(SLOT, "new", "third", lambda: "new")
        slots.register(multi, "late", "third", lambda: "late")
        assert slots.slot_snapshot(SLOT)["pending"] == []
        assert asyncio.run(slots.invoke(SLOT)) == "new"
        assert slots.get_active(multi) == ["first", "late"]
        assert slots.slot_snapshot(multi)["pending"] == []


def test_b06_explicit_null_is_not_an_omission_and_empty_selections_are_non_destructive(tmp_path):
    with host_at(tmp_path / "core.db") as host:
        slots = host.hub.slots
        slots.register(SLOT, "old", "third", lambda: "old")
        base = {SLOT: "old"}
        assert post(host, IMPORT, {"slot_selections": base, "group_profiles": {GROUP: {"shadow_mode": True}}})[0] == 200
        before = host.get_config_export()
        for invalid in ({"config": None, "group_profiles": {}},
                        {"config": {}, "slot_selections": None},
                        {"config": {}, "slot_selections": {"world.horizon_source": ["ok", " "]}}):
            assert post(host, IMPORT, invalid)[0] == 400
            assert host.get_config_export()["group_profiles"] == before["group_profiles"]
        assert post(host, IMPORT, {"slot_selections": {}})[0] == 200
        assert host.store.load_slot_selections() == base
        assert slots.get_active(SLOT) == "old"
