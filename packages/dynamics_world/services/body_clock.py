"""Integrate physiology over elapsed plan intervals, including time spent offline."""
from __future__ import annotations

from datetime import datetime, timedelta
from itertools import pairwise

from ..models import PersonaClockState


def integrate(clock: PersonaClockState, start: float, now: float, quiet: bool, meal: float,
              energy: float, satiety: float, hydration: float) -> tuple[float, float, float, str]:
    from .persona_clock import is_in_quiet_hours, parse_quiet_hours
    from .schedule_rollover import infer_slot_meta, tz_of

    start = max(start, now - 12 * 3600)
    if start >= now:
        return energy, satiety, hydration, ""
    tz = tz_of(clock.timezone)
    # Older days are archived in agenda. Give the active plan precedence.
    slots = [s for s in clock.daily_plan if isinstance(s, dict)]
    if datetime.fromtimestamp(start, tz).date() != datetime.fromtimestamp(now, tz).date():
        slots += [s for s in clock.agenda if isinstance(s, dict) and s.get("date") != clock.plan_date]
    marks = {start, now, meal, clock.busy_until}
    for s in slots:
        marks.update((float(s.get("start") or 0), float(s.get("end") or 0)))
    midnight = datetime.fromtimestamp(start, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    for day in (midnight, midnight + timedelta(days=1)):
        for minutes in (0, *(parse_quiet_hours(clock.quiet_hours) or ())):
            wall = day + timedelta(minutes=minutes)
            marks.update(wall.replace(fold=fold).timestamp() for fold in (0, 1))
    # Include an offset transition itself when the same wall clock hour repeats.
    if datetime.fromtimestamp(start, tz).utcoffset() != datetime.fromtimestamp(now, tz).utcoffset():
        marks.update(range(int(start // 60 + 1) * 60, int(now), 60))
    boundaries = sorted(m for m in marks if start <= m <= now)
    reason = ""
    activity = clock.activity_code
    for left, right in pairwise(boundaries):
        hours = (right - left) / 3600
        sleeping = is_in_quiet_hours(left, clock.quiet_hours, clock.timezone) if slots else quiet
        if sleeping:
            energy = min(100, energy + 12 * hours)
            satiety = max(10, satiety - 2.5 * hours)
            hydration = max(15, hydration - 2 * hours)
            reason = "深夜熟睡缓慢恢复精力"
            continue
        if left >= clock.busy_until:
            for slot in slots:
                if float(slot.get("start") or 0) <= left < float(slot.get("end") or 0):
                    activity = slot.get("activity_code") or infer_slot_meta(slot.get("activity", ""))[0]
                    break
        if activity == "eating" and meal <= left:
            energy = min(100, energy + 4 * hours)
            satiety = min(100, satiety + 32 * hours)
            hydration = min(100, hydration + 24 * hours)
            reason = "用餐饮茶补充了饱腹与水分"
        elif activity == "resting":
            energy = min(100, energy + 6 * hours)
            satiety = max(10, satiety - 3.5 * hours)
            hydration = max(15, hydration - 3 * hours)
            reason = "短暂小憩缓解了疲倦"
        else:
            energy = max(15, energy - 5.5 * hours)
            satiety = max(10, satiety - 5 * hours)
            hydration = max(15, hydration - 4.5 * hours)
            reason = "日常活动消耗精力"
    return energy, satiety, hydration, reason
