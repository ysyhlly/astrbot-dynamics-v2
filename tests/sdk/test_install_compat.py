"""Isolated import-order checks for wheel and split AstrBot installations."""

import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

from tools.release_split import RELEASE_PLUGINS

ROOT = Path(__file__).resolve().parents[2]


def run_isolated(root, script, *args):
    # -I still exposes the installed wheel. Resolve only our six top-level
    # packages from paths explicitly added by the scenario. Keep third-party
    # dependencies (including httpx and Pillow) and normal submodule imports.
    isolation = textwrap.dedent(f"""
        import sys
        from importlib.machinery import PathFinder

        class SplitPackages:
            startup_paths = frozenset(sys.path)

            @classmethod
            def find_spec(cls, fullname, path=None, target=None):
                if fullname not in {tuple(RELEASE_PLUGINS)!r}:
                    return None
                paths = [p for p in sys.path if p not in cls.startup_paths]
                spec = PathFinder.find_spec(fullname, paths, target)
                if spec is None:
                    raise ModuleNotFoundError(fullname, name=fullname)
                return spec

        sys.meta_path.insert(0, SplitPackages)
    """)
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", isolation + textwrap.dedent(script), str(root), *args],
        cwd=root, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.parametrize("first", ["public", "private", "stub", "discover"])
def test_split_module_identity_and_reload(tmp_path, first):
    plugin = tmp_path / "data/plugins/astrbot_plugin_chat_dynamics"
    shutil.copytree(ROOT / "packages/chat_dynamics/sdk", plugin / "sdk", ignore=shutil.ignore_patterns("__pycache__"))
    (plugin / "__init__.py").touch()
    run_isolated(tmp_path, """
        import sys
        from importlib import import_module, reload
        from types import SimpleNamespace
        root, tools, packages, first = sys.argv[1:]
        sys.path.insert(0, tools)
        import sdk_stub
        if first == "stub":
            assert sdk_stub.install_if_missing()
            assert not sdk_stub.install_if_missing()
            from chat_dynamics.sdk import DynamicsHub, ExtensionHandle, register_extension
            old = register_extension("test", "1")
            assert isinstance(old, ExtensionHandle) and isinstance(old.hub, DynamicsHub)
            old.register_api("GET", "/api/dynamics/test", lambda: 1)
            try:
                register_extension("test", "2", sdk_version="3.0")
            except ValueError:
                pass
            else:
                raise AssertionError("incompatible replacement accepted")
            assert not old.disposed
            new = register_extension("test", "2")
            assert old.disposed and not new.hub.routes
            sdk_stub.reset_hub()
            assert new.disposed
        sys.path.insert(0, root)
        if first == "public":
            sys.path.insert(0, packages)
            original = import_module("chat_dynamics.sdk")
        if first == "discover":
            assert not sdk_stub.install_if_missing()
        prefix = "data.plugins.astrbot_plugin_chat_dynamics"
        private = import_module(prefix + ".sdk")
        import chat_dynamics
        import chat_dynamics.sdk as sdk
        assert private is sdk is chat_dynamics.sdk
        if first == "public":
            assert original is sdk
        assert not sdk_stub.install_if_missing()
        assert {"member_preferences", "model_profiles", "tool_capabilities"} <= set(sdk.__all__)
        hub = sdk.get_hub()
        h = private.register_extension("test", "1")
        assert isinstance(h, sdk.ExtensionHandle)
        store = sdk.SQLiteStore(":memory:")
        store.init()
        prefs = private.member_preferences.MemberControls(h, store)
        prefs.update("g", "u", {"remember": False})
        private.member_preferences.bind_chronicle(h, lambda *args: None)
        profile = dict(provider_id="test", model="test", port=9000, capabilities=["text"])
        private.model_profiles.bind_profiles(h, SimpleNamespace(get_kv=lambda *args: [profile]))
        h.register_tool(private.ToolCapability("demo", "purpose", ("demo",)))
        for name in list(sys.modules):
            if name == prefix or name.startswith(prefix + "."):
                del sys.modules[name]
        assert sdk.member_preferences.get_preferences("g", "u")["remember"] is False
        assert sdk.model_profiles.profile("test")["port"] == 9000
        assert reload(sdk) is sdk
        assert import_module(prefix + ".sdk") is sdk
        assert sdk.get_hub() is hub
        for name in ("member_preferences", "model_profiles", "tool_capabilities", "hub", "usage", "types"):
            module = import_module(prefix + ".sdk." + name)
            assert module is import_module("chat_dynamics.sdk." + name) is getattr(sdk, name)
        assert isinstance(hub.tool_capabilities.snapshot()["demo"][1], sdk.ToolCapability)
        replacement = sdk.register_extension("test", "2")
        assert h.disposed and not hub.tool_capabilities.snapshot()
        for name in ("_model_profiles", "_member_controls", "_chronicle_controls"):
            assert not hasattr(hub, name)
        assert not sdk.model_profiles.get_profiles()
        assert sdk.member_preferences.get_preferences("g", "u")["remember"]
        replacement.dispose()
        store.close()
    """, str(ROOT / "tools"), str(ROOT / "packages"), first)


def test_stub_does_not_mask_missing_sdk_dependency(tmp_path):
    pkg = tmp_path / "chat_dynamics"
    pkg.mkdir()
    (pkg / "__init__.py").touch()
    (pkg / "sdk.py").write_text("import missing_dynamics_dependency\n", encoding="utf-8")
    run_isolated(tmp_path, """
        import sys
        sys.path[:0] = sys.argv[1:]
        import sdk_stub
        try:
            sdk_stub.install_if_missing()
        except ModuleNotFoundError as exc:
            assert exc.name == "missing_dynamics_dependency"
        else:
            raise AssertionError("broken Core replaced by stub")
        assert "chat_dynamics.sdk" not in sys.modules
    """, str(ROOT / "tools"))


def test_split_archives_extension_first(tmp_path):
    from tools.release_split import package_release

    result = package_release(out_dir=tmp_path / "out", skip_web_build=True)
    assert not result["errors"]
    assert set(result["packages"]) == set(RELEASE_PLUGINS.values())
    for info in result["packages"].values():
        with zipfile.ZipFile(info["zip"]) as archive:
            archive.extractall(tmp_path / "data/plugins")
    run_isolated(tmp_path, """
        import sys
        from importlib import import_module
        from pathlib import Path
        sys.path.insert(0, sys.argv[1])
        for name in reversed(sys.argv[2:]):
            plugin = import_module("data.plugins." + name + ".main")
            assert Path(plugin.__file__).is_relative_to(sys.argv[1])
        import chat_dynamics.sdk as sdk
        assert Path(sdk.__file__).is_relative_to(sys.argv[1])
        assert sdk is import_module("data.plugins.astrbot_plugin_chat_dynamics.sdk")
    """, *RELEASE_PLUGINS.values())
