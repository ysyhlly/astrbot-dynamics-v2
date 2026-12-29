#!/usr/bin/env python3
"""Build web SPA and package standalone AstrBot v2 plugin directories & zips."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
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
    "game_wiki": "astrbot_plugin_game_wiki",
}

REQUIRED_FILES = ("metadata.yaml", "_conf_schema.json", "requirements.txt", "main.py")
TEXT_SUFFIXES = {".css", ".html", ".js", ".json", ".md", ".py", ".txt", ".yaml", ".yml"}
IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules", ".git"}
IGNORE_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
}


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
        proc = subprocess.run(install_cmd, cwd=web_dir, capture_output=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"npm install failed:\n{proc.stdout}\n{proc.stderr}")

    proc = subprocess.run([npm, "run", "build"], cwd=web_dir, capture_output=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"npm run build failed:\n{proc.stdout}\n{proc.stderr}")

    if not (dist_dir / "index.html").exists():
        raise RuntimeError(f"Web build succeeded but {dist_dir / 'index.html'} was not produced.")
    return dist_dir


def _panel_versions(packages_dir: Path) -> list[str]:
    """Verify the six offline capability entries in the actual Vite output."""
    dist = packages_dir / "chat_dynamics" / "web_dist"
    versions: dict[str, set[str]] = {}
    pattern = re.compile(r'''["']?plugin_id["']?\s*:\s*["'](\w+)["']\s*,\s*["']?version["']?\s*:\s*["']([^"']+)["']''')
    index = dist / "index.html"
    if not index.is_file():
        return ["Missing web_dist/index.html. Rebuild web/."]
    refs = re.findall(r'''(?:src|href)=["'](?:\./)?assets/([\w.-]+\.js)["']''', index.read_text("utf-8-sig"))
    for name in refs:
        chunk = dist / "assets" / name
        if not chunk.is_file():
            return [f"Missing panel asset {name}. Rebuild web/."]
        for name, version in pattern.findall(chunk.read_text(encoding="utf-8")):
            versions.setdefault(name, set()).add(version.removeprefix("v"))
    errors = []
    for name in RELEASE_PLUGINS:
        metadata = packages_dir / name / "metadata.yaml"
        if not metadata.is_file():
            continue
        try:
            expected = str(yaml.safe_load(metadata.read_text("utf-8"))["version"]).removeprefix("v")
        except (yaml.YAMLError, TypeError, KeyError):
            errors.append(f"{name}: cannot read version from metadata.yaml.")
            continue
        actual = sorted(versions.get(name, ()))
        if actual != [expected]:
            errors.append(f"{name}: offline panel {actual!r} does not match metadata {expected}. Rebuild web/.")
    return errors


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
            # Hash and zip the same LF text that the standalone Git repositories ship.
            # A Windows checkout may mix CRLF sources and LF web assets.
            if item.suffix.lower() in TEXT_SUFFIXES or item.name.endswith("LICENSE"):
                data = item.read_bytes()
                target.write_bytes(data if b"\0" in data else data.replace(b"\r\n", b"\n"))
                shutil.copystat(item, target)
            else:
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
            (page_dir / "_page.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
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
                # AstrBot discovers logo.png by filename, independently of the cover in the README.
                if "logo" in meta and (meta["logo"] != "logo.png" or not (plugin_dir / "logo.png").is_file()):
                    errors.append(f"{release_name}: declared plugin icon must be a root-level logo.png.")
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
            errors.append(f"{release_name}: legacy static_assets/ directory must not ship in dynamics_world.")
        if (plugin_dir / "pages").exists():
            errors.append(f"{release_name}: unexpected legacy pages/ directory in dynamics_world.")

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


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_manifest(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): _sha(p) for p in sorted(folder.rglob("*"))
            if p.is_file() and p != folder / "_build.json"}


def _stamp_packages(summary: dict[str, Any], out_dir: Path, image_host: str, tested_hosts: list[str]) -> None:
    manifests = {}
    for key, info in summary["packages"].items():
        if info["valid"]:
            folder = Path(info["dir"])
            meta = yaml.safe_load((folder / "metadata.yaml").read_text("utf-8"))
            manifests[key] = {"module": key, "version": str(meta["version"]).removeprefix("v"),
                              "files": _file_manifest(folder)}
    if not manifests or summary["errors"]:
        return
    payload = {"image_host": image_host, "tested_hosts": sorted(set(tested_hosts)), "modules": manifests}
    batch = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    payload["build_id"] = summary["build_id"] = batch
    for key, manifest in manifests.items():
        info = summary["packages"][key]
        folder = Path(info["dir"])
        stamp = {**manifest, "build_id": batch, "image_host": image_host, "tested_hosts": payload["tested_hosts"]}
        path = folder / "_build.json"
        path.write_text(json.dumps(stamp, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")
        info["files"] = len(manifest["files"]) + 1
        archive = Path(info["zip"])
        _zip_directory(folder, archive)
        expected = {**manifest["files"], "_build.json": _sha(path)}
        with zipfile.ZipFile(archive) as zf:
            if len(zf.namelist()) != len(expected) or any(
                hashlib.sha256(zf.read(key + "/" + rel)).hexdigest() != value for rel, value in expected.items()
            ):
                raise ValueError(f"Packaged bytes differ from staging: {key}")
        manifest.update(stamp_sha256=_sha(path), zip_sha256=_sha(archive))
    dest = out_dir / "release-manifest.json"
    dest.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")
    summary["manifest"] = str(dest)


def package_release(
    *,
    packages_dir: Path = PACKAGES_DIR,
    out_dir: Path = DEFAULT_OUT,
    skip_web_build: bool = False,
    require_web_dist: bool | None = None,
    plugins: list[str] | None = None,
    image_host: str = "",
    tested_hosts: list[str] | None = None,
) -> dict[str, Any]:
    """Build web SPA (unless skipped), package plugin directories + zips, and validate."""
    if not skip_web_build:
        build_web_spa(WEB_DIR)

    selected = {k: v for k, v in RELEASE_PLUGINS.items() if plugins is None or k in plugins}
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"out_dir": str(out_dir), "packages": {}, "errors": []}
    enforce_web = (not skip_web_build) if require_web_dist is None else bool(require_web_dist)
    if enforce_web and "chat_dynamics" in selected:
        summary["errors"].extend(_panel_versions(packages_dir))
        if summary["errors"]:
            return summary

    for pkg_name, release_name in selected.items():
        src_dir = packages_dir / pkg_name
        if not src_dir.exists():
            summary["errors"].append(f"Source package missing: {src_dir}")
            continue
        dst_dir = out_dir / release_name
        exclude_dirs = ("web_dist",) if pkg_name == "chat_dynamics" else (("static_assets",) if pkg_name == "dynamics_world" else ())
        file_count = _copy_plugin_tree(src_dir, dst_dir, exclude_top_dirs=exclude_dirs)
        file_count += _emit_astrbot_plugin_pages(src_dir, dst_dir, pkg_name)
        errs = validate_packaged_plugin(dst_dir, pkg_name, release_name, require_web_dist=enforce_web)
        summary["errors"].extend(errs)
        zip_path = out_dir / f"{release_name}.zip"
        if errs and zip_path.exists():
            zip_path.unlink()
        summary["packages"][release_name] = {
            "dir": str(dst_dir),
            "zip": str(zip_path) if not errs else None,
            "files": file_count,
            "valid": len(errs) == 0,
        }

    _stamp_packages(summary, out_dir, image_host, tested_hosts or [])
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Dynamics v2 Web SPA and package standalone AstrBot plugins.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output directory (default: release_dist/)")
    parser.add_argument("--skip-web-build", action="store_true", help="Skip npm run build in web/")
    parser.add_argument("--verify", action="store_true", help="Require a complete, version-matched panel when packaging Core")
    parser.add_argument("--plugin", action="append", choices=list(RELEASE_PLUGINS), help="Package specific plugin(s) only")
    parser.add_argument("--image-host", default="", help="Version read from the unmodified host image")
    parser.add_argument("--tested-host", action="append", help="An AstrBot host version verified in isolated tests")
    args = parser.parse_args(argv)

    skip_build = args.skip_web_build or bool(args.plugin and "chat_dynamics" not in args.plugin)
    require_web = args.verify or not skip_build
    result = package_release(
        out_dir=args.out,
        skip_web_build=skip_build,
        require_web_dist=require_web,
        plugins=args.plugin,
        image_host=args.image_host, tested_hosts=args.tested_host,
    )
    for name, info in result["packages"].items():
        status = "OK" if info["valid"] else "INVALID"
        target_desc = info["zip"] or "(skipped due to validation errors)"
        print(f"[{status}] {name}: {info['files']} files -> {target_desc}")

    if result["errors"]:
        print(f"\nFAIL: {len(result['errors'])} validation error(s):")
        for err in result["errors"]:
            print(f"  - {err}")
        return 1

    print(f"Build: {result.get('build_id', 'unknown')}  Manifest: {result.get('manifest', 'none')}")
    print(f"\nOK: Packaged {len(result['packages'])} plugin(s) into {result['out_dir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
