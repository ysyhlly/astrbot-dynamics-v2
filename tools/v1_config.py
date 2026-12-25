"""Read v2 configuration layers without starting a plugin or changing live defaults."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import fields
from pathlib import Path
from typing import Any

from .v1_common import _open_ro, _tables


def core_native_keys() -> tuple[str, ...]:
    from chat_dynamics.models import CoreConfig

    return tuple(field.name for field in fields(CoreConfig))


def _object(raw: str) -> dict[str, Any]:
    data = json.loads(raw.lstrip("\ufeff"))
    if not isinstance(data, dict):
        raise ValueError("Expected a v2 configuration object. Refusing to replace it.")
    return data


def read_config(path: Path) -> dict[str, Any]:
    return _object(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def _read_v2_runtime_config_ro(domain: str, db_path: Path) -> dict[str, Any]:
    """Native Core fields come only from the host and config_override, even after a reset."""
    if domain in {"steam", "visual"}:
        return read_config(db_path.with_name(f"{domain}_config.json"))
    if not db_path.exists():
        return {}
    with _open_ro(db_path) as conn:
        tables = _tables(conn)
        if domain == "core" and "core_kv" in tables:
            layers = {key: _object(value) for key, value in conn.execute(
                "SELECT key,value_json FROM core_kv WHERE key IN ('full_config','config_override')"
            )}
            native = core_native_keys()
            full = layers.get("full_config", {})
            current = layers.get("config_override", {})
            return {
                **{k: v for k, v in full.items() if k not in native},
                **{k: v for k, v in current.items() if k in native},
                "_diff_version": 2,
            }
        if domain == "memory" and "memory_settings" in tables:
            row = conn.execute("SELECT value_json FROM memory_settings WHERE key='plugin_config'").fetchone()
            return _object(row[0]) if row else {}
        if domain == "world" and "world_config" in tables:
            return {key: json.loads(value) for key, value in conn.execute(
                "SELECT key,value_json FROM world_config WHERE key NOT GLOB '_*' OR key='_diff_version'"
            )}
    return {}


def _merge_non_clobbering_config(
    mgr: Any, existing_raw: dict[str, Any], v1_raw: dict[str, Any], *,
    overrides: dict[str, Any] | None = None, mirror_steam: bool = False,
) -> tuple[dict[str, Any], int]:
    """Only fill absent keys. A diff can explicitly select false, [], or a cleared secret."""
    layer = dict(overrides or {})
    versioned = layer.get("_diff_version") == 2
    if not versioned:
        # The legacy full dumps used empty or masked secrets as placeholders.
        for key in mgr.secret_keys:
            if set(str(layer.get(key) or "").strip()) <= {"•", "*"}:
                layer.pop(key, None)
    current = mgr.normalize(layer, existing=existing_raw, allow_empty_secrets=True)
    incoming = mgr.normalize(v1_raw)
    defaults = mgr.defaults()
    merged = dict(existing_raw)
    filled = 0
    for key, default in defaults.items():
        if key in layer or (key in mgr.secret_keys and layer.get(f"{key}__clear")):
            # A v2 diff protects the key, including the host value that would
            # become effective after a reset. Steam also exports its effective
            # configuration to the native file for standalone migration.
            if not versioned or mirror_steam:
                merged[key] = current[key]
        elif key not in existing_raw and key in v1_raw:
            merged[key] = incoming[key]
            filled += incoming[key] != default
    # Do not materialize the rest of the schema. Future supplements may add
    # previously absent settings while retaining explicit default values.
    return merged, filled


def save_core_extensions(db_path: Path, diff: dict[str, Any]) -> None:
    """Core reloads extension settings from full_config. Leave the native diff intact."""
    from chat_dynamics.store import CoreSessionStore

    native = core_native_keys()
    extra = {key: val for key, val in diff.items() if key not in native}
    with closing(CoreSessionStore(db_path)) as store:
        store.init()
        if store.get_kv("config_override", None) is None:
            store.save_config_override({"_diff_version": 2})
        full = store.get_kv("full_config", {})
        updated = {**extra, **full, "_diff_version": 2}
        if full != updated:
            store.set_kv("full_config", updated)


def save_file_overrides(db_path: Path, domain: str, overrides: dict[str, Any], mgr: Any) -> None:
    """Legacy full dumps have been folded into the host file. Preserve versioned diffs verbatim."""
    if overrides.get("_diff_version") == 2:
        return
    path = db_path.with_name(f"{domain}_config.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    defaults = mgr.defaults()
    rest = {k: v for k, v in overrides.items() if k not in defaults}
    path.write_text(json.dumps({**rest, "_diff_version": 2}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
