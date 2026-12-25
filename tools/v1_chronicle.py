"""Offline group history import. Event IDs are local to their source and scope."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from .v1_common import _claim, _dumps, _ensure_ledger, _loads, _safe_float, _safe_int, _tables, _to_epoch

Stats = dict[str, Any]


def _event_ids(dst: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], int | None]:
    if "_v1_chronicle_events" not in tables:
        return {}
    # Keep the claim when an administrator has deleted an imported event.
    # Only an extant event in the same scope can receive a hide.
    return {(r[0], r[1]): r[2] for r in dst.execute("""
        SELECT m.umo, m.source_id, e.id FROM _v1_chronicle_events m
        LEFT JOIN chronicle_events e ON e.id=m.target_id AND e.umo=m.umo
    """)}


def _event_sequence(dst: sqlite3.Connection, tables: set[str]) -> int:
    high = 0
    if "chronicle_events" in tables:
        high = dst.execute("SELECT COALESCE(MAX(id),0) FROM chronicle_events").fetchone()[0]
    if "sqlite_sequence" in tables:
        seq = dst.execute("SELECT seq FROM sqlite_sequence WHERE name='chronicle_events'").fetchone()
        if seq:
            high = max(high, seq[0])
    return high


def _events(src, dst, tables, ledger, mapped, stats, dry_run):
    high = _event_sequence(dst, tables) if dry_run else 0
    if not dry_run:
        dst.execute("""
            CREATE TABLE IF NOT EXISTS _v1_chronicle_events(
                umo TEXT NOT NULL, source_id TEXT NOT NULL, target_id INTEGER NOT NULL UNIQUE,
                PRIMARY KEY(umo, source_id)
            )
        """)
    for row in src.execute("SELECT * FROM events"):
        data = dict(row)
        umo = str(data.get("umo") or "default")
        source_id = str(data.get("id"))
        key = (umo, source_id)
        # Older importers recorded only this unscoped claim. Its numeric ID
        # cannot tell us which target row was inserted.
        if key in mapped or f"v1_chron_ev:{source_id}" in ledger:
            stats["skipped_duplicates"] += 1
            continue
        payload = _loads(data.get("payload"), {})
        ts = _to_epoch(data.get("event_at") or data.get("updated"))
        status = str(data.get("status") or "admitted").lower()
        values = (
            umo, str(payload.get("kind") or "moment"),
            str(payload.get("title") or payload.get("summary") or f"Event {source_id}"),
            str(payload.get("detail") or payload.get("text") or ""),
            _safe_int(payload.get("importance"), 1), _dumps(payload.get("participants") or []),
            {"approved": "admitted", "merged": "archived"}.get(status, status), ts, ts,
        )
        if dry_run:
            high += 1
            mapped[key] = high
        else:
            cursor = dst.execute("""
                INSERT INTO chronicle_events(
                    umo, kind, title, detail, importance, participants_json, status, event_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, values)
            mapped[key] = cursor.lastrowid
            dst.execute("INSERT INTO _v1_chronicle_events(umo,source_id,target_id) VALUES (?,?,?)",
                        (*key, cursor.lastrowid))
        stats["chronicle_events"] += 1


def _hides(src, dst, tables, mapped, stats, dry_run):
    existing = set()
    if "privacy_hides" in tables:
        existing = {tuple(r) for r in dst.execute("SELECT umo,target_type,target_id FROM privacy_hides")}
    for row in src.execute("SELECT * FROM hides"):
        data = dict(row)
        umo = str(data.get("umo") or "default")
        if data.get("event_id") not in (None, ""):
            event_id = mapped.get((umo, str(data["event_id"])))
            if event_id is None:
                stats["unresolved_event_hides"] += 1
                continue
            key = (umo, "event", str(event_id))
        else:
            member = str(data.get("uid") or "")
            if not member:
                continue
            key = (umo, "member", member)
        if key in existing:
            stats["skipped_duplicates"] += 1
            continue
        if not dry_run:
            dst.execute("INSERT INTO privacy_hides(umo,target_type,target_id,created_at) VALUES (?,?,?,?)",
                        (*key, time.time()))
        existing.add(key)
        stats["privacy_hides"] += 1


