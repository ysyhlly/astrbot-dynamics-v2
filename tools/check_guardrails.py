#!/usr/bin/env python3
"""Architecture and code quality guardrails for AstrBot Dynamics v2 Monorepo."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES_DIR = ROOT / "packages"

MAX_PY_LINES = 600
MAX_MAIN_LINES = 250

PLUGIN_PACKAGES = {
    "chat_dynamics",
    "dynamics_memory",
    "dynamics_world",
    "visual_media",
    "steam_monitor",
    "game_wiki",
}

FORBIDDEN_TOP_IMPORTS = {
    "dynamics_games",
    "dynamics_learning",
    "group_chronicle",
    "dynamics_horizons",
    "astrbot_plugin_chat_dynamics",
    "astrbot_plugin_dynamics_memory",
    "astrbot_plugin_dynamics_world",
    "astrbot_plugin_visual_media",
    "astrbot_plugin_steam_monitor",
    "astrbot_plugin_game_wiki",
    "astrbot_plugin_dynamics_learning",
    "astrbot_plugin_group_chronicle",
    "astrbot_plugin_dynamics_horizons",
    "astrbot_plugin_dynamics_games",
}

FORBIDDEN_FILENAMES = {
    "series_panels.py",
    "series_workspace.py",
    "series_hub.py",
    "series_bridge.py",
    "series_hooks.py",
    "series_telemetry.py",
    "lm_bridge.py",
    "world_bridge.py",
    "agent_bridge.py",
    "platform_bridge.py",
    "setup_wizard.py",
    "openai_compat.py",
    "web_studio_service.py",
    "legacy_adapter.py",
    "db_migration.py",
    "scope_migrator.py",
    "adapter_migrator.py",
    "migration.py",
}

FORBIDDEN_GETATTR_ATTRS = re.compile(
    r"^(?:_?series_hub|_?world_bridge|_?lm_bridge|_?agent_bridge|_?platform_bridge|"
    r"_?dynamics_bridge|_?chat_dynamics_plugin|_?memory_plugin|_?world_plugin|_?visual_plugin|"
    r"_?steam_plugin|_?game_wiki_plugin)$"
)


def _iter_package_py_files() -> list[Path]:
    if not PACKAGES_DIR.exists():
        return []
    return sorted(
        p
        for p in PACKAGES_DIR.rglob("*.py")
        if "__pycache__" not in p.parts and "static_assets" not in p.parts and "web_dist" not in p.parts
    )


def _owner_package(py_file: Path) -> str | None:
    rel = py_file.relative_to(PACKAGES_DIR)
    return rel.parts[0] if rel.parts else None


def check_repo() -> list[str]:
    violations: list[str] = []

    if (PACKAGES_DIR / "dynamics_games").exists():
        violations.append("Forbidden package exists: packages/dynamics_games (must be excluded from v2).")

    for py_file in _iter_package_py_files():
        rel = py_file.relative_to(ROOT).as_posix()
        pkg = _owner_package(py_file)
        text = py_file.read_text(encoding="utf-8")
        lines = text.splitlines()
        line_count = len(lines)

        # 1. File length limits
        if py_file.name == "main.py" and py_file.parent.parent == PACKAGES_DIR:
            if line_count > MAX_MAIN_LINES:
                violations.append(f"[LINE_LIMIT] {rel}: {line_count} lines > {MAX_MAIN_LINES} (plugin main.py limit).")
        elif line_count > MAX_PY_LINES:
            violations.append(f"[LINE_LIMIT] {rel}: {line_count} lines > {MAX_PY_LINES}.")

        # 2. Forbidden filenames & patterns
        if py_file.name.endswith("_mixin.py"):
            violations.append(f"[FORBIDDEN_MIXIN] {rel}: *_mixin.py files are forbidden in v2.")
        if (
            py_file.name in FORBIDDEN_FILENAMES
            or py_file.name.startswith("migration_")
            or py_file.name.endswith("_migrator.py")
            or py_file.name.endswith("_bridge.py")
        ):
            violations.append(f"[FORBIDDEN_LEGACY] {rel}: legacy/bridge module is forbidden in v2.")
        if py_file.name.startswith("graph_store") and pkg == "dynamics_memory":
            violations.append(f"[FORBIDDEN_GRAPH] {rel}: graph store is dropped in v2.")
        if py_file.name == "narrative.py" and pkg == "chat_dynamics":
            violations.append(f"[FORBIDDEN_NARRATIVE] {rel}: narrative belongs exclusively in dynamics_world.")

        # 3. AST checks: syntax, cross-plugin imports, getattr bridges
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            violations.append(f"[SYNTAX] {rel}:{exc.lineno}: {exc.msg}")
            continue

        is_sdk_init = rel == "packages/chat_dynamics/sdk/__init__.py"
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    _check_import_target(violations, rel, pkg, alias.name, node.lineno)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    _check_import_target(violations, rel, pkg, node.module, node.lineno)
            elif isinstance(node, ast.Call):
                _check_getattr_bridge(violations, rel, node, is_sdk_init)

    return violations


def _check_import_target(violations: list[str], rel: str, owner_pkg: str | None, module: str, lineno: int) -> None:
    top = module.split(".")[0]
    if top in FORBIDDEN_TOP_IMPORTS:
        violations.append(f"[FORBIDDEN_IMPORT] {rel}:{lineno}: forbidden import '{module}'.")
        return
    if top in PLUGIN_PACKAGES and top != owner_pkg:
        if module == "chat_dynamics.sdk" or module.startswith("chat_dynamics.sdk."):
            return
        violations.append(
            f"[CROSS_PLUGIN_IMPORT] {rel}:{lineno}: '{owner_pkg}' cannot import '{module}' "
            "(only 'chat_dynamics.sdk' is allowed across plugins)."
        )


def _check_getattr_bridge(violations: list[str], rel: str, node: ast.Call, is_sdk_init: bool) -> None:
    if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
        attr_arg = node.args[1]
        if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
            if FORBIDDEN_GETATTR_ATTRS.match(attr_arg.value):
                violations.append(
                    f"[GETATTR_BRIDGE] {rel}:{node.lineno}: forbidden cross-plugin getattr bridge '{attr_arg.value}'."
                )
    if (
        not is_sdk_init
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "modules"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and node.args[0].value.startswith("astrbot_plugin_")
    ):
        violations.append(
            f"[SYS_MODULES_BRIDGE] {rel}:{node.lineno}: direct sys.modules plugin lookup '{node.args[0].value}' is forbidden."
        )


def run_ruff() -> tuple[bool, str]:
    ruff_bin = shutil.which("ruff")
    cmd = [ruff_bin, "check", "packages", "tools", "tests"] if ruff_bin else [sys.executable, "-m", "ruff", "check", "packages", "tools", "tests"]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    except FileNotFoundError:
        return True, "ruff not installed (skipped; AST checks passed)"
    if proc.returncode != 0 and "No module named ruff" in (proc.stderr or ""):
        return True, "ruff not installed (skipped; AST checks passed)"
    output = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode == 0, output or "ruff check passed"


def main() -> int:
    violations = check_repo()
    ruff_ok, ruff_msg = run_ruff()

    if violations:
        print(f"FAIL: {len(violations)} architecture guardrail violation(s) found:")
        for item in violations:
            print(f"  - {item}")
    else:
        print("OK: All architecture guardrails passed.")

    print(f"Ruff: {ruff_msg}")
    return 0 if (not violations and ruff_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
