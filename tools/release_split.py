#!/usr/bin/env python3
"""Build web SPA and package standalone AstrBot v2 plugin directories & zips."""

from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
PACKAGES_DIR = ROOT / "packages"
WEB_DIR = ROOT / "web"
DEFAULT_OUT = ROOT / "release_dist"

RELEASE_PLUGINS: dict[str, str] = {
    "chat_dynamics": "astrbot_plugin_chat_dynamics",
    "dynamics_memory": "astrbot_plugin_dynamics_memory",
    "dynamics_world": "astrbot_plugin_dynamics_world",
    "visual_media": "astrbot_plugin_visual_media",
    "steam_monitor": "astrbot_plugin_steam_monitor",
}

REQUIRED_FILES = ("metadata.yaml", "_conf_schema.json", "requirements.txt", "main.py")
IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules", ".git"}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3"}


def build_web_spa(web_dir: Path = WEB_DIR) -> Path:
    """Build ``web/`` via Vite into ``packages/chat_dynamics/web_dist/``."""
    dist_dir = PACKAGES_DIR / "chat_dynamics" / "web_dist"
    pkg_json = web_dir / "package.json"
    if not pkg_json.exists():
        raise FileNotFoundError(f"Web SPA package.json not found at {pkg_json}")

    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        raise RuntimeError("npm executable not found on PATH.")

    if not (web_dir / "node_modules").exists():
        install_cmd = [npm, "ci"] if (web_dir / "package-lock.json").exists() else [npm, "install"]
        proc = subprocess.run(install_cmd, cwd=web_dir, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"npm install failed:\n{proc.stdout}\n{proc.stderr}")

    proc = subprocess.run([npm, "run", "build"], cwd=web_dir, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"npm run build failed:\n{proc.stdout}\n{proc.stderr}")

    if not (dist_dir / "index.html").exists():
        raise RuntimeError(f"Web build succeeded but {dist_dir / 'index.html'} was not produced.")
    return dist_dir


def _should_ignore(path: Path) -> bool:
    if any(part in IGNORE_DIRS for part in path.parts):
        return True
    return path.suffix.lower() in IGNORE_SUFFIXES


def _copy_plugin_tree(src_dir: Path, dst_dir: Path, *, exclude_top_dirs: tuple[str, ...] = ()) -> int:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in sorted(src_dir.rglob("*")):
        rel = item.relative_to(src_dir)
        if _should_ignore(rel) or (rel.parts and rel.parts[0] in exclude_top_dirs):
            continue
        target = dst_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            copied += 1
    return copied


