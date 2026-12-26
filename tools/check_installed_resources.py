"""Run with python -I after pip install . to verify the wheel without the source tree."""

from __future__ import annotations

import json
import re
from importlib import import_module
from importlib.metadata import distribution
from pathlib import Path

from PIL import Image

from chat_dynamics.sdk import ConfigSchemaManager
from chat_dynamics.services.console_ops import get_config_schema_manager
from chat_dynamics.services.release_info import SERIES


def main() -> None:
    dist = distribution("astrbot-dynamics-v2")
    base = Path(dist.locate_file("")).resolve()
    records = {str(p).replace("\\", "/") for p in dist.files or ()}

    def installed(name: str) -> Path:
        path = base / name
        if name not in records or not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f"Missing resource in wheel: {name}")
        return path

    for module in SERIES:
        entry = import_module(f"{module}.main")
        if Path(entry.__file__ or "").resolve() != installed(f"{module}/main.py").resolve():
            raise RuntimeError(f"Plugin was not imported from the installed distribution: {module}")
        for filename in ("metadata.yaml", "requirements.txt"):
            installed(f"{module}/{filename}")
        with Image.open(installed(f"{module}/logo.png")) as logo:
            if logo.format != "PNG" or logo.width != logo.height:
                raise RuntimeError(f"Invalid AstrBot icon: {module}")
            logo.verify()
        json.loads(installed(f"{module}/_conf_schema.json").read_text(encoding="utf-8-sig"))
        manager = ConfigSchemaManager.from_file(installed(f"{module}/config_schema.json"))
        if not manager.total_keys:
            raise RuntimeError(f"No configuration fields: {module}")
    if not get_config_schema_manager().total_keys:
        raise RuntimeError("Core config reader did not find the shipped schema")

    for template in ("base", "achievement", "game_end", "game_start", "player_list", "rank"):
        installed(f"steam_monitor/templates/{template}.html")
    page = installed("chat_dynamics/web_dist/index.html").read_text(encoding="utf-8")
    assets = re.findall(r'(?:src|href)="\./(assets/[^"]+)"', page)
    if not all(any(a.endswith(ext) for a in assets) for ext in (".js", ".css")):
        raise RuntimeError("Panel entry is missing scripts or styles")
    for asset in assets:
        installed("chat_dynamics/web_dist/" + asset)
    print(f"Verified {len(SERIES)} installed plugins, 6 Steam templates and {len(assets)} panel assets.")


if __name__ == "__main__":
    main()
