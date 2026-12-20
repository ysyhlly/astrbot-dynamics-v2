"""An extension re-registering an existing path must invalidate the panel's build snapshot."""
from types import SimpleNamespace

from chat_dynamics.api_mount import mount_core_routes_on_astrbot
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services import release_info


def test_reload_and_rollback_refresh_existing_route_without_duplicate_mounts(tmp_path, monkeypatch):
    core = tmp_path / "chat_dynamics"
    folder = tmp_path / "game_wiki"
    folder.mkdir()
    (folder / "metadata.yaml").write_text("version: 2.0.0", encoding="utf8")
    (folder / "config_schema.json").write_text('{"groups":[{"items":[{}]}]}', encoding="utf8")
    entry = folder / "main.py"
    entry.write_text("version = 1", encoding="utf8")
    monkeypatch.setattr(release_info, "__file__", str(core / "services" / "release_info.py"))
    original = release_info.fingerprint
    scanned = []

    def spy(path):
        scanned.append(path.name)
        return original(path)

    monkeypatch.setattr(release_info, "fingerprint", spy)
    calls = []
    hub = DynamicsHub()
    host = SimpleNamespace(hub=hub, unmount=lambda: None, _mounted_astrbot_keys=set())
    ctx = SimpleNamespace(register_web_api=lambda *args: calls.append(args[0]))
    assert mount_core_routes_on_astrbot(host, ctx)

    def register():
        ext = hub.register_extension("game_wiki", "2.0.0", official=True)
        ext.register_api("GET", "/api/dynamics/wiki/info", lambda: {})

    def snapshot():
        return release_info.runtime_build()["modules"]["game_wiki"]["fingerprint"]

    release_info.runtime_build.cache_clear()
    try:
        register()
        old = snapshot()
        assert old == snapshot() and scanned == ["game_wiki"]
        entry.write_text("version = 2", encoding="utf8")
        register()
        assert old != snapshot()
        entry.write_text("version = 1", encoding="utf8")
        register()
        assert old == snapshot()
        assert len(calls) == 1
        assert scanned == ["game_wiki"] * 3
    finally:
        host._unsub_route_listener()
        release_info.runtime_build.cache_clear()
        hub.reset()
