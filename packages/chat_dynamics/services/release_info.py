"""Report the installed series fingerprints without exposing config, paths or messages."""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

SERIES = ("chat_dynamics", "dynamics_memory", "dynamics_world", "visual_media", "steam_monitor", "game_wiki")


def fingerprint(root: Path) -> str:
    """Hash logical source paths and bytes, excluding mutable data and old front-end chunks."""
    digest = hashlib.sha256()
    for f in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = f.relative_to(root)
        if not f.is_file() or f.is_symlink() or any(part in ("pages", "web_dist", "__pycache__", "data") for part in rel.parts):
            continue
        if f.suffix != ".py" and rel.as_posix() not in {"metadata.yaml", "config_schema.json", "_conf_schema.json"}:
            continue
        digest.update(rel.as_posix().encode("utf-8") + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return digest.hexdigest()[:12]


@lru_cache(maxsize=1)
def runtime_build() -> dict[str, Any]:
    """Snapshot the on-disk backend once after load. The Web entry is inspected separately."""
    try:
        from astrbot import __version__ as host
    except ImportError:
        host = ""
    core = Path(__file__).resolve().parents[1]
    prefix = "astrbot_plugin_" if core.name.startswith("astrbot_plugin_") else ""
    result: dict[str, Any] = {"host": str(host), "modules": {}}
    for name in SERIES:
        folder = core.parent / (prefix + name)
        if not (folder / "metadata.yaml").is_file() or folder.is_symlink():
            continue
        try:
            schema = json.loads((folder / "config_schema.json").read_text(encoding="utf-8-sig"))
            fields = [item for group in schema["groups"] for item in group["items"]]
            result["modules"][name] = {
                "fingerprint": fingerprint(folder), "fields": len(fields),
                "planned": sum(bool(item.get("planned")) for item in fields),
            }
        except (OSError, ValueError, TypeError, KeyError):
            result["modules"][name] = {"fingerprint": "unknown"}
    return result
