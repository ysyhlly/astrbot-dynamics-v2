"""Constants, defaults, and ConfigSchemaManager wiring for steam_monitor v2."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PLUGIN_ID = "steam_monitor"
PLUGIN_VERSION = "2.5.2+local.20261226.1"
API_PREFIX = "/api/dynamics/steam"
OFFICIAL_TAB_ID = "steam"
OFFICIAL_TAB_ORDER = 50

DEFAULT_STEAM_API_BASE = "https://api.steampowered.com"
DEFAULT_STEAM_STORE_BASE = "https://store.steampowered.com"
DEFAULT_SGDB_API_BASE = "https://www.steamgriddb.com/api/v2"
DEFAULT_ITAD_API_BASE = "https://api.isthereanydeal.com"
STEAM_CDN_APP_ASSETS = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps"
STEAM_ACHIEVEMENT_ICON_BASE = "https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps"

STEAM_ID64_OFFSET = 76561197960265728
SECRET_KEYS = frozenset({"steam_api_key", "sgdb_api_key", "itad_api_key"})
DIFF_VERSION_KEY = "_diff_version"
DIFF_VERSION = 2

PERSONA_STATE_LABELS: dict[int, str] = {
    0: "离线",
    1: "在线",
    2: "忙碌",
    3: "离开",
    4: "打盹",
    5: "想交易",
    6: "想玩游戏",
}

_SCHEMA_CACHE: dict[str, Any] | None = None
_MANAGER_CACHE: Any = None


def get_config_manager() -> Any:
    global _MANAGER_CACHE
    if _MANAGER_CACHE is None:
        from chat_dynamics.sdk import ConfigSchemaManager

        _MANAGER_CACHE = ConfigSchemaManager.from_file(Path(__file__).resolve().parent / "config_schema.json")
    return _MANAGER_CACHE


def load_conf_schema() -> dict[str, Any]:
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is not None:
        return dict(_SCHEMA_CACHE)
    schema_path = Path(__file__).resolve().parent / "_conf_schema.json"
    if schema_path.is_file():
        try:
            loaded = json.loads(schema_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                _SCHEMA_CACHE = loaded
                return dict(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _is_masked_or_empty_secret(val: Any) -> bool:
    if val is None:
        return True
    text = str(val).strip()
    if not text:
        return True
    return set(text) <= {"•", "*"}


def _is_truthy_clear(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == 1
    return str(val or "").strip().lower() in {"true", "1", "yes", "on"}


def _read_override_raw(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict):
            return loaded
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def read_override_dict(config_path: Path) -> dict[str, Any]:
    raw = _read_override_raw(config_path)
    return {k: v for k, v in raw.items() if k != DIFF_VERSION_KEY and not str(k).endswith("__clear")}


def _normalize_with_cleared(mgr: Any, merged: dict[str, Any], cleared_secrets: set[str]) -> dict[str, Any]:
    payload = dict(merged)
    for skey in cleared_secrets:
        payload[skey] = ""
        payload[f"{skey}__clear"] = True
    try:
        out = mgr.normalize(payload, allow_empty_secrets=bool(cleared_secrets))
    except TypeError:
        out = mgr.normalize(payload)
    for skey in cleared_secrets:
        out[skey] = ""
    return out


def normalize_base_steam_config(base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    mgr = get_config_manager()
    clean = {k: v for k, v in dict(base_config or {}).items() if k != DIFF_VERSION_KEY and not str(k).endswith("__clear")}
    return mgr.normalize(clean)


def _migrate_override_dict(
    raw: dict[str, Any],
    base_cfg: dict[str, Any],
    mgr: Any,
) -> tuple[dict[str, Any], bool]:
    defs = mgr.defaults()
    clean = {k: v for k, v in raw.items() if k != DIFF_VERSION_KEY and not str(k).endswith("__clear")}
    if raw.get(DIFF_VERSION_KEY) == DIFF_VERSION:
        return {k: v for k, v in clean.items() if k in defs}, False
    if not clean:
        return {}, False
    migrated: dict[str, Any] = {}
    for k, v in clean.items():
        if k not in defs:
            continue
        if k in SECRET_KEYS and _is_masked_or_empty_secret(v):
            continue
        if v != base_cfg.get(k):
            migrated[k] = v
    return migrated, True


def load_config_overrides(config_path: Path, base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge AstrBot config + persisted local overrides (preserving non-empty secrets)."""
    mgr = get_config_manager()
    base_cfg = normalize_base_steam_config(base_config)
    raw_saved = _read_override_raw(config_path)
    saved, did_migrate = _migrate_override_dict(raw_saved, base_cfg, mgr)
    if did_migrate and config_path.is_file():
        try:
            save_config_overrides(config_path, saved)
        except OSError:
            pass

    merged = dict(base_cfg)
    cleared_secrets: set[str] = set()
    for key, val in saved.items():
        if key in SECRET_KEYS and _is_masked_or_empty_secret(val):
            if not str(val or "").strip():
                cleared_secrets.add(key)
                merged[key] = ""
            continue
        merged[key] = val
    return _normalize_with_cleared(mgr, merged, cleared_secrets)


