"""Core and companion configuration survives offline import and host reload (R03/R04/R08)."""

import json
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services.admin_ops import toggle_group_scope
from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore
from dynamics_memory.store import UnifiedMemoryStore
from dynamics_world.store.world_store import WorldSQLiteStore
from tools.migrate_v1_to_v2 import _target_config_path, _target_db_path, migrate_all
from visual_media.defaults import apply_visual_config_patch, load_config_overrides, normalize_base_visual_config


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def _core(target, layout=True):
    with closing(CoreSessionStore(_target_db_path(target, "core", layout))) as store:
        store.init()
        cfg = CoreConfig.from_mapping(_read(_target_config_path(target, "core", layout)))
        handle = DynamicsHub().register_extension("chat_dynamics", "2", official=True)
        try:
            yield CoreDialogueScheduler(handle=handle, config=cfg, store=store)
        finally:
            handle.dispose()


def _run(source, target, **kwargs):
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    preview = migrate_all(source, target, dry_run=True, **kwargs)["domains"]
    assert before == {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    actual = migrate_all(source, target, **kwargs)["domains"]
    assert actual == preview
    return actual


@pytest.mark.parametrize("resume", [False, True])
def test_panel_then_command_wins_even_if_override_returns_to_base(tmp_path, resume):
    source, target = tmp_path / "v1", tmp_path / "v2"
    _save(_target_config_path(source, "core", True), {"enable": True})
    _save(_target_config_path(target, "core", True), {"takeover_all": True, "exclude_groups": []})
    with _core(target) as core:
        save_full_core_config(core, {"exclude_groups": ["34"], "chars_per_second": 9})
        toggle_group_scope(core, "12", False)
        if resume:
            toggle_group_scope(core, "12", True)
            toggle_group_scope(core, "34", True)
        assert core.store.get_kv("full_config")["exclude_groups"] == ["34"]
        overrides = core.store.load_config_override()
    for _ in range(2):
        result = _run(source, target, astrbot_layout=True, supplement_all=True)
        assert result["configs"]["core"]["filled_non_default"] == 0
        with _core(target) as core:
            assert core.config.is_scope_enabled("12") is resume
            assert core.config.is_scope_enabled("34") is resume
            assert core.config.is_scope_enabled("56")
            assert load_full_core_config(core)["chars_per_second"] == 9
            assert core.store.load_config_override() == overrides
        assert _read(_target_config_path(target, "core", True))["exclude_groups"] == []


def test_explicit_false_empty_and_default_values_are_not_missing(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    _save(_target_config_path(source, "core", True),
          {"takeover_all": True, "takeover_groups": ["12"], "reply_provider": "legacy", "bot_names": ["old"],
           "presence_knob": "lively", "autonomy_groups": ["legacy"]})
    _save(_target_config_path(target, "core", True),
          {"takeover_all": True, "takeover_groups": ["34"], "reply_provider": "existing", "bot_names": [],
           "custom_host_key": {"retained": True}})
    with _core(target) as core:
        save_full_core_config(core, {"takeover_all": False, "takeover_groups": [], "reply_provider": ""})
        full = core.store.get_kv("full_config")
        core.store.set_kv("full_config", {**full, "autonomy_groups": []})
    _save(_target_config_path(source, "visual", True),
          {"memes": {"steal_meme": True}, "generation": {"provider_settings": {
              "provider": "openai", "api_key": "synthetic-old", "api_base": "legacy-value"}}})
    base = {"auto_collect_stickers": True, "image_api_key": "synthetic-base", "image_api_base": "base-value"}
    visual = _target_config_path(target, "visual", True)
    _save(visual, base)
    override = _target_db_path(target, "visual", True).with_name("visual_config.json")
    native = normalize_base_visual_config(base)
    runtime = SimpleNamespace(_base_config=native, config=dict(native), library=None, generation=None, tools=None)
    apply_visual_config_patch(runtime, {"auto_collect_stickers": False, "image_api_key__clear": True,
                                        "image_api_base": ""}, override)
    saved = _read(override)
    assert saved["auto_collect_stickers"] is False and saved["image_api_key"] == ""
    for run in range(2):
        report = _run(source, target, astrbot_layout=True, supplement_all=True)
        assert report["configs"]["core"]["filled_non_default"] == (1 if not run else 0)
        assert "synthetic" not in json.dumps(report)
        with _core(target) as core:
            assert not core.config.is_scope_enabled("12")
            assert core.config.takeover_groups == core.config.bot_names == []
            assert core.config.reply_provider == ""
            assert core.config.presence_knob == "lively"
            assert load_full_core_config(core)["autonomy_groups"] == []
            assert core.store.load_config_override()["takeover_all"] is False
        host = _read(_target_config_path(target, "core", True))
        assert host["custom_host_key"] == {"retained": True}
        assert host["takeover_all"] is True and host["takeover_groups"] == ["34"]
        assert host["reply_provider"] == "existing"
        assert _read(override) == saved
        assert _read(visual).items() >= base.items()
        loaded = load_config_overrides(override, _read(visual))
        assert loaded["auto_collect_stickers"] is False
        assert loaded["image_api_key"] == loaded["image_api_base"] == ""


@pytest.mark.parametrize("layout", [False, True])
def test_ordinary_import_retains_model_fields_and_unrelated_overrides(tmp_path, layout):
    source, target = tmp_path / "v1", tmp_path / "v2"
    values = {"host_history_messages": 0, "reply_history_messages": 5, "quote_max_chars": 125}
    _save(_target_config_path(source, "core", True), {"enable": True, "bot_names": ["v1"]})
    _save(_target_config_path(target, "core", layout), {"bot_names": []})
    with _core(target, layout) as core:
        save_full_core_config(core, values)
        saved = {**core.store.load_config_override(), "future_key": "keep"}
        core.store.save_config_override(saved)
    for _ in range(2):
        _run(source, target, domains=("core",), astrbot_layout=layout)
        with _core(target, layout) as core:
            assert {k: core.config.to_dict()[k] for k in values} == values
            assert core.config.bot_names == []
            assert core.store.load_config_override() == saved
    _save(_target_config_path(source, "core", True), values)
    fresh = tmp_path / "fresh"
    assert _run(source, fresh, domains=("core",), astrbot_layout=layout)["core"]["config_keys"] == 3
    with _core(fresh, layout) as core:
        assert {k: core.config.to_dict()[k] for k in values} == values


def test_companion_diff_keys_and_later_supplements(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    _save(_target_config_path(source, "world", True), {"max_entries": 21, "horizons_sessions": ["legacy"]})
    _save(_target_config_path(source, "memory", True), {"embedding_provider_id": "legacy"})
    _save(_target_config_path(source, "steam", True), {"steam_api_key": "synthetic-legacy", "poll_interval_seconds": 45})
    steam = _target_db_path(target, "steam", False).with_name("steam_config.json")
    _save(steam, {"_diff_version": 2, "steam_api_key": ""})
    with closing(WorldSQLiteStore(_target_db_path(target, "world", False))) as world:
        world.save_config_overrides({"horizons_sessions": []})
        world.set_internal_state("diff_version", 2)
    with closing(UnifiedMemoryStore(_target_db_path(target, "memory", False))) as memory:
        memory.init()
        memory.set_setting("plugin_config", {"_diff_version": 2, "embedding_provider_id": ""})
    for run in range(2):
        result = _run(source, target, supplement_all=True)
        assert result["configs"]["steam"]["filled_non_default"] == (1 if not run else 0)
        assert "synthetic-legacy" not in _target_config_path(target, "steam", False).read_text(encoding="utf-8")
        assert _read(steam)["steam_api_key"] == ""
        with closing(WorldSQLiteStore(_target_db_path(target, "world", False))) as world:
            assert world.get_config_overrides()["horizons_sessions"] == []
        with closing(UnifiedMemoryStore(_target_db_path(target, "memory", False))) as memory:
            memory.init()
            assert memory.get_setting("plugin_config")["embedding_provider_id"] == ""
        if not run:
            _save(_target_config_path(source, "world", True), {"max_inject_chars": 3500})
    output = _read(_target_config_path(target, "world", False))
    assert output["worldbook_max_entries"] == 21 and output["worldbook_max_chars"] == 3500


def test_damaged_v2_config_stops_both_modes_without_replacing_user_data(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    _save(_target_config_path(source, "core", True), {"takeover_all": True})
    config = _target_config_path(target, "core", True)
    config.parent.mkdir(parents=True)
    config.write_text("[]", encoding="utf-8")
    for dry in (True, False):
        with pytest.raises(ValueError, match="v2 configuration"):
            migrate_all(source, target, supplement_all=True, astrbot_layout=True, dry_run=dry)
        assert config.read_text(encoding="utf-8") == "[]"
