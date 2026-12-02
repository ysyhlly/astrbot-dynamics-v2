"""Engineering defaults, constants, and ConfigSchemaManager wiring for visual_media v2."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PLUGIN_ID = "visual_media"
PLUGIN_VERSION = "2.0.0"
API_PREFIX = "/api/dynamics/visual"
OFFICIAL_TAB_ID = "visual"
OFFICIAL_TAB_ORDER = 40

VALID_FREQUENCIES = frozenset({"auto", "less", "more", "off"})
VALID_SCOPE_MODES = frozenset({"public", "group", "reference"})
VALID_SPLIT_MODES = frozenset({"auto", "grid", "contour"})
VALID_JOB_STATUSES = frozenset({"queued", "running", "completed", "failed"})

DEFAULT_CATEGORIES = (
    "happy",
    "sad",
    "angry",
    "shy",
    "shock",
    "troll",
    "comfort",
    "greeting",
    "general",
)

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_CHARACTER_REFS = 8
MAX_TAGS = 8
MAX_SCENES = 4
MAX_EMOTIONS = 4
MAX_DESC_CHARS = 240
MAX_OVERLAY_CHARS = 120
PHASH_SIZE = 16
PHASH_HAMMING_THRESHOLD = 20
DEFAULT_COOLDOWN_SECONDS = 120.0
DEFAULT_JOB_TIMEOUT = 90.0

GOOGLE_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_API_BASE = "https://api.openai.com/v1"
XAI_API_BASE = "https://api.x.ai/v1"
DASHSCOPE_API_BASE = "https://dashscope.aliyuncs.com"

IMAGE_PROVIDER_OPTIONS = ("google", "openai", "xai", "dashscope", "mock")
IMAGE_PROVIDER_LABELS: dict[str, str] = {
    "google": "Google Gemini / Imagen",
    "openai": "OpenAI Images 兼容",
    "xai": "xAI (Grok Imagine)",
    "dashscope": "阿里云百炼 (DashScope / 通义万相 / Qwen-Image)",
    "mock": "本地模拟（测试用）",
}
_IMAGE_PROVIDER_ALIASES: dict[str, str] = {
    "aliyun": "dashscope",
    "alibaba": "dashscope",
    "bailian": "dashscope",
    "qwen": "dashscope",
    "wanx": "dashscope",
    "grok": "xai",
}


def normalize_image_provider(raw: Any, *, default: str = "google") -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    return _IMAGE_PROVIDER_ALIASES.get(val, val)

SUPPORTED_ASPECT_RATIOS = frozenset(
    {"1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "4:5", "5:4"}
)

CHARACTER_CHECK_SYSTEM_PROMPT = (
    "You are a character appearance verifier. Compare the standard character reference images "
    "against the newly generated images. Check identity traits only: hair color/style, eye color, "
    "accessories, and signature outfit cues (unless the prompt explicitly changed outfit/style). "
    'Return strict JSON only: {"status":"pass|mismatch|unknown","issues":["..."],"reason":"..."}.'
)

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
            loaded = json.loads(schema_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _SCHEMA_CACHE = loaded
                return dict(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def load_config_overrides(config_path: Path, base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    mgr = get_config_manager()
    merged = dict(base_config or {})
    if config_path.is_file():
        try:
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                merged.update(saved)
        except (OSError, json.JSONDecodeError):
            pass
    if "image_provider" in merged:
        merged["image_provider"] = normalize_image_provider(merged["image_provider"])
    return mgr.normalize(merged)


def mask_visual_config(cfg: dict[str, Any]) -> dict[str, Any]:
    mgr = get_config_manager()
    payload = mgr.to_api_payload(cfg)
    masked = dict(payload["config"])
    key = str(cfg.get("image_api_key") or "")
    masked["image_api_key_masked"] = f"{key[:4]}***{key[-2:]}" if len(key) >= 8 else ("***" if key else "")
    return masked


def build_visual_config_payload(cfg: dict[str, Any]) -> dict[str, Any]:
    mgr = get_config_manager()
    payload = mgr.to_api_payload(cfg)
    key = str(cfg.get("image_api_key") or "")
    payload["config"]["image_api_key_masked"] = (
        f"{key[:4]}***{key[-2:]}" if len(key) >= 8 else ("***" if key else "")
    )
    payload["schema"] = load_conf_schema()
    payload["options"] = {
        "categories": list(DEFAULT_CATEGORIES),
        "aspect_ratios": sorted(SUPPORTED_ASPECT_RATIOS),
        "resolutions": ["1K", "2K", "4K"],
        "frequencies": sorted(VALID_FREQUENCIES),
        "providers": list(IMAGE_PROVIDER_OPTIONS),
        "provider_labels": dict(IMAGE_PROVIDER_LABELS),
    }
    return payload


def apply_visual_config_patch(runtime: Any, patch: dict[str, Any], config_path: Path) -> dict[str, Any]:
    mgr = get_config_manager()
    if patch.get("reset"):
        raw_gid = str(patch.get("group_id") or "").strip() or None
        runtime.config = mgr.reset_group(runtime.config, group_id=raw_gid)
    else:
        clean_patch = dict(patch)
        if "image_provider" in clean_patch and clean_patch["image_provider"]:
            clean_patch["image_provider"] = normalize_image_provider(clean_patch["image_provider"])
        runtime.config = mgr.merge_patch(runtime.config, clean_patch)

    if runtime.library is not None:
        runtime.library.default_frequency = str(runtime.config.get("default_sticker_frequency", "auto"))
        runtime.library.enable_embeddings = bool(runtime.config.get("enable_embedding_search", True))
        runtime.library.embedding_provider_id = str(runtime.config.get("embedding_provider_id", "")).strip()
    if runtime.generation is not None:
        runtime.generation.backend.provider = str(runtime.config.get("image_provider", "google")).strip().lower()
        runtime.generation.backend.api_base = str(runtime.config.get("image_api_base", "")).strip().rstrip("/")
        runtime.generation.backend.api_key = str(runtime.config.get("image_api_key", "")).strip()
        runtime.generation.backend.model = str(
            runtime.config.get("image_model", "gemini-2.5-flash-image-preview")
        ).strip()
        runtime.generation.backend.timeout = float(runtime.config.get("total_timeout", DEFAULT_JOB_TIMEOUT))
        runtime.generation.backend.proxy = str(runtime.config.get("proxy", "")).strip()
        runtime.generation.checker.enabled = bool(runtime.config.get("character_check_enabled", False))
        runtime.generation.checker.provider_id = str(runtime.config.get("character_check_provider", "")).strip()
        runtime.generation.checker.max_images = int(runtime.config.get("character_check_max_images", 2))
        runtime.generation.checker.timeout = float(runtime.config.get("character_check_timeout", 60))
    if runtime.tools is not None:
        runtime.tools.auto_collect_default = bool(runtime.config.get("auto_collect_stickers", False))

    config_path.write_text(json.dumps(runtime.config, ensure_ascii=False, indent=2), encoding="utf-8")
    return build_visual_config_payload(runtime.config)