def apply_steam_config_patch(
    current: dict[str, Any],
    patch: dict[str, Any],
    config_path: Path,
    *,
    base_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply patch with diff-only persistence against base_config, secret protection, and explicit `<key>__clear`."""
    mgr = get_config_manager()
    defs = mgr.defaults()
    base_ref = normalize_base_steam_config(base_config) if base_config is not None else dict(defs)
    existing_overrides, _ = _migrate_override_dict(_read_override_raw(config_path), base_ref, mgr)

    if _is_truthy_clear(patch.get("reset")):
        raw_gid = str(patch.get("group_id") or "").strip() or None
        updated = mgr.reset_group(current, group_id=raw_gid)
        if not raw_gid:
            existing_overrides = {k: updated[k] for k in defs if updated.get(k) != base_ref.get(k)}
        else:
            grp_keys = {item["key"] for g in mgr.groups if g["id"] == raw_gid for item in g["items"]}
            for k in grp_keys:
                if updated.get(k) == base_ref.get(k):
                    existing_overrides.pop(k, None)
                else:
                    existing_overrides[k] = updated[k]
    else:
        clean_patch: dict[str, Any] = {}
        cleared_secrets: set[str] = set()
        for skey in mgr.secret_keys:
            if _is_truthy_clear(patch.get(f"{skey}__clear")):
                cleared_secrets.add(skey)
        for k, v in patch.items():
            if str(k).endswith("__clear") or k in {DIFF_VERSION_KEY, "reset", "group_id", "clear_cache"}:
                continue
            if k in mgr.secret_keys and (k in cleared_secrets or _is_masked_or_empty_secret(v)):
                continue
            clean_patch[k] = v
        updated = mgr.merge_patch(current, clean_patch)
        for skey in cleared_secrets:
            updated[skey] = ""
        for k in clean_patch:
            if k in defs:
                if updated[k] == base_ref.get(k):
                    existing_overrides.pop(k, None)
                else:
                    existing_overrides[k] = updated[k]
        for skey in cleared_secrets:
            if str(base_ref.get(skey) or "") == "":
                existing_overrides.pop(skey, None)
            else:
                existing_overrides[skey] = ""

    save_config_overrides(config_path, existing_overrides)
    return updated


def mask_secret_preview(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) >= 8:
        return f"{raw[:4]}***{raw[-2:]}"
    return "***"


def build_steam_config_payload(cfg: dict[str, Any]) -> dict[str, Any]:
    mgr = get_config_manager()
    payload = mgr.to_api_payload(cfg)
    for skey in SECRET_KEYS:
        payload["config"][f"{skey}_masked"] = mask_secret_preview(cfg.get(skey))
    payload["schema"] = load_conf_schema()
    payload["options"] = {
        "game_filter_modes": ["全部游戏", "白名单", "黑名单"],
        "currencies": ["CNY", "USD", "HKD", "JPY", "EUR"],
        "regions": ["CN", "HK", "TW", "US", "JP", "UA"],
    }
    return payload


def save_config_overrides(config_path: Path, cfg: dict[str, Any]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in cfg.items() if k != DIFF_VERSION_KEY}
    payload = {DIFF_VERSION_KEY: DIFF_VERSION, **clean}
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
