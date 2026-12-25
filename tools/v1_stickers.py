"""Relocate only local files belonging to the v1 sticker library."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from .v1_common import _dumps, _open_ro, _safe_int, _tables, _to_epoch

_PLUGIN = "astrbot_plugin_visual_media"
_FORMATS = {".jpg", ".jpeg", ".png", ".apng", ".webp", ".gif", ".bmp", ".avif", ".tiff", ".tif"}


def _source_file(raw: str, plugin: Path, db_dir: Path) -> Path | None:
    normalized = raw.replace("\\", "/")
    if not normalized or normalized.startswith("//") or "://" in normalized or "\0" in normalized:
        return None
    path = Path(normalized)
    if ".." in path.parts or path.suffix.lower() not in _FORMATS:
        return None
    if path.is_absolute() and path.is_relative_to(plugin):
        candidates = [path]
    elif _PLUGIN in path.parts:
        # An absolute v1 path can refer to the old host. Rebase only the
        # suffix after this plugin's own directory, never read that host path.
        relative = Path(*path.parts[path.parts.index(_PLUGIN) + 1:])
        candidates = [plugin / relative]
    elif path.anchor or ":" in normalized:
        return None
    else:
        candidates = [plugin / path, plugin / "memes" / path, db_dir / path]
    for candidate in candidates:
        if not candidate.is_relative_to(plugin):
            continue
        resolved = candidate.resolve()
        if resolved.is_relative_to(plugin) and resolved.is_file() and resolved.stat().st_size:
            return resolved
    return None


def _digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _copy_original(source: Path, target: Path, *, dry_run: bool) -> None:
    if dry_run:
        with source.open("rb") as stream:
            stream.read(1)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    # Never replace an existing asset. A failed transfer must not leave a
    # truncated file that a later import could mistake for a complete one.
    with source.open("rb") as stream:
        output = target.open("xb")
        try:
            with output:
                shutil.copyfileobj(stream, output)
        except BaseException:
            target.unlink(missing_ok=True)
            raise


class StickerImport:
    def __init__(self, source_root: Path, emoji_db: Path, target_db: Path, stats: dict[str, Any]):
        relative = emoji_db.relative_to(source_root)
        if relative.parts[0] == "plugin_data":
            self.plugin = (source_root / "plugin_data" / _PLUGIN).resolve()
        elif relative.parts[0] == "visual_media":
            self.plugin = (source_root / "visual_media").resolve()
        else:
            self.plugin = source_root.resolve()
        self.db_dir = emoji_db.parent.resolve()
        if not self.plugin.is_relative_to(source_root.resolve()) or not self.db_dir.is_relative_to(self.plugin):
            raise ValueError("Sticker library is outside its source directory")
        self.directory = (target_db.parent / "stickers").resolve()
        if not self.directory.is_relative_to(target_db.parent.resolve()):
            raise ValueError("Sticker destination is outside its plugin directory")
        self.stats = stats
        self.by_sha: dict[str, tuple[str, str]] = {}
        self.ids: set[str] = set()
        self.planned: set[Path] = set()
        self.created: list[Path] = []
        self.missing: set[str] = set()
        if target_db.exists():
            with _open_ro(target_db) as conn:
                if "stickers" in _tables(conn):
                    for sid, sha, path in conn.execute("SELECT sticker_id,sha256,file_path FROM stickers"):
                        self.by_sha[sha] = (sid, path)
                        self.ids.add(sid)

    @contextmanager
    def batch(self, store: Any) -> Iterator[sqlite3.Connection | None]:
        """Roll back only files created by the failing SQLite batch."""
        self.created.clear()
        try:
            with store.transaction() if store is not None else nullcontext() as dst:
                yield dst
        except BaseException:
            for target in self.created:
                target.unlink(missing_ok=True)
            raise

    def _destination(self, source: Path, sha: str, dry_run: bool) -> Path:
        # Hash the source identifier too. Legacy hashes need not be safe file names.
        stem = "v1_" + hashlib.sha256(sha.encode()).hexdigest()[:32]
        suffix = source.suffix.lower()
        target = self.directory / (stem + suffix)
        if target.is_symlink() or target.exists():
            digest = _digest(source)
            if not target.is_symlink() and target.is_file() and _digest(target) == digest:
                return target
            target = self.directory / f"{stem}_{digest[:16]}{suffix}"
            if target.is_symlink() or target.exists():
                if not target.is_symlink() and target.is_file() and _digest(target) == digest:
                    return target
                raise FileExistsError("Refusing to overwrite a different sticker file")
        if target not in self.planned:
            _copy_original(source, target, dry_run=dry_run)
            if not dry_run:
                self.created.append(target)
            self.planned.add(target)
            self.stats["sticker_files_copied"] += 1
        return target

    def import_row(self, dst: sqlite3.Connection | None, data: dict, tags: list, scenes: list) -> None:
        raw = str(data.get("path") or "")
        sha = str(data.get("hash") or hashlib.sha256(raw.encode()).hexdigest())
        sid = sha[:16]
        collision_id = "v1_" + hashlib.sha256(sha.encode()).hexdigest()
        prior = self.by_sha.get(sha)
        if prior:
            sid, old_path = prior
            # Only repair the previous importer's own missing or source-relative
            # references. Never replace a v2 path, review status, tags or scope.
            if sid not in (sha[:16], collision_id):
                self.stats["skipped_duplicates"] += 1
                return
            if old_path and old_path != raw:
                old = Path(old_path)
                recoverable = (old.parent == self.directory and old.name.startswith(collision_id[:35])
                               and old not in self.planned and not old.is_file())
                if not recoverable:
                    self.stats["skipped_duplicates"] += 1
                    return
        elif sid in self.ids:
            sid = collision_id
            if sid in self.ids:
                self.stats["skipped_duplicates"] += 1
                return

        source = _source_file(raw, self.plugin, self.db_dir)
        if source is None:
            # Retain metadata and a stable ID, with no path that could resolve
            # against an unrelated working directory on the destination host.
            self.missing.add(sha)
            path = ""
        else:
            self.missing.discard(sha)
            path = str(self._destination(source, sha, dst is None))
        self.stats["sticker_files_missing"] = len(self.missing)
        if prior:
            if not path or prior[1] == path:
                self.stats["skipped_duplicates"] += 1
                return
            if dst is not None:
                dst.execute("UPDATE stickers SET file_path=? WHERE sticker_id=? AND sha256=? AND file_path=?",
                            (path, sid, sha, prior[1]))
            self.by_sha[sha] = (sid, path)
            self.stats["sticker_paths_repaired"] += 1
            return

        now = time.time()
        values = (
            sid, sha, str(data.get("phash") or ""), path, str(data.get("category") or "general"),
            str(data.get("desc") or ""), str(data.get("overlay_text") or ""), _dumps(tags), _dumps(scenes),
            str(data.get("emotions_json") or "[]"), str(data.get("character") or ""),
            str(data.get("scope_mode") or "public"), str(data.get("origin_target") or ""),
            _safe_int(data.get("width"), 0), _safe_int(data.get("height"), 0),
            str(data.get("format") or ""), source.stat().st_size if source else _safe_int(data.get("bytes"), 0),
            _safe_int(data.get("is_favorite"), 0), _safe_int(data.get("use_count"), 0),
            _to_epoch(data.get("last_used_at"), 0.0), _to_epoch(data.get("created_at"), now), now,
        )
        if dst is not None:
            dst.execute("""
                INSERT INTO stickers(
                    sticker_id, sha256, phash, file_path, category, description, overlay_text,
                    tags_json, scenes_json, emotions_json, character, scope_mode, origin_scope,
                    width, height, img_format, byte_size, is_favorite, use_count, last_used_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, values)
        self.by_sha[sha] = (sid, path)
        self.ids.add(sid)
        self.stats["stickers"] += 1