def _emit_astrbot_plugin_pages(src_dir: Path, dst_dir: Path, pkg_name: str) -> int:
    """Emit AstrBot Plugin Pages (`pages/<page>/_page.json` + assets) without duplicating source dirs."""
    emitted = 0
    if pkg_name == "chat_dynamics":
        web_dist = src_dir / "web_dist"
        if web_dist.exists():
            page_dir = dst_dir / "pages" / "dynamics"
            emitted += _copy_plugin_tree(web_dist, page_dir)
            meta = {
                "title": "群间 · 控制面板",
                "description": "群间系列 v2 统一控制面板",
            }
            (page_dir / "_page.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            emitted += 1
    elif pkg_name == "dynamics_world":
        static_root = src_dir / "static_assets"
        page_meta_map = {
            "azgaar": {"title": "世界地图（Azgaar）", "description": "离线奇幻世界地图生成器"},
            "cabin3d": {"title": "3D 小屋", "description": "角色 3D 交互式小屋视图"},
        }
        if static_root.exists():
            for sub in sorted(static_root.iterdir()):
                if not sub.is_dir():
                    continue
                page_dir = dst_dir / "pages" / sub.name
                emitted += _copy_plugin_tree(sub, page_dir)
                meta = page_meta_map.get(sub.name, {"title": sub.name, "description": f"静态页面：{sub.name}"})
                (page_dir / "_page.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                emitted += 1
    return emitted


def validate_packaged_plugin(plugin_dir: Path, pkg_name: str, release_name: str, *, require_web_dist: bool = True) -> list[str]:
    """Validate manifest, schema, syntax, and import cleanliness for a release package."""
    errors: list[str] = []
    for req in REQUIRED_FILES:
        if not (plugin_dir / req).exists():
            errors.append(f"{release_name}: missing required file '{req}'.")

    meta_path = plugin_dir / "metadata.yaml"
    if meta_path.exists():
        try:
            meta: Any = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                errors.append(f"{release_name}: metadata.yaml must be a YAML mapping.")
            else:
                if meta.get("name") != release_name:
                    errors.append(f"{release_name}: metadata.yaml name='{meta.get('name')}' != '{release_name}'.")
                for key in ("version", "author"):
                    if not meta.get(key):
                        errors.append(f"{release_name}: metadata.yaml missing '{key}'.")
                if not (meta.get("desc") or meta.get("short_desc")):
                    errors.append(f"{release_name}: metadata.yaml missing 'desc' or 'short_desc'.")
        except Exception as exc:
            errors.append(f"{release_name}: invalid metadata.yaml: {exc}")

    schema_path = plugin_dir / "_conf_schema.json"
    if schema_path.exists():
        try:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            if not isinstance(schema, dict):
                errors.append(f"{release_name}: _conf_schema.json must be a JSON object.")
        except Exception as exc:
            errors.append(f"{release_name}: invalid _conf_schema.json: {exc}")

    cfg_schema_path = plugin_dir / "config_schema.json"
    if cfg_schema_path.exists():
        try:
            cfg_schema = json.loads(cfg_schema_path.read_text(encoding="utf-8-sig"))
            if not isinstance(cfg_schema, dict) or not isinstance(cfg_schema.get("groups"), list):
                errors.append(f"{release_name}: config_schema.json must be an object with a 'groups' list.")
        except Exception as exc:
            errors.append(f"{release_name}: invalid config_schema.json: {exc}")

    if pkg_name == "chat_dynamics":
        if not (plugin_dir / "sdk" / "__init__.py").exists():
            errors.append(f"{release_name}: missing sdk/__init__.py.")
        if (plugin_dir / "web_dist").exists():
            errors.append(f"{release_name}: duplicate web_dist/ directory must not ship alongside pages/dynamics/.")
        if require_web_dist:
            if not (plugin_dir / "pages" / "dynamics" / "index.html").exists():
                errors.append(f"{release_name}: missing AstrBot plugin page pages/dynamics/index.html.")
            if not (plugin_dir / "pages" / "dynamics" / "_page.json").exists():
                errors.append(f"{release_name}: missing AstrBot plugin page pages/dynamics/_page.json.")
    elif pkg_name == "dynamics_world":
        if (plugin_dir / "static_assets").exists():
            errors.append(f"{release_name}: duplicate static_assets/ directory must not ship alongside pages/.")
        for mount in ("azgaar", "cabin3d"):
            if (plugin_dir / "pages" / mount).exists() and not (plugin_dir / "pages" / mount / "_page.json").exists():
                errors.append(f"{release_name}: missing AstrBot plugin page pages/{mount}/_page.json.")

    other_pkgs = set(RELEASE_PLUGINS) - {pkg_name}
    for py_file in sorted(plugin_dir.rglob("*.py")):
        if any(d in py_file.parts for d in ("static_assets", "web_dist", "pages")):
            continue
        rel = py_file.relative_to(plugin_dir).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            errors.append(f"{release_name}/{rel}:{exc.lineno}: syntax error: {exc.msg}")
            continue
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module]
            for mod in mods:
                top = mod.split(".")[0]
                if top in other_pkgs and not (mod == "chat_dynamics.sdk" or mod.startswith("chat_dynamics.sdk.")):
                    errors.append(f"{release_name}/{rel}: forbidden cross-plugin import '{mod}'.")
    return errors


def _zip_directory(src_dir: Path, zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(src_dir.name) / file_path.relative_to(src_dir)
                zf.write(file_path, arcname.as_posix())


def package_release(
    *,
    packages_dir: Path = PACKAGES_DIR,
    out_dir: Path = DEFAULT_OUT,
    skip_web_build: bool = False,
    plugins: list[str] | None = None,
) -> dict[str, Any]:
    """Build web SPA (unless skipped), package plugin directories + zips, and validate."""
    if not skip_web_build:
        build_web_spa(WEB_DIR)

    selected = {k: v for k, v in RELEASE_PLUGINS.items() if plugins is None or k in plugins}
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"out_dir": str(out_dir), "packages": {}, "errors": []}

    for pkg_name, release_name in selected.items():
        src_dir = packages_dir / pkg_name
        if not src_dir.exists():
            summary["errors"].append(f"Source package missing: {src_dir}")
            continue
        dst_dir = out_dir / release_name
        exclude_dirs = ("web_dist",) if pkg_name == "chat_dynamics" else (("static_assets",) if pkg_name == "dynamics_world" else ())
        file_count = _copy_plugin_tree(src_dir, dst_dir, exclude_top_dirs=exclude_dirs)
        file_count += _emit_astrbot_plugin_pages(src_dir, dst_dir, pkg_name)
        errs = validate_packaged_plugin(dst_dir, pkg_name, release_name, require_web_dist=not skip_web_build)
        summary["errors"].extend(errs)
        zip_path = out_dir / f"{release_name}.zip"
        _zip_directory(dst_dir, zip_path)
        summary["packages"][release_name] = {
            "dir": str(dst_dir),
            "zip": str(zip_path),
            "files": file_count,
            "valid": len(errs) == 0,
        }

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Dynamics v2 Web SPA and package standalone AstrBot plugins.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output directory (default: release_dist/)")
    parser.add_argument("--skip-web-build", action="store_true", help="Skip npm run build in web/")
    parser.add_argument("--plugin", action="append", choices=list(RELEASE_PLUGINS), help="Package specific plugin(s) only")
    args = parser.parse_args(argv)

    result = package_release(out_dir=args.out, skip_web_build=args.skip_web_build, plugins=args.plugin)
    for name, info in result["packages"].items():
        status = "OK" if info["valid"] else "INVALID"
        print(f"[{status}] {name}: {info['files']} files -> {info['zip']}")

    if result["errors"]:
        print(f"\nFAIL: {len(result['errors'])} validation error(s):")
        for err in result["errors"]:
            print(f"  - {err}")
        return 1

    print(f"\nOK: Packaged {len(result['packages'])} plugin(s) into {result['out_dir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
