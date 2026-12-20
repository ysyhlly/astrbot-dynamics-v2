"""Deterministic persona-level autonomy state: boredom, social drive, curiosity, focus."""

from __future__ import annotations

import math
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

STATE_KEYS = ("boredom", "social_drive", "curiosity", "focus")
_DEFAULTS = {"boredom": 28.0, "social_drive": 36.0, "curiosity": 30.0, "focus": 40.0}
_QUIET_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-~–至]\s*(\d{1,2}):(\d{2})\s*$")
_READING_CODES = frozenset({"reading", "studying", "learning", "writing", "drawing", "creating"})
_RESTING_CODES = frozenset({"resting", "lie_down", "nap", "sleeping"})


def _clamp(value: Any, low: float = 0.0, high: float = 100.0) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return low
    if f != f:  # NaN
        return low
    return round(max(low, min(high, f)), 2)


def default_state(now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    return {**_DEFAULTS, "settled_at": ts, "reason_codes": []}


def normalize_state(raw: Any, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    data = raw if isinstance(raw, dict) else {}
    out = {k: _clamp(data.get(k, _DEFAULTS[k])) for k in STATE_KEYS}
    try:
        settled = float(data.get("settled_at") or 0.0)
    except (TypeError, ValueError):
        settled = 0.0
    out["settled_at"] = settled if settled > 0 else ts
    reasons = data.get("reason_codes")
    out["reason_codes"] = [str(x)[:60] for x in reasons][-8:] if isinstance(reasons, list) else []
    return out


def _zone(tz_name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(str(tz_name or "").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return None


def local_hour(tz_name: str, now: float) -> int:
    zone = _zone(tz_name)
    if zone is not None:
        return datetime.fromtimestamp(float(now), zone).hour
    try:
        return datetime.fromtimestamp(float(now) + 8 * 3600).hour
    except (OverflowError, OSError, ValueError):
        return 0


def in_quiet_hours(quiet_hours: str, tz_name: str, now: float) -> bool:
    match = _QUIET_RE.match(str(quiet_hours or ""))
    if not match:
        return False
    try:
        start = int(match.group(1)) * 60 + int(match.group(2))
        end = int(match.group(3)) * 60 + int(match.group(4))
    except ValueError:
        return False
    if not (0 <= start < 1440 and 0 <= end <= 1440):
        return False
    zone = _zone(tz_name)
    if zone is not None:
        local = datetime.fromtimestamp(float(now), zone)
    else:
        local = datetime.fromtimestamp(float(now) + 8 * 3600)
    minute = local.hour * 60 + local.minute
    if start == end:
        return False
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def derive_focus(clock_state: str, activity_code: str) -> float:
    state = str(clock_state or "").lower()
    code = str(activity_code or "").lower()
    if state == "sleep":
        return 5.0
    if state == "busy":
        return 85.0
    if code in _READING_CODES:
        return 70.0
    if code in _RESTING_CODES:
        return 22.0
    return 42.0


def settle_state(state: Any, *, clock: dict[str, Any], now: float) -> dict[str, Any]:
    """Advance bounded drives by elapsed time (pure, deterministic, no I/O / LLM)."""
    cur = normalize_state(state, now=now)
    elapsed_h = max(0.0, min(24.0, (float(now) - float(cur["settled_at"])) / 3600.0))
    clock_state = str(clock.get("state") or "").lower()
    code = str(clock.get("activity_code") or "").lower()
    quiet_now = bool(clock.get("quiet_now"))
    reasons: list[str] = []

    if elapsed_h <= 0.0:
        cur["focus"] = derive_focus(clock_state, code)
        return cur

    # After an intense conversation, a free afternoon can restore a desire to
    # socialize. The time constant is independent of the number of polling ticks.
    if clock_state not in {"sleep", "busy"} and not quiet_now:
        for key, baseline, hours in (("social_drive", 36.0, 3.5), ("boredom", 28.0, 4.5)):
            start = cur[key]
            if start < baseline:
                cur[key] = _clamp(baseline - (baseline - start) * math.exp(-elapsed_h / hours))

    if clock_state == "sleep" or quiet_now:
        cur["boredom"] = _clamp(cur["boredom"] - 1.5 * elapsed_h)
        cur["social_drive"] = _clamp(cur["social_drive"] - 1.5 * elapsed_h)
        cur["curiosity"] = _clamp(cur["curiosity"] - 0.3 * elapsed_h)
        reasons.append("settle:sleep")
    elif clock_state == "busy":
        cur["boredom"] = _clamp(cur["boredom"] - 2.0 * elapsed_h)
        cur["social_drive"] = _clamp(cur["social_drive"] - 1.2 * elapsed_h)
        cur["curiosity"] = _clamp(cur["curiosity"] + 0.4 * elapsed_h)
        reasons.append("settle:busy")
    elif code in _READING_CODES:
        cur["boredom"] = _clamp(cur["boredom"] - 1.6 * elapsed_h)
        cur["social_drive"] = _clamp(cur["social_drive"] + 1.0 * elapsed_h)
        cur["curiosity"] = _clamp(cur["curiosity"] - 1.4 * elapsed_h)
        reasons.append("settle:reading")
    elif code in _RESTING_CODES:
        cur["boredom"] = _clamp(cur["boredom"] + 0.6 * elapsed_h)
        cur["social_drive"] = _clamp(cur["social_drive"] + 0.6 * elapsed_h)
        cur["curiosity"] = _clamp(cur["curiosity"] + 0.4 * elapsed_h)
        reasons.append("settle:resting")
    else:
        cur["boredom"] = _clamp(cur["boredom"] + 1.8 * elapsed_h)
        cur["social_drive"] = _clamp(cur["social_drive"] + 2.2 * elapsed_h)
        cur["curiosity"] = _clamp(cur["curiosity"] + 0.8 * elapsed_h)
        reasons.append("settle:awake")

    try:
        energy = float(clock.get("energy") if clock.get("energy") is not None else 70.0)
    except (TypeError, ValueError):
        energy = 70.0
    if energy < 35.0:
        cur["social_drive"] = _clamp(cur["social_drive"] - 1.0 * elapsed_h)
        cur["boredom"] = _clamp(cur["boredom"] + 0.3 * elapsed_h)
        reasons.append("settle:low_energy")

    cur["focus"] = derive_focus(clock_state, code)
    cur["settled_at"] = float(now)
    cur["reason_codes"] = ([*cur.get("reason_codes", []), *reasons])[-8:]
    return cur


def apply_deltas(state: Any, deltas: dict[str, Any], *, now: float) -> dict[str, Any]:
    cur = normalize_state(state, now=now)
    for key in STATE_KEYS:
        if key in deltas:
            cur[key] = _clamp(cur[key] + _clamp(deltas.get(key, 0.0), -100.0, 100.0))
    cur["settled_at"] = float(now)
    return cur


def clock_summary(clock: Any, *, now: float) -> dict[str, Any]:
    """Build the small clock context that the core autonomy gate needs."""
    body = getattr(clock, "body", None)
    energy = body.get("energy") if isinstance(body, dict) else None
    quiet_hours = str(getattr(clock, "quiet_hours", "") or "")
    timezone = str(getattr(clock, "timezone", "") or "UTC")
    return {
        "state": str(getattr(clock, "state", "awake") or "awake"),
        "activity_code": str(getattr(clock, "activity_code", "") or ""),
        "activity_label": str(getattr(clock, "activity_label", "") or ""),
        "location": str(getattr(clock, "location", "") or ""),
        "mood": str(getattr(clock, "mood", "") or ""),
        "summary": str(getattr(clock, "summary", "") or "")[:200],
        "energy": energy,
        "quiet_hours": quiet_hours,
        "timezone": timezone,
        "quiet_now": in_quiet_hours(quiet_hours, timezone, now),
    }
