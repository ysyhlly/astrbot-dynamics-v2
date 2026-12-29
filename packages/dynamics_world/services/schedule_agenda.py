"""Keep effective schedules separate from superseded automatic plans."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..models import PersonaClockState, new_uid

Slot = dict[str, Any]
# Old generators used these IDs. Operator and plan_tomorrow IDs were plan_<12 hex digits>.
_GENERATED_ID = re.compile(r"plan_\d{8}_(?:llm_)?\d{2}")
_LEGACY_APPOINTMENT_ID = re.compile(r"plan_[a-f0-9]{12}")
_MAX_ITEMS = 300


def merge_agenda(existing: list[Slot], incoming: list[Slot], *, max_items: int = _MAX_ITEMS) -> list[Slot]:
    by_id: dict[str, Slot] = {}
    for raw in (*existing, *incoming):
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("id") or "").strip() or new_uid("ag_")
        by_id[item_id] = {**raw, "id": item_id}
    ordered = sorted(by_id.values(), key=lambda x: (float(x.get("start") or 0.0), str(x.get("date") or "")))
    return ordered[-max_items:]


def _automatic(slot: Slot) -> bool:
    if slot.get("locked") or slot.get("invitation_id") or slot.get("adjusted_by"):
        return False
    if source := slot.get("plan_source"):
        return source in ("default", "llm")
    # Old editor saves discarded the generator's activity_code, even when the ID survived.
    return bool(slot.get("activity_code") and _GENERATED_ID.fullmatch(str(slot.get("id") or "")))


def legacy_reservations_only(slots: list[Slot]) -> bool:
    """Pre-fix upserts before the first tick set plan_date even for a future appointment."""
    return bool(slots) and all(
        isinstance(s, dict) and not s.get("plan_source") and not s.get("activity_code")
        and _LEGACY_APPOINTMENT_ID.fullmatch(str(s.get("id") or ""))
        for s in slots
    )


def _superseded_ids(clock: PersonaClockState, rows: list[Slot]) -> set[str]:
    # Old IDs encode both generator and date. Only infer a replacement for a
    # complete, non-overlapping LLM plan; retain ambiguous fragments as-is.
    legacy = [s for s in rows if not s.get("plan_source") and _automatic(s)]
    model_days: dict[str, list[Slot]] = {}
    for s in legacy:
        if "_llm_" in s["id"] and s.get("date") and s.get("start") and s.get("end"):
            model_days.setdefault(s["date"], []).append(s)
    if not model_days:
        return set()
    active_ids = {s.get("id") for s in clock.daily_plan if isinstance(s, dict)}
    hidden = set()
    for date, model in model_days.items():
        if date == clock.plan_date and active_ids:
            hidden.update(s["id"] for s in legacy if s.get("date") == date and s["id"] not in active_ids)
            continue
        model.sort(key=lambda s: float(s["start"]))
        if len(model) >= 4 and all(float(s["end"]) > float(s["start"]) for s in model) and all(
            float(a["end"]) <= float(b["start"]) for a, b in zip(model, model[1:], strict=False)
        ):
            hidden.update(s["id"] for s in legacy if s.get("date") == date and "_llm_" not in s["id"])
    return hidden


def effective_agenda(clock: PersonaClockState) -> list[Slot]:
    """Read old two-generator archives without overwriting their original rows."""
    rows = [s for s in clock.agenda if isinstance(s, dict)]
    hidden = _superseded_ids(clock, rows)
    return [s for s in rows if s.get("id") not in hidden]


def _archive(clock: PersonaClockState, date: str, items: list[Slot]) -> None:
    """Keep bounded prior automatic revisions out of agenda and public clock snapshots."""
    clock.plan_versions.append({"date": date, "revision": clock.revision, "items": items})
    while sum(len(v["items"]) for v in clock.plan_versions) > _MAX_ITEMS:
        clock.plan_versions.pop(0)


def archive_legacy_day(clock: PersonaClockState, date: str) -> None:
    """Before edits, preserve evidence of a replacement even if the edit removes an LLM ID."""
    rows = [s for s in clock.agenda if isinstance(s, dict) and s.get("date") == date]
    hidden = _superseded_ids(clock, rows)
    if hidden:
        _archive(clock, date, [s for s in rows if s.get("id") in hidden])
        clock.agenda = [s for s in clock.agenda if not isinstance(s, dict) or s.get("id") not in hidden]


def _date(slot: Slot, tz: ZoneInfo) -> str:
    if slot.get("date"):
        return str(slot["date"])
    return datetime.fromtimestamp(float(slot["start"]), tz).date().isoformat() if slot.get("start") else ""


def _day_items(clock: PersonaClockState, date: str, tz: ZoneInfo) -> list[Slot]:
    archive_legacy_day(clock, date)
    active = clock.daily_plan if clock.plan_date == date else []
    # daily_plan is authoritative for this generation. An older agenda can still
    # contain IDs from both generators, as well as appointments never activated.
    rows = [
        s for s in clock.agenda
        if isinstance(s, dict) and _date(s, tz) == date and (not active or not _automatic(s))
    ]
    return merge_agenda(rows, active, max_items=len(rows) + len(active))


def _replace_day(
    clock: PersonaClockState, date: str, slots: list[Slot], tz: ZoneInfo, *, max_items: int = _MAX_ITEMS
) -> None:
    others = [s for s in clock.agenda if isinstance(s, dict) and _date(s, tz) != date]
    clock.agenda = merge_agenda(others, slots, max_items=max_items)
    if date == clock.plan_date:
        clock.daily_plan = slots


def _fill_gaps(generated: list[Slot], fixed: list[Slot], tz: ZoneInfo) -> list[Slot]:
    """Subtract half-open reservations without moving them or losing either free interval."""
    fixed.sort(key=lambda slot: float(slot.get("start") or 0))
    result = list(fixed)
    reserved_ids = {s["id"] for s in fixed}
    for slot in generated:
        if slot["id"] in reserved_ids:
            # The operator edited this very slot. Do not resurrect its original time.
            continue
        start, end = float(slot["start"]), float(slot["end"])
        cursor = start
        gaps = []
        for appointment in fixed:
            a, b = float(appointment.get("start") or 0), float(appointment.get("end") or 0)
            if a >= end:
                break
            if b <= cursor or b <= a:
                continue
            if cursor < a:
                gaps.append((cursor, a))
            cursor = b
        if cursor < end:
            gaps.append((cursor, end))
        for index, (left, right) in enumerate(gaps):
            part = dict(slot)
            if index:
                part["id"] = new_uid("plan_")
                part.setdefault("plan_source", "llm" if "_llm_" in slot["id"] else "default")
            if left != start:
                part.update(start=left, start_label=datetime.fromtimestamp(left, tz).strftime("%H:%M"))
            if right != end:
                part.update(end=right, end_label=datetime.fromtimestamp(right, tz).strftime("%H:%M"))
            result.append(part)
    return sorted(result, key=lambda s: float(s.get("start") or 0))


def reconcile_legacy_plan(clock: PersonaClockState, tz: ZoneInfo) -> None:
    """Recover reservations left only in agenda by a pre-upgrade rollover."""
    if not any(isinstance(s, dict) and not s.get("plan_source") and _automatic(s) for s in clock.daily_plan):
        return
    items = _day_items(clock, clock.plan_date, tz)
    if len(items) <= len(clock.daily_plan):
        return
    generated = [s for s in items if _automatic(s)]
    for s in generated:
        s.setdefault("plan_source", "llm" if "_llm_" in s["id"] else "default")
    fixed = [s for s in items if not _automatic(s)]
    for s in fixed:
        s.setdefault("plan_source", "appointment")
    _replace_day(clock, clock.plan_date, _fill_gaps(generated, fixed, tz), tz)
    clock.revision += 1


def rebase_appointments(clock: PersonaClockState, tz: ZoneInfo, now: float) -> None:
    """Keep completed events on their absolute timeline and future appointments at their wall time."""
    for row in [*clock.daily_plan, *clock.agenda]:
        if not isinstance(row, dict) or _automatic(row) or not row.get("start") or not row.get("end"):
            continue
        if float(row["start"]) <= now or not (row.get("date") and row.get("start_label") and row.get("end_label")):
            continue
        try:
            start, end = [datetime.strptime(f"{row['date']} {row[k]}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                          for k in ("start_label", "end_label")]
        except ValueError:
            continue
        if start.timestamp() < end.timestamp():
            row.update(start=start.timestamp(), end=end.timestamp())


def install_plan(clock: PersonaClockState, date: str, generated: list[Slot], tz: ZoneInfo) -> None:
    """Replace only this day's generated items, including on a forced or LLM replan."""
    if clock.plan_date and clock.plan_date != date and clock.daily_plan:
        previous = _day_items(clock, clock.plan_date, tz)
        _replace_day(clock, clock.plan_date, previous, tz)
    existing = _day_items(clock, date, tz)
    # An edited slot moved to a different day still owns its original ID.
    other_ids = {s.get("id") for s in clock.agenda if isinstance(s, dict) and _date(s, tz) != date}
    for slot in generated:
        if slot["id"] in other_ids:
            slot["id"] = new_uid("plan_")
    fixed = [s for s in existing if not _automatic(s)]
    for item in fixed:
        item.setdefault("plan_source", "appointment")
    slots = _fill_gaps(generated, fixed, tz)
    superseded = [s for s in existing if _automatic(s)]
    if superseded and superseded != [s for s in slots if _automatic(s)]:
        _archive(clock, date, superseded)
    clock.plan_date = date
    clock.plan_timezone = clock.timezone
    _replace_day(clock, date, slots, tz)
    clock.revision += 1


def upsert_appointment(clock: PersonaClockState, entry: Slot, tz: ZoneInfo) -> None:
    """An explicit edit owns its interval, including an edit to a generated ID."""
    date = entry["date"]
    slots = [s for s in _day_items(clock, date, tz) if s["id"] != entry["id"]]
    fixed = [s for s in slots if not _automatic(s)]
    for other in fixed:
        if float(other.get("start") or 0) < entry["end"] and float(other.get("end") or 0) > entry["start"]:
            raise ValueError("日程与已有预约重叠，请调整时间")
    updated = _fill_gaps([s for s in slots if _automatic(s)], [*fixed, entry], tz)
    if date != clock.plan_date:
        clock.daily_plan = [s for s in clock.daily_plan if s.get("id") != entry["id"]]
    _replace_day(clock, date, updated, tz, max_items=400)
