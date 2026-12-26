"""Autonomy settings are shared between the two admin panels."""

import asyncio
from types import SimpleNamespace

import pytest

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub
from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
from chat_dynamics.store import CoreSessionStore


class HostConfig(dict):
    calls = 0

    def save_config(self, patch=None):
        self.calls += 1
        self.update(patch or {})
        self.saved = self.copy()


def test_host_migration_both_directions_and_restart(tmp_path):
    reset_hub()
    host = HostConfig(autonomy_mode="off", autonomy_growth_writes_only=False, autonomy_life_enabled=False,
                      autonomy_provider_id="native", creator_accounts=["qq01:12345678"], media_input_mode="off")
    store = CoreSessionStore(tmp_path / "chat_dynamics.db")
    store.init()
    store.set_kv("full_config", {"_diff_version": 2, "autonomy_mode": "live", "autonomy_life_enabled": True,
                                 "autonomy_provider_id": "different", "max_fragments": 8})
    store.close()
    plugin = ChatDynamicsPlugin(SimpleNamespace(), host, data_dir=tmp_path)
    try:
        scheduler = plugin.scheduler
        assert host.saved["autonomy_mode"] == "live" and host.saved["autonomy_life_enabled"]
        assert host.saved["autonomy_provider_id"] == "native"
        assert scheduler.store.get_kv("full_config") == {
            "_diff_version": 2, "autonomy_provider_id": "different", "max_fragments": 8,
        }
        save_full_core_config(scheduler, {"autonomy_growth_writes_only": True})
        assert host.saved["autonomy_growth_writes_only"] and scheduler.runtime_tuning["autonomy_growth_writes_only"]
        assert "autonomy_growth_writes_only" not in scheduler.store.get_kv("full_config")
        save_full_core_config(scheduler, {"max_fragments": 6})
        assert host.calls == 2 and host.saved["creator_accounts"] == ["qq01:12345678"]
    finally:
        asyncio.run(plugin.terminate())

    host.save_config({"autonomy_mode": "shadow", "autonomy_life_enabled": False})
    plugin = ChatDynamicsPlugin(SimpleNamespace(), host, data_dir=tmp_path)
    try:
        assert plugin.scheduler.runtime_tuning["autonomy_mode"] == "shadow"
        assert not load_full_core_config(plugin.scheduler)["autonomy_life_enabled"]
        assert host.calls == 3
    finally:
        asyncio.run(plugin.terminate())


def test_failed_commit_restores_autonomy(tmp_path):
    reset_hub()
    host = HostConfig(autonomy_mode="off", autonomy_life_enabled=False)
    plugin = ChatDynamicsPlugin(SimpleNamespace(), host, data_dir=tmp_path)

    def failed_audit():
        raise RuntimeError("audit failure")

    try:
        scheduler = plugin.scheduler
        before = scheduler.store.get_kv("full_config", {})
        with pytest.raises(RuntimeError, match="audit failure"):
            save_full_core_config(scheduler, {"autonomy_mode": "live"}, audit=failed_audit)
        assert scheduler.store.get_kv("full_config", {}) == before
        assert host.saved["autonomy_mode"] == scheduler.autonomy_base["autonomy_mode"] == "off"
        assert scheduler.runtime_tuning["autonomy_mode"] == "off"
    finally:
        asyncio.run(plugin.terminate())