def _reports(src, dst, tables, ledger, stats, dry_run):
    existing = set()
    if "chronicle_biographies" in tables:
        existing = {tuple(r) for r in dst.execute("SELECT umo,member_id,style FROM chronicle_biographies")}
    # Select across all reports, including different batches and unordered ISO
    # dates. A v1 biography has no proof of a later v2 privacy revision.
    candidates: dict[tuple[str, str, str], tuple[float, str, tuple]] = {}
    for index, row in enumerate(src.execute("SELECT * FROM reports"), 1):
        data = dict(row)
        claim = f"v1_chron_rep:{data.get('id')}"
        if claim in ledger:
            stats["skipped_duplicates"] += 1
            continue
        ledger.add(claim)
        if not dry_run:
            _claim(dst, claim)
        entry = _loads(data.get("entry"), {})
        umo = str(data.get("umo") or "default")
        if isinstance(entry.get("biographies"), list):
            created = _to_epoch(data.get("created"), 0.0)
            for bio in entry["biographies"]:
                if not isinstance(bio, dict):
                    continue
                member = str(bio.get("sender_id") or bio.get("member_id") or "").strip()
                text = str(bio.get("text") or bio.get("content") or "").strip()
                if not member or not text:
                    continue
                key = (umo, member, str(bio.get("style") or "official"))
                if key in existing:
                    stats["skipped_duplicates"] += 1
                    continue
                ts = _to_epoch(bio.get("updated_at"), created)
                values = (*key, str(bio.get("sender_name") or bio.get("member_name") or member),
                          str(bio.get("tier") or "小传"), _safe_int(bio.get("points"), 10),
                          _safe_int(bio.get("event_count"), 1), _safe_float(bio.get("span_days"), 0.0), text, ts)
                if key in candidates:
                    stats["skipped_duplicates"] += 1
                if key not in candidates or (ts, claim) > candidates[key][:2]:
                    candidates[key] = (ts, claim, values)
        else:
            ts = _to_epoch(data.get("created"))
            values = (umo, _safe_int(entry.get("volume_no") or index, index),
                      str(entry.get("title") or data.get("cache_key") or f"Volume {index}"),
                      _to_epoch(entry.get("period_start"), ts), _to_epoch(entry.get("period_end"), ts),
                      str(entry.get("style") or "official"), str(entry.get("content") or data.get("entry") or ""), ts)
            if not dry_run:
                dst.execute("""
                    INSERT INTO chronicle_volumes(
                        umo, volume_no, title, period_start, period_end, style, content, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, values)
            stats["chronicle_volumes"] += 1
    if not dry_run:
        dst.executemany("""
            INSERT INTO chronicle_biographies(
                umo, member_id, style, member_name, tier, points, event_count, span_days, content, updated_at,
                privacy_revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(umo, member_id, style) DO NOTHING
        """, (item[2] for item in candidates.values()))
    stats["chronicle_biographies"] += len(candidates)


def migrate_history(
    src: sqlite3.Connection, source_tables: set[str], dst: sqlite3.Connection, stats: Stats, *, dry_run: bool,
) -> None:
    """Keep event claims, the new IDs and their hides together in the caller's transaction."""
    tables = _tables(dst)
    ledger = set()
    if "_v1_migration_ledger" in tables:
        ledger = {r[0] for r in dst.execute(
            "SELECT source_key FROM _v1_migration_ledger WHERE source_key GLOB 'v1_chron_*'"
        )}
    elif not dry_run:
        _ensure_ledger(dst)
    mapped = _event_ids(dst, tables)
    if "events" in source_tables:
        _events(src, dst, tables, ledger, mapped, stats, dry_run)
    if "hides" in source_tables:
        _hides(src, dst, tables, mapped, stats, dry_run)
    if "reports" in source_tables:
        _reports(src, dst, tables, ledger, stats, dry_run)
