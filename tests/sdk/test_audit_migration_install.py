"""A split plugin must be tested without the wheel, even in a shared interpreter (R14)."""

import runpy
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("case", ["public", "private", "stub", "discover", "broken", "extension_first"])
def test_split_sdk_ignores_installed_distribution_but_keeps_dependencies(tmp_path, monkeypatch, case):
    compat = runpy.run_path(str(Path(__file__).with_name("test_install_compat.py")))
    site = tmp_path / "site-packages"
    wheel = site / "chat_dynamics"
    wheel.mkdir(parents=True)
    (wheel / "__init__.py").touch()
    shutil.copytree(compat["ROOT"] / "packages/chat_dynamics/sdk", wheel / "sdk",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (site / "standalone_dependency.py").write_text("value = 12", encoding="utf-8")

    # Simulate the interpreter's site-packages before the isolated harness takes control.
    run = subprocess.run

    def with_wheel(command, **kwargs):
        command = list(command)
        index = command.index("-c") + 1
        command[index] = f"import sys\nsys.path.insert(0, {str(site)!r})\n" + command[index]
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", with_wheel)
    compat["run_isolated"](tmp_path, """
        import standalone_dependency
        assert standalone_dependency.value == 12
    """)
    if case == "extension_first":
        compat["test_split_archives_extension_first"](tmp_path)
    elif case == "broken":
        compat["test_stub_does_not_mask_missing_sdk_dependency"](tmp_path)
    else:
        compat["test_split_module_identity_and_reload"](tmp_path, case)
