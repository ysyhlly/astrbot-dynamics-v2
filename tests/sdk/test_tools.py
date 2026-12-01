"""Tests for tools/check_guardrails.py, tools/sdk_stub.py, and tools/release_split.py."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def _load_tool(name: str) -> Any:
    path = ROOT / "tools" / f"{name}.py"
    mod_name = f"dynamics_tool_{name}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_sdk_stub_standalone_workflow() -> None:
    stub = _load_tool("sdk_stub")
    stub.reset_hub()
    h = stub.register_extension("demo_ext", "1.0.0")
    seen: list[str] = []
    h.on("on_turn_ingested", lambda ev: seen.append(ev.text))
    h.register_slot("chat.decider", "demo:decider", lambda x: x)
    h.register_api("GET", "/api/dynamics/ext/demo/ping", lambda: {"ok": True})
    h.register_schema_tab("demo", "Demo", schema={"version": "1", "sections": []})
    mount = h.register_static_mount("assets", ROOT)

    asyncio.run(stub.get_hub().emit("on_turn_ingested", stub.TurnEvent("u", "g", "s", "Alice", "hello")))
    assert seen == ["hello"]
    assert ("GET", "/api/dynamics/ext/demo/ping") in stub.get_hub().routes
    assert mount in stub.get_hub().static_mounts

    h.dispose()
    assert h.disposed is True
    assert stub.get_hub().routes == {}
    assert stub.get_hub().tabs == {}
    assert stub.get_hub().static_mounts == {}


def test_release_split_packages_and_validates_mock_plugins(tmp_path: Path) -> None:
    split = _load_tool("release_split")
    fake_pkgs = tmp_path / "packages"
    out_dir = tmp_path / "release_dist"

    for pkg_name, release_name in split.RELEASE_PLUGINS.items():
        pdir = fake_pkgs / pkg_name
        pdir.mkdir(parents=True)
        (pdir / "metadata.yaml").write_text(
            f"name: {release_name}\nversion: 2.0.0\nauthor: test\nshort_desc: test plugin\n",
            encoding="utf-8",
        )
        (pdir / "_conf_schema.json").write_text(json.dumps({"enable": {"type": "bool", "default": True}}), encoding="utf-8")
        (pdir / "config_schema.json").write_text(json.dumps({"version": "2.0", "groups": [{"id": "g1", "title": "G1", "items": []}]}), encoding="utf-8")
        (pdir / "requirements.txt").write_text("", encoding="utf-8")
        (pdir / "main.py").write_text("from chat_dynamics.sdk import register_extension\n", encoding="utf-8")
        if pkg_name == "chat_dynamics":
            (pdir / "sdk").mkdir()
            (pdir / "sdk" / "__init__.py").write_text('SDK_API_VERSION = "2.0"\n', encoding="utf-8")
            (pdir / "web_dist").mkdir()
            (pdir / "web_dist" / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
        elif pkg_name == "dynamics_world":
            for mount in ("azgaar", "cabin3d"):
                mdir = pdir / "static_assets" / mount
                mdir.mkdir(parents=True)
                (mdir / "index.html").write_text(f"<html>{mount}</html>", encoding="utf-8")

    result = split.package_release(packages_dir=fake_pkgs, out_dir=out_dir, skip_web_build=True)
    assert result["errors"] == []
    assert len(result["packages"]) == 4

    for release_name, info in result["packages"].items():
        assert info["valid"] is True
        zip_path = Path(info["zip"])
        assert zip_path.exists()
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            assert f"{release_name}/metadata.yaml" in names
            assert f"{release_name}/_conf_schema.json" in names
            assert f"{release_name}/config_schema.json" in names
            assert f"{release_name}/main.py" in names
            if release_name == "astrbot_plugin_chat_dynamics":
                assert f"{release_name}/pages/dynamics/_page.json" in names
                assert f"{release_name}/pages/dynamics/index.html" in names
                assert not any(n.startswith(f"{release_name}/web_dist/") for n in names)
            if release_name == "astrbot_plugin_dynamics_world":
                assert f"{release_name}/pages/azgaar/_page.json" in names
                assert f"{release_name}/pages/cabin3d/_page.json" in names
                assert not any(n.startswith(f"{release_name}/static_assets/") for n in names)


def test_release_split_catches_cross_plugin_import(tmp_path: Path) -> None:
    split = _load_tool("release_split")
    fake_pkgs = tmp_path / "packages"
    out_dir = tmp_path / "release_dist"

    pdir = fake_pkgs / "dynamics_memory"
    pdir.mkdir(parents=True)
    (pdir / "metadata.yaml").write_text(
        "name: astrbot_plugin_dynamics_memory\nversion: 2.0.0\nauthor: test\ndesc: mem\n",
        encoding="utf-8",
    )
    (pdir / "_conf_schema.json").write_text("{}", encoding="utf-8")
    (pdir / "requirements.txt").write_text("", encoding="utf-8")
    (pdir / "main.py").write_text("from dynamics_world.services import secret\n", encoding="utf-8")

    result = split.package_release(
        packages_dir=fake_pkgs, out_dir=out_dir, skip_web_build=True, plugins=["dynamics_memory"]
    )
    assert any("forbidden cross-plugin import" in err for err in result["errors"])


def test_guardrails_passes_sdk() -> None:
    guard = _load_tool("check_guardrails")
    sdk_violations = [v for v in guard.check_repo() if "packages/chat_dynamics/sdk/" in v]
    assert sdk_violations == []


def test_guardrails_catches_forbidden_patterns(tmp_path: Path, monkeypatch: Any) -> None:
    guard = _load_tool("check_guardrails")
    fake_pkgs = tmp_path / "packages"
    mem = fake_pkgs / "dynamics_memory"
    mem.mkdir(parents=True)
    (mem / "bad_mixin.py").write_text("x = 1\n", encoding="utf-8")
    (mem / "custom_bridge.py").write_text("x = 1\n", encoding="utf-8")
    (mem / "migration_v1.py").write_text("x = 1\n", encoding="utf-8")
    (mem / "main.py").write_text(
        "from chat_dynamics.services import secret\n"
        "getattr(obj, '_series_hub', None)\n"
        + "\n" * 260,
        encoding="utf-8",
    )
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "PACKAGES_DIR", fake_pkgs)

    violations = guard.check_repo()
    tags = "\n".join(violations)
    assert "[FORBIDDEN_MIXIN]" in tags
    assert "[FORBIDDEN_LEGACY]" in tags
    assert "[LINE_LIMIT]" in tags
    assert "[CROSS_PLUGIN_IMPORT]" in tags
    assert "[GETATTR_BRIDGE]" in tags
