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


def test_verified_panel_matches_all_six_modules_and_detects_stale_chunk(tmp_path: Path):
    split = _load_tool("release_split")
    assets = tmp_path / "chat_dynamics/web_dist/assets"
    assets.mkdir(parents=True)
    (assets.parent / "index.html").write_text('<script src="./assets/shared.js"></script>', encoding="utf-8")
    entries = []
    for name in split.RELEASE_PLUGINS:
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / "metadata.yaml").write_text("version: v2.6.2", encoding="utf-8")
        entries.append(f'{{plugin_id:"{name}",version:"2.6.2"}}')
    chunk = assets / "shared.js"
    chunk.write_text(",".join(entries), encoding="utf-8")
    (assets / "legacy.js").write_text(entries[0].replace("2.6.2", "2.6.1"), encoding="utf-8")
    assert not split._panel_versions(tmp_path)
    chunk.write_text(",".join(entries).replace("2.6.2", "2.6.1", 1), encoding="utf-8")
    assert "chat_dynamics" in split._panel_versions(tmp_path)[0]
    chunk.write_text(",".join(entries[1:]), encoding="utf-8")
    assert "chat_dynamics" in split._panel_versions(tmp_path)[0]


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

    result = split.package_release(packages_dir=fake_pkgs, out_dir=out_dir, skip_web_build=True)
    assert result["errors"] == []
    assert len(result["packages"]) == len(split.RELEASE_PLUGINS)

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
                assert not any(n.startswith(f"{release_name}/pages/") for n in names)
                assert not any(n.startswith(f"{release_name}/static_assets/") for n in names)


def test_release_manifest_matches_git_bytes_on_windows_and_linux(tmp_path: Path) -> None:
    split = _load_tool("release_split")
    name = split.RELEASE_PLUGINS["chat_dynamics"]
    src = tmp_path / "packages" / "chat_dynamics"
    (src / "sdk").mkdir(parents=True)
    (src / "web_dist/assets").mkdir(parents=True)
    content = {
        "metadata.yaml": f"name: {name}\nversion: 2.5.3\nauthor: test\ndesc: sample\n",
        "main.py": "# sample\n",
        "sdk/__init__.py": "# sdk\n",
        "_conf_schema.json": "{}\n",
        "requirements.txt": "# no requirements\n",
        "web_dist/index.html": '<script src="./assets/shared.js"></script>\n',
        "web_dist/assets/shared.js": 'const mock = {plugin_id:"chat_dynamics",version:"2.5.3"}\n',
        "LICENSE": "Example\n",
    }
    binary = b"\x89PNG\r\n\x1a\n\x00\r\n"
    (src / "logo.png").write_bytes(binary)
    builds = []
    for platform, eol in [("windows", b"\r\n"), ("linux", b"\n")]:
        for rel, text in content.items():
            (src / rel).write_bytes(text.encode().replace(b"\n", eol))
        result = split.package_release(
            packages_dir=src.parent, out_dir=tmp_path / platform, skip_web_build=True,
            require_web_dist=True, plugins=["chat_dynamics"],
        )
        assert not result["errors"]
        assert (src / "main.py").read_bytes() == b"# sample" + eol
        with zipfile.ZipFile(result["packages"][name]["zip"]) as archive:
            files = {p.removeprefix(name + "/"): archive.read(p) for p in archive.namelist()}
        assert files["logo.png"] == binary
        assert all(b"\r\n" not in data for path, data in files.items() if path != "logo.png")
        builds.append(files)
    assert builds[0] == builds[1]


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
