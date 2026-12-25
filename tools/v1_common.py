"""Shared SQLite and value conversions for the offline v1 migration tools."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any


@contextmanager
def _open_ro(db_path: Path) -> Iterator[sqlite3.Connection]:
    resolved = db_path.resolve()
    wal_path = resolved.with_name(resolved.name + "-wal")
    has_pending_wal = wal_path.exists() and wal_path.stat().st_size > 0
    query = "mode=ro" if has_pending_wal else "mode=ro&immutable=1"
    conn = sqlite3.connect(f"{resolved.as_uri()}?{query}", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _loads(raw: Any, default: Any) -> Any:
    expected_type: type | None = type(default) if isinstance(default, (dict, list)) else None
    fallback = default.copy() if isinstance(default, (dict, list)) else default
    if isinstance(raw, (dict, list)):
        if expected_type is not None and not isinstance(raw, expected_type):
            return fallback
        return raw
    if raw is None or raw == "":
        return fallback
    try:
        parsed = json.loads(str(raw).lstrip("\ufeff"))
    except Exception:
        return fallback
    if expected_type is not None and not isinstance(parsed, expected_type):
        return fallback
    return parsed


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _safe_float(val: Any, default: float) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _to_epoch(value: Any, default: float | None = None) -> float:
    fallback = time.time() if default is None else float(default)
    if value is None or value == "":
        return fallback
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return fallback
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback


def _normalize_persona_id(raw: Any, default: str = "default") -> str:
    """Normalize v1 JSON tuple identities like '[\"wb_natsuume_anan\",\"wb_natsuume_anan\"]|virtual'."""
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    if "|" in text and text.startswith("["):
        text = text.split("|", 1)[0].strip()
    if text.startswith("[") and text.endswith("]"):
        parsed = _loads(text, None)
        if isinstance(parsed, list):
            for item in parsed:
                cleaned = str(item or "").strip()
                if cleaned:
                    return cleaned
    if text.startswith("{") and text.endswith("}"):
        parsed = _loads(text, None)
        if isinstance(parsed, dict):
            for key in ("persona_id", "instance_id", "identity"):
                cleaned = str(parsed.get(key) or "").strip()
                if cleaned:
                    return cleaned
    return text or default


def _ensure_ledger(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS _v1_migration_ledger (source_key TEXT PRIMARY KEY, migrated_at REAL NOT NULL)")


def _claim(conn: sqlite3.Connection, key: str) -> bool:
    cur = conn.execute("INSERT OR IGNORE INTO _v1_migration_ledger(source_key, migrated_at) VALUES (?, ?)", (key, time.time()))
    return cur.rowcount > 0
