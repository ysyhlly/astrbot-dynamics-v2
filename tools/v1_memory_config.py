"""One mapping for ordinary imports and supplements of the three v1 Memory plugins."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .v1_config import _merge_non_clobbering_config, _read_v2_runtime_config_ro, read_config

_SOURCES = (
    ("dynamics_memory", ""),
    ("dynamics_learning", "learning"),
    ("group_chronicle", "chronicle"),
)
_ALIASES = {
    "recall_engine.top_k": "recall_top_k",
    "provider_settings.embedding_provider_id": "embedding_provider_id",
}
_ORDINARY = {"recall_top_k", "embedding_provider_id", "chronicle_style", "tokenizer"}


def _fields(data: dict, parent: str = "") -> Iterator[tuple[str, Any]]:
    for name, value in data.items():
        path = f"{parent}.{name}" if parent else name
        yield path, value
        if isinstance(value, dict):
            yield from _fields(value, path)


def _candidates(path: str, prefix: str) -> Iterator[str]:
    # A nested "enabled" must never become the switch for the entire plugin.
    if not prefix and path in _ALIASES:
        yield _ALIASES[path]
    flat = path.replace(".", "_")
    leaf = path.split(".")[-1]
    for key in dict.fromkeys((flat, leaf)):
        if key == "enabled" and path != key:
            continue
        if prefix and not key.startswith(prefix + "_"):
            yield f"{prefix}_{key}"
        else:
            yield key


def _flag(value: Any) -> bool | None:
    if isinstance(value, (bool, int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"false", "off", "no", "0"}:
            return False
        if token in {"true", "on", "yes", "1"}:
            return True
    return None


def memory_config_plan(
    root: Path, config: Path, database: Path, *, supplement: bool,
) -> tuple[dict, dict, str]:
    """Return the planned host file, a secret-free report and the effective tokenizer."""
    from dynamics_memory.api import get_config_manager

    mgr = get_config_manager()
    defaults = mgr.defaults()
    native = read_config(config)
    overrides = _read_v2_runtime_config_ro("memory", database)
    incoming: dict[str, Any] = {}
    switches: dict[str, list[dict]] = {}
    files = []
    ignored = 0
    for plugin, prefix in _SOURCES:
        for rel in (f"config/astrbot_plugin_{plugin}_config.json", f"{plugin}/config.json"):
            if not (root / rel).is_file():
                continue
            files.append(rel)
            for path, value in _fields(read_config(root / rel)):
                key = next((k for k in _candidates(path, prefix) if k in defaults), None)
                if not key:
                    continue
                if isinstance(defaults[key], bool):
                    flag = _flag(value)
                    if flag is None:
                        ignored += 1
                        continue
                    switches.setdefault(key, []).append({"source": f"{rel}#{path}", "value": flag})
                    # Any explicit opt-out in v1 wins over an enabling alias.
                    incoming[key] = incoming.get(key, True) and flag
                elif supplement or key in _ORDINARY:
                    if key == "embedding_provider_id" and not value:
                        continue
                    incoming.setdefault(key, value)

    # Full legacy dumps can also contain explicit choices. Don't copy a runtime
    # value over a host value: resetting the runtime layer must still reveal it.
    protected = {**overrides, "_diff_version": 2}
    merged, filled = _merge_non_clobbering_config(mgr, native, incoming, overrides=protected)
    current = mgr.normalize(overrides, existing=native)
    effective = mgr.normalize(overrides, existing=merged)
    details = {}
    for key, candidates in switches.items():
        layer = "plugin_config" if key in overrides else "host" if key in native else None
        details[key] = {
            "old": incoming[key],
            "sources": candidates,
            "current": current[key] if layer else None,
            "current_source": layer,
            "planned": None if layer else merged[key],
            "effective": effective[key],
            "action": "preserve" if layer else "fill",
        }
    report = {
        "matched_keys": len(incoming), "filled_non_default": filled, "total_schema_keys": mgr.total_keys,
        "source_files": files, "switches": details, "skipped_invalid_switches": ignored,
        "skipped_existing": sum(k in native or k in overrides for k in incoming),
        "tokenizer": effective["tokenizer"],
    }
    return merged, report, effective["tokenizer"]
