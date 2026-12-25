"""Resolve one v1 environment and the newest attributable snapshot per persona."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

from .v1_common import _dumps, _loads, _normalize_persona_id, _safe_int, _to_epoch

Record = dict[str, Any]


def _coordinates(data: Record) -> tuple[float, float] | None:
    try:
        lat = float(data.get("latitude", data.get("lat")))
        lon = float(data.get("longitude", data.get("lon", data.get("lng"))))
    except (TypeError, ValueError, OverflowError):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None


def _key_coordinates(key: str) -> tuple[float, float] | None:
    for part in key.split("|"):
        if part.count(",") == 1:
            lat, lon = part.split(",")
            pair = _coordinates({"lat": lat, "lon": lon})
            if pair:
                return pair
    return None


def _timestamp(row: Record, data: Record) -> float:
    value = row.get("updated", row.get("updated_at", data.get("updated_at")))
    ts = _to_epoch(value, 0.0)
    return ts if math.isfinite(ts) else 0.0


def _cache_key(data: Record) -> str:
    return str(data.get("cache_key") or data.get("weather_cache_key") or "").strip()


def _identities(row: Record, snapshot: Record) -> set[str]:
    return {_normalize_persona_id(record[field]) for record in (row, snapshot)
            for field in ("identity", "persona_id") if str(record.get(field) or "").strip()}


def _owner(
    row: Record, snapshot: Record, settings: dict[str, Record], known: set[str], *, allow_single: bool,
) -> str | None:
    identities = _identities(row, snapshot)
    if len(identities) > 1:
        return None
    key = _cache_key(row) or _cache_key(snapshot)
    matches: list[set[str]] = []
    if identities:
        matches.append(identities)
    if key:
        exact = {pid for pid, cfg in settings.items() if _cache_key(cfg) == key}
        if exact:
            matches.append(exact)
        key_persona = _normalize_persona_id(key, "")
        if key_persona in known:
            matches.append({key_persona})
    locations = {point for point in (_coordinates(row), _coordinates(snapshot), _key_coordinates(key)) if point}
    if len(locations) > 1:
        return None
    if locations:
        same_place = {pid for pid, cfg in settings.items() if _coordinates(cfg) in locations}
        if same_place:
            matches.append(same_place)
    if matches:
        possible = set.intersection(*matches)
    elif allow_single:
        possible = known or {"default"}
    else:
        return None
    if len(possible) != 1:
        return None
    pid = next(iter(possible))
    cfg = settings.get(pid, {})
    if key and _cache_key(cfg) and key != _cache_key(cfg):
        return None
    if locations and _coordinates(cfg) and _coordinates(cfg) not in locations:
        return None
    return pid


def weather_rows(
    src: sqlite3.Connection, tables: set[str], stats: Record,
) -> list[tuple[str, str, str, float]]:
    environments: dict[str, Record] = {}
    ranks: dict[str, tuple[int, float, str]] = {}
    if "world_environment" in tables:
        for raw in src.execute("SELECT * FROM world_environment"):
            row = dict(raw)
            pid = _normalize_persona_id(row.get("identity") or row.get("persona_id"))
            cfg = _loads(row.get("settings"), {})
            if key := _cache_key(row):
                cfg.setdefault("cache_key", key)
            rank = (_safe_int(row.get("revision"), 0), _timestamp(row, cfg), _dumps(cfg))
            if pid in ranks:
                stats["skipped_duplicates"] += 1
                if rank <= ranks[pid]:
                    continue
            ranks[pid], environments[pid] = rank, cfg

    known = set(environments)
    if "lives" in tables:
        known.update(_normalize_persona_id(r[0]) for r in src.execute("SELECT DISTINCT identity FROM lives"))
    snapshots: dict[str, tuple[tuple[float, str, str], Record]] = {}
    if "world_weather_cache" in tables:
        # An unlabelled cache is usable only in the old single-persona, single-cache layout.
        count = src.execute("SELECT COUNT(*) FROM world_weather_cache").fetchone()[0]
        for raw in src.execute("SELECT * FROM world_weather_cache"):
            row = dict(raw)
            payload = _loads(row.get("payload"), {})
            pid = _owner(row, payload, environments, known, allow_single=count == 1)
            if not pid or not payload:
                stats["unmatched_weather_snapshots"] += 1
                continue
            rank = (_timestamp(row, payload), _cache_key(row) or _cache_key(payload), _dumps(payload))
            if pid in snapshots:
                stats["skipped_duplicates"] += 1
                if rank <= snapshots[pid][0]:
                    continue
            snapshots[pid] = (rank, payload)

    result = []
    for pid in sorted(environments.keys() | snapshots.keys()):
        settings = dict(environments.get(pid, {}))
        if settings.get("mode") == "real":
            settings["mode"] = "open_meteo"
        if pid in snapshots:
            (updated, key, _), payload = snapshots[pid]
            if key:
                settings.setdefault("cache_key", key)
            settings.setdefault("mode", payload.get("mode") or "open_meteo")
            payload.setdefault("mode", settings["mode"])
            payload["updated_at"] = _to_epoch(payload.get("updated_at"), updated)
        else:
            payload = {}
            updated = ranks[pid][1]
        result.append((pid, _dumps(settings), _dumps(payload), updated))
    return result
