"""Constants, defaults, and ConfigSchemaManager wiring for steam_monitor v2."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PLUGIN_ID = "steam_monitor"
PLUGIN_VERSION = "2.0.0"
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


def load_config_overrides(config_path: Path, base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge AstrBot config + persisted local overrides (preserving non-empty secrets)."""
    mgr = get_config_manager()
    merged = dict(base_config or {})
    if config_path.is_file():
        try:
            saved = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if isinstance(saved, dict):
                for key, val in saved.items():
                    if key in SECRET_KEYS and not str(val or "").strip() and str(merged.get(key) or "").strip():
                        continue
                    merged[key] = val
        except (OSError, json.JSONDecodeError):
            pass
    return mgr.normalize(merged)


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
    config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
