"""Offline sticker relocation and recovery of index-only v1 imports (R06)."""

import base64
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.migrate_v1_to_v2 import _target_db_path, migrate_all
from visual_media.services.commands import reply_result
from visual_media.store import VisualStore

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def _run(source, target, layout):
    before, existing = _snapshot(source), _snapshot(target)
    kwargs = {"domains": ("visual",), "astrbot_layout": layout}
    preview = migrate_all(source, target, dry_run=True, **kwargs)["domains"]["visual"]
    assert existing == _snapshot(target)
    result = migrate_all(source, target, **kwargs)["domains"]["visual"]
    assert result == preview
    assert before == _snapshot(source)
    assert "memes" not in json.dumps(result)
    return result


def _seed(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE emoji(path TEXT PRIMARY KEY, hash TEXT, scope_mode TEXT, origin_target TEXT, desc TEXT)")
        db.executemany("INSERT INTO emoji VALUES (?, ?, 'group', 'test:GroupMessage:34', 'v1')", rows)
        db.executescript("""
            CREATE TABLE emoji_tag(path TEXT, tag TEXT);
            INSERT INTO emoji_tag VALUES ('memes/a.png', 'smile');
        """)


@pytest.mark.parametrize("layout", [False, True])
def test_plugin_relative_and_relocated_paths_missing_and_later_repair(tmp_path, layout):
    source, target = tmp_path / "v1", tmp_path / "v2"
    plugin = source / ("plugin_data/astrbot_plugin_visual_media" if layout else "visual_media")
    db = plugin / ("memes/cache/emoji.db" if layout else "memes/emoji.db")
    _seed(db, [
        ("memes/a.png", "a1"),
        (str(plugin / "memes/b.png"), "b2"),
        ("/old/data/plugin_data/astrbot_plugin_visual_media/memes/c.gif", "c3"),
        ("memes/missing.png", "m4"),
        ("memes/tag.png", "a1"),
    ])
    data = {"a1": PNG, "b2": PNG + b"second", "c3": b"GIF89a-mock"}
    for name, content in zip(("a.png", "b.png", "c.gif"), data.values(), strict=True):
        (plugin / "memes" / name).write_bytes(content)
    (plugin / "memes/tag.png").write_bytes(PNG)
    target_db = _target_db_path(target, "visual", layout)
    for run in range(2):
        report = _run(source, target, layout)
        assert report["stickers"] == (4 if not run else 0)  # retained metadata, including missing images
        assert report["sticker_files_copied"] == (3 if not run else 0)
        assert report["sticker_files_missing"] == 1
        with closing(VisualStore(target_db)) as store:
            store.init()
            assert len(store.all_stickers()) == 4
            for key, payload in data.items():
                item = store.get_sticker(key)
                assert item.scope_mode == "group" and item.origin_scope == "test:GroupMessage:34"
                assert Path(item.file_path).is_relative_to(target_db.parent / "stickers")
                event = SimpleNamespace(image_result=lambda path: Path(path).read_bytes(), plain_result=str)
                assert reply_result(event, {"image_path": item.file_path}) == payload
            assert store.get_sticker("a1").tags == ["smile"]
            assert not store.get_sticker("m4").file_path
    (plugin / "memes/missing.png").write_bytes(PNG + b"recovered")
    result = _run(source, target, layout)
    assert result["stickers"] == result["sticker_files_missing"] == 0
    assert result["sticker_files_copied"] == result["sticker_paths_repaired"] == 1
    with closing(VisualStore(target_db)) as store:
        store.init()
        assert len(store.all_stickers()) == 4
        assert Path(store.get_sticker("m4").file_path).read_bytes() == PNG + b"recovered"
    assert len(list((target_db.parent / "stickers").rglob("*.*"))) == 4


def test_repairs_legacy_index_only_without_overwriting_native_or_following_external_refs(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    plugin = source / "visual_media"
    _seed(plugin / "emoji.db", [("memes/a.png", "a"), ("memes/b.png", "b"),
                                ("../unrelated.png", "c"), ("memes/d.png", "d")])
    (plugin / "memes").mkdir()
    (source / "unrelated.png").write_bytes(b"not-a-sticker")
    for name in ("a", "b", "d"):
        (plugin / f"memes/{name}.png").write_bytes(PNG + name.encode())
    target_db = _target_db_path(target, "visual", False)
    native = target_db.parent / "stickers/native.png"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"keep")
    with closing(VisualStore(target_db)) as store:
        store.init()
        store.executemany("""
            INSERT INTO stickers(sticker_id,sha256,file_path,description,scope_mode,created_at,updated_at)
            VALUES (?,?,?,'v2','pending',10,20)
        """, [("a", "a", "memes/a.png"), ("b", "b", str(native))])
    result = _run(source, target, False)
    assert result["sticker_paths_repaired"] == 1
    assert result["sticker_files_missing"] == 1
    assert result["sticker_files_copied"] == 2
    with closing(VisualStore(target_db)) as store:
        store.init()
        assert Path(store.get_sticker("a").file_path).read_bytes() == PNG + b"a"
        assert store.get_sticker("a").description == "v2" and store.get_sticker("a").scope_mode == "pending"
        assert store.get_sticker("b").file_path == str(native) and native.read_bytes() == b"keep"
        assert not store.get_sticker("c").file_path
        # An administrator has edited a migrated asset. Re-running cannot overwrite it.
        modified = Path(store.get_sticker("d").file_path)
        modified.write_bytes(b"v2")
    assert _run(source, target, False)["sticker_files_copied"] == 0
    assert modified.read_bytes() == b"v2"


def test_copy_failure_rolls_back_batch_without_removing_existing_files(tmp_path, monkeypatch):
    source, target = tmp_path / "v1", tmp_path / "v2"
    _seed(source / "emoji.db", [("a.png", "a"), ("b.png", "b")])
    (source / "a.png").write_bytes(PNG)
    (source / "b.png").write_bytes(PNG + b"second")
    db_path = _target_db_path(target, "visual", False)
    stickers = db_path.parent / "stickers"
    stickers.mkdir(parents=True)
    native = stickers / "untouched.png"
    native.write_bytes(b"original")
    copy = shutil.copyfileobj

    def interrupt_second(src, dst, *args, **kwargs):
        if Path(src.name).name == "b.png":
            dst.write(b"partial")
            raise OSError("test transfer interrupted")
        return copy(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfileobj", interrupt_second)
        with pytest.raises(OSError, match="test transfer interrupted"):
            migrate_all(source, target, domains=("visual",))
    assert list(stickers.iterdir()) == [native]
    assert native.read_bytes() == b"original"
    with closing(VisualStore(db_path)) as store:
        store.init()
        assert not store.all_stickers()
    assert _run(source, target, False)["sticker_files_copied"] == 2


def test_hash_prefix_collision_and_subsequent_missing_file_recovery(tmp_path):
    source, target = tmp_path / "v1", tmp_path / "v2"
    prefix = "shared-prefix-00"
    _seed(source / "emoji.db", [("a.png", prefix + "1"), ("b.png", prefix + "2")])
    (source / "a.png").write_bytes(PNG)
    assert _run(source, target, False)["sticker_files_missing"] == 1
    (source / "b.png").write_bytes(PNG + b"b")
    assert _run(source, target, False)["sticker_paths_repaired"] == 1
    assert _run(source, target, False)["sticker_files_copied"] == 0
    with closing(VisualStore(_target_db_path(target, "visual", False))) as store:
        store.init()
        first = store.get_sticker_by_sha256(prefix + "1")
        second = store.get_sticker_by_sha256(prefix + "2")
        assert first.sticker_id != second.sticker_id
        assert Path(first.file_path).read_bytes() == PNG
        assert Path(second.file_path).read_bytes() == PNG + b"b"
