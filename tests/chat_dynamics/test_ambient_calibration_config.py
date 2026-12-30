"""Exercise public-topic settings through the same grouped config API as the panel."""

import asyncio
from contextlib import contextmanager

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub
from chat_dynamics.services.console_ops import get_config_schema_manager
from chat_dynamics.store import CoreSessionStore

ENABLED = "calibrated_ambient_enabled"
SENSIBLE = "calibrated_ambient_sensible_floor"
LIVELY = "calibrated_ambient_lively_floor"
DEFAULTS = {ENABLED: True, SENSIBLE: 0.36, LIVELY: 0.23}


@contextmanager
def core_at(path):
    reset_hub()
    plugin = ChatDynamicsPlugin(object(), config={}, data_dir=path)
    try:
        yield plugin
    finally:
        asyncio.run(plugin.terminate())


def check_settings(plugin, expected):
    config = plugin.web_host.get_config()["config"]
    assert {key: config[key] for key in expected} == expected
    assert {key: getattr(plugin.scheduler.decider, key) for key in expected} == expected
    assert plugin.scheduler.room_budget.ambient_cooldown_seconds == 18


def test_calibration_is_advanced_and_normalizes_both_floors():
    manager = get_config_schema_manager()
    decision = next(group for group in manager.groups if group["id"] == "decision")
    advanced = {field["key"] for field in decision["items"] if field["tier"] == "advanced"}
    assert DEFAULTS.keys() <= advanced
    assert "calibrated_ambient_quote_penalty" not in manager.items_by_key
    for key in (SENSIBLE, LIVELY):
        assert manager.normalize({key: 0})[key] == 0.05
        assert manager.normalize({key: 1})[key] == 0.95
        assert manager.normalize({key: "nan"})[key] == DEFAULTS[key]


def test_calibration_panel_save_reload_reset_and_import(tmp_path):
    expected = {ENABLED: False, SENSIBLE: 0.95, LIVELY: 0.74}
    with core_at(tmp_path) as plugin:
        check_settings(plugin, DEFAULTS)
        plugin.web_host.post_config({"config": {ENABLED: "off", SENSIBLE: "0.95", LIVELY: 0.74}})
        check_settings(plugin, expected)
        exported = plugin.web_host.get_config_export()
    with core_at(tmp_path) as plugin:
        check_settings(plugin, expected)
        plugin.web_host.post_config_reset({"group_id": "decision"})
        check_settings(plugin, DEFAULTS)
        plugin.web_host.post_config_import(exported)
        check_settings(plugin, expected)


def test_legacy_full_config_preserves_existing_calibration(tmp_path):
    expected = {ENABLED: False, SENSIBLE: 0.68, LIVELY: 0.95}
    store = CoreSessionStore(tmp_path / "chat_dynamics.db")
    store.init()
    try:
        store.set_kv("full_config", expected)
    finally:
        store.close()
    with core_at(tmp_path) as plugin:
        check_settings(plugin, expected)
        assert plugin.store.get_kv("full_config") == {**expected, "_diff_version": 2}
