"""Build receipts cover installed bytes, never unreferenced leftovers."""

import json
import zipfile

import yaml
from PIL import Image

from chat_dynamics.services import release_info


def test_d01_d08_fresh_upgrade_and_revert(tmp_path):
    from tools.release_split import package_release

    result = package_release(out_dir=tmp_path / "release", skip_web_build=True, image_host="4.30.3",
                             tested_hosts=["4.30.5", "4.30.3"])
    assert not result["errors"]
    receipt = json.loads((tmp_path / "release" / "release-manifest.json").read_text())
    assert result["build_id"] == receipt["build_id"] and len(receipt["modules"]) == 6
    for name, info in result["packages"].items():
        with zipfile.ZipFile(info["zip"]) as z:
            assert z.testzip() is None
            z.extractall(tmp_path / "plugins")
        folder = tmp_path / "plugins" / name
        metadata = yaml.safe_load((folder / "metadata.yaml").read_text(encoding="utf-8"))
        assert metadata["logo"] == "logo.png"
        assert metadata["repo"] == f"https://github.com/ysyhlly/{name}"
        assert {"cover.png", "logo.png"} <= receipt["modules"][name]["files"].keys()
        with Image.open(folder / "logo.png") as logo:
            assert logo.format == "PNG" and logo.size == (256, 256)
            logo.verify()
        meta = release_info._release(folder)
        assert meta["verified"] and meta["version"] == receipt["modules"][name]["version"]
        assert meta["build_id"] == result["build_id"] and meta["image_host"] == "4.30.3"
        entry = folder / "main.py"
        original = entry.read_bytes()
        entry.write_bytes(original + b"# changed")
        assert release_info._release(folder)["changed"] == 1
        entry.write_bytes(original)
        if name.endswith("_chat_dynamics") and (folder / "pages/dynamics/index.html").exists():
            assets = folder / "pages/dynamics/assets"
            leftover = assets / "legacy-asset.js"
            leftover.write_text("outdated", encoding="utf8")
            meta = release_info._release(folder)
            assert meta["verified"] and meta["panel"]["unreferenced"] == 1
            assert meta["panel"]["status"] == "ok" and meta["panel"]["references"] > 0
            main = assets / meta["panel"]["entry"]
            code = main.read_bytes()
            main.unlink()
            assert release_info._release(folder)["panel"]["missing"] == 1
            main.write_bytes(code)
            assert release_info._release(folder)["verified"]
