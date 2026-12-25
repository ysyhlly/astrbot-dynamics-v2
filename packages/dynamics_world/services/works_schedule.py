"""Written Creative Works, Carrier Notes, and Daily Schedule / Body / Keyframes service."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..defaults import DEFAULT_TIMEZONE
from ..models import new_uid
from ..store import WorldSQLiteStore
from .persona_clock import PersonaClockService
from .schedule_agenda import archive_legacy_day, effective_agenda, upsert_appointment
from .schedule_rollover import infer_slot_meta

_ACTIVITY_FIELDS = ("place_id", "is_outing", "location", "activity_code", "mood")


def _tz_of(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _fmt_hhmm(ts: Any, tz: ZoneInfo) -> str:
    try:
        val = float(ts)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, tz).strftime("%H:%M")
    except Exception:
        return ""


def _fmt_date(ts: Any, tz: ZoneInfo) -> str:
    try:
        val = float(ts)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, tz).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _parse_hhmm_to_ts(date_str: str, hhmm: str, tz: ZoneInfo) -> float:
    parts = str(hhmm or "09:00").strip().split(":")
    hour = max(0, min(23, int(parts[0])))
    minute = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=tz)
    return dt.timestamp()


def _edited_time(item: dict, old: dict, key: str, date: str, tz: ZoneInfo) -> float:
    """Accept a timestamp or the drawer's local time, keeping untouched values exact."""
    previous = old.get(key)
    label = item.get(f"{key}_label")
    old_label = old.get(f"{key}_label") or _fmt_hhmm(previous, tz)
    if item.get(key) and (not previous or float(item[key]) != float(previous)):
        return float(item[key])
    if previous and (not label or label == old_label) and date == (old.get("date") or _fmt_date(previous, tz)):
        return float(previous)
    fallback = "09:00" if key == "start" else "10:00"
    return _parse_hhmm_to_ts(date, str(label or old_label or fallback), tz)


def _activity_fields(activity: str, nearby_pois: list[dict[str, Any]] | None) -> dict[str, Any]:
    code, location, mood = infer_slot_meta(activity)
    named = [p for p in nearby_pois or [] if p.get("name") and p["name"] in activity and p.get("id") != "home"]
    if named:
        poi = max(named, key=lambda p: len(p["name"]))
        return {"place_id": str(poi.get("id") or ""), "is_outing": True, "location": poi["name"],
                "activity_code": "walking", "mood": "轻快"}
    return {"place_id": "" if code == "walking" else "home", "is_outing": code == "walking",
            "location": location, "activity_code": code, "mood": mood}


def _is_commitment(proj: dict[str, Any]) -> bool:
    kind = str(proj.get("kind") or "").lower()
    stage = str(proj.get("stage") or "").lower()
    pid = str(proj.get("project_id") or proj.get("id") or "")
    return kind == "commitment" or stage == "commitment" or pid.startswith(("commit_", "cmt_"))


def _normalize_body_reasons(raw: Any) -> list[str]:
    """Normalize body.reasons from v1 dict entries or plain strings into a deduplicated list[str]."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("reason") or item.get("kind") or "").strip()
        else:
            text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _extract_scene_fallback(scene: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract projects + carrier_notes from `room_scenes.scene_json` (supports both v2 migrated & raw v1 shapes)."""
    if not isinstance(scene, dict):
        return [], []
    items_map = scene.get("items") if isinstance(scene.get("items"), dict) else {}
    notes_by_ref: dict[tuple[str, str], dict[str, Any]] = {}
    all_notes: list[dict[str, Any]] = []
    seen_note_ids: set[str] = set()

    # 1. Pre-migrated `carrier_notes` list
    for raw_n in scene.get("carrier_notes") or []:
        if isinstance(raw_n, dict) and str(raw_n.get("text") or "").strip():
            nid = str(raw_n.get("id") or new_uid("note_"))
            if nid not in seen_note_ids:
                seen_note_ids.add(nid)
                all_notes.append({
                    "id": nid,
                    "carrier": str(raw_n.get("carrier") or raw_n.get("carrier_name") or "随身手账"),
                    "title": str(raw_n.get("title") or "未命名记录"),
                    "text": str(raw_n.get("text") or ""),
                    "created_at": float(raw_n.get("created_at") or 0.0),
                    "linked_project_id": str(raw_n.get("linked_project_id") or ""),
                })

    # 2. Raw v1 `items[*][notes|documents]`
    for item_id, item in items_map.items():
        if not isinstance(item, dict):
            continue
        carrier = str(item.get("name") or item.get("kind") or item_id)
        for bucket in ("notes", "documents"):
            for rec in item.get(bucket) or []:
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("id") or new_uid("rec_"))
                text = str(rec.get("text") or "")
                entry = {
                    "id": rid,
                    "carrier": carrier,
                    "title": str(rec.get("title") or "未命名记录"),
                    "text": text,
                    "created_at": float(rec.get("created_at") or rec.get("updated_at") or 0.0),
                }
                notes_by_ref[(str(item_id), rid)] = entry
                if text.strip() and rid not in seen_note_ids:
                    seen_note_ids.add(rid)
                    all_notes.append(entry)

    # 3. Raw v1 `scene["projects"]`
    fallback_projects: list[dict[str, Any]] = []
    raw_projects = scene.get("projects")
    if isinstance(raw_projects, dict):
        for pid, p in raw_projects.items():
            if not isinstance(p, dict):
                continue
            chapters: list[dict[str, Any]] = []
            carriers: list[str] = []
            for idx, ref in enumerate(p.get("records") or []):
                if not isinstance(ref, dict):
                    continue
                rec = notes_by_ref.get((str(ref.get("item_id") or ""), str(ref.get("record_id") or "")))
                if not rec:
                    continue
                if rec["carrier"] and rec["carrier"] not in carriers:
                    carriers.append(rec["carrier"])
                chapters.append({
                    "index": idx + 1,
                    "title": rec["title"],
                    "stage": str(ref.get("role") or ref.get("stage") or "draft"),
                    "carrier_name": rec["carrier"],
                    "note_id": rec["id"],
                    "text": rec["text"],
                    "created_at": rec["created_at"],
                })
            fallback_projects.append({
                "project_id": str(p.get("id") or pid),
                "title": str(p.get("title") or "未命名作品"),
                "outline": chapters[0]["text"][:400] if chapters else "",
                "status": str(p.get("status") or "active"),
                "stage": str(p.get("stage") or "draft"),
                "kind": "story",
                "carrier_name": carriers[0] if carriers else "随身素描本",
                "target_parts": int(p.get("target_parts") or max(1, len(chapters))),
                "chapters": chapters,
                "created_at": float(p.get("created_at") or 0.0),
                "updated_at": float(p.get("updated_at") or 0.0),
            })

    all_notes.sort(key=lambda n: float(n.get("created_at") or 0.0), reverse=True)
    return fallback_projects, all_notes


def _normalize_story(raw: dict[str, Any], persona_id: str) -> dict[str, Any]:
    raw_chapters = raw.get("chapters") or raw.get("chapters_json") or raw.get("parts") or []
    chapters: list[dict[str, Any]] = []
    carriers: list[str] = []
    if str(raw.get("carrier_name") or "").strip():
        carriers.append(str(raw["carrier_name"]).strip())
    for idx, ch in enumerate(raw_chapters):
        if not isinstance(ch, dict):
            continue
        text = str(ch.get("text") or "")
        cname = str(ch.get("carrier_name") or ch.get("carrier") or (carriers[0] if carriers else ""))
        if cname and cname not in carriers:
            carriers.append(cname)
        chapters.append({
            "index": int(ch.get("index") or ch.get("number") or (idx + 1)),
            "title": str(ch.get("title") or f"第{idx + 1}节"),
            "stage": str(ch.get("stage") or ("revision" if ch.get("revised") else "draft")),
            "carrier_name": cname,
            "note_id": str(ch.get("note_id") or ch.get("record_id") or ""),
            "text": text,
            "revised": bool(ch.get("revised") or str(ch.get("stage") or "") == "revision"),
            "created_at": float(ch.get("created_at") or 0.0),
        })
    outline = str(raw.get("outline") or "")
    total_chars = sum(len(c["text"]) for c in chapters) or len(outline)
    excerpt = (chapters[-1]["text"] if chapters else outline)[:280]
    return {
        "project_id": str(raw.get("project_id") or raw.get("id") or new_uid("proj_")),
        "persona_id": str(raw.get("persona_id") or persona_id),
        "title": str(raw.get("title") or "未命名作品"),
        "outline": outline,
        "status": str(raw.get("status") or "active"),
        "stage": str(raw.get("stage") or "draft"),
        "kind": str(raw.get("kind") or "story"),
        "carrier_name": carriers[0] if carriers else "随身手账",
        "target_parts": max(1, int(raw.get("target_parts") or max(1, len(chapters)))),
        "chapter_count": len(chapters),
        "total_chars": total_chars,
        "excerpt": excerpt,
        "chapters": chapters,
        "parts": chapters,
        "revision": int(raw.get("revision") or 1),
        "created_at": float(raw.get("created_at") or 0.0),
        "updated_at": float(raw.get("updated_at") or 0.0),
    }


class WorksScheduleService:
    """Serves written creative works, carrier notes, and daily schedule / agenda / body / keyframes."""

    def __init__(self, store: WorldSQLiteStore, clock_service: PersonaClockService) -> None:
        self.store = store
        self.clock_service = clock_service

    def get_works(self, persona_id: str) -> dict[str, Any]:
        db_projects = self.store.list_projects(persona_id)
        scene = self.store.get_scene(persona_id)
        scene_projects, carrier_notes = _extract_scene_fallback(scene)

        stories_by_id: dict[str, dict[str, Any]] = {}
        commitments: list[dict[str, Any]] = []
        for raw in db_projects:
            if not isinstance(raw, dict):
                continue
            if _is_commitment(raw):
                commitments.append(raw)
            else:
                norm = _normalize_story(raw, persona_id)
                stories_by_id[norm["project_id"]] = norm
        for raw in scene_projects:
            pid = str(raw.get("project_id") or "")
            if pid and pid not in stories_by_id:
                stories_by_id[pid] = _normalize_story(raw, persona_id)

        stage_rank = {"completed": 4, "ready": 3, "revision": 3, "draft": 2, "outline": 1}
        stories = sorted(
            stories_by_id.values(),
            key=lambda p: (p["total_chars"] > 0, stage_rank.get(p["stage"], 0), p["total_chars"], p["updated_at"]),
            reverse=True,
        )
        return {
            "persona_id": persona_id,
            "projects": stories,
            "commitments": commitments,
            "carrier_notes": carrier_notes,
            "works_count": len(stories),
        }

    def get_schedule(self, persona_id: str, *, date: str = "", now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clock = self.clock_service.get_state(persona_id)
        tz = _tz_of(clock.timezone)
        today_str = _fmt_date(ts, tz)

        def _format_item(raw: dict[str, Any], idx: int) -> dict[str, Any]:
            start = float(raw.get("start") or 0.0)
            end = float(raw.get("end") or 0.0)
            s_lbl = str(raw.get("start_label") or _fmt_hhmm(start, tz))
            e_lbl = str(raw.get("end_label") or _fmt_hhmm(end, tz))
            d_str = str(raw.get("date") or _fmt_date(start, tz) or clock.plan_date or today_str)
            if end > 0 and ts >= end:
                status = "past"
            elif start > 0 and end > 0 and start <= ts < end:
                status = "current"
            elif start > 0 and ts < start:
                status = "upcoming"
            else:
                status = "upcoming" if d_str > today_str else ("past" if d_str < today_str else "upcoming")
            return {
                "id": str(raw.get("id") or f"plan_{idx}"),
                "date": d_str,
                "start": start,
                "end": end,
                "start_label": s_lbl,
                "end_label": e_lbl,
                "activity": str(raw.get("activity") or ""),
                "fact_kind": str(raw.get("fact_kind") or "plan"),
                "status": status,
                **{key: raw[key] for key in _ACTIVITY_FIELDS if key in raw},
            }

        raw_plan = [x for x in clock.daily_plan if isinstance(x, dict)]
        raw_agenda = effective_agenda(clock)
        plan_items = sorted((_format_item(x, i) for i, x in enumerate(raw_plan)), key=lambda x: (x["start"], x["start_label"]))
        agenda_items = sorted((_format_item(x, i) for i, x in enumerate(raw_agenda)), key=lambda x: (x["start"], x["start_label"]))

        dates_set: set[str] = set()
        if clock.plan_date:
            dates_set.add(clock.plan_date)
        for item in (*plan_items, *agenda_items):
            if item["date"]:
                dates_set.add(item["date"])
        available_dates = sorted(dates_set, reverse=True)
        selected_date = str(date or "").strip() or clock.plan_date or (available_dates[0] if available_dates else today_str)

        if selected_date == clock.plan_date and plan_items:
            day_plan = plan_items
        else:
            day_plan = [a for a in agenda_items if a["date"] == selected_date] or ([p for p in plan_items if p["date"] == selected_date])

        filtered_agenda = [a for a in agenda_items if not date or a["date"] == selected_date][-200:]
        keyframes: list[dict[str, Any]] = []
        for kf in clock.timeline_keyframes:
            if not isinstance(kf, dict):
                continue
            occ = float(kf.get("occurred") or kf.get("occurred_at") or 0.0)
            payload = kf.get("payload") if isinstance(kf.get("payload"), dict) else kf
            keyframes.append({
                "occurred": occ,
                "date": _fmt_date(occ, tz),
                "time_label": str(payload.get("clock_label") or _fmt_hhmm(occ, tz)),
                "kind": str(kf.get("kind") or "keyframe"),
                "weather_label": str(payload.get("weather_label") or ""),
                "place_name": str(payload.get("place_name") or ""),
                "pose": str(payload.get("pose") or ""),
                "summary": str(payload.get("summary") or payload.get("activity") or ""),
            })
        keyframes.sort(key=lambda k: float(k["occurred"] or 0.0), reverse=True)
        keyframes = keyframes[:80]

        body = dict(clock.body or {})
        if body.get("basis") == "live_clock_tick":
            for key in ("energy", "satiety", "hydration"):
                if isinstance(body.get(key), float):
                    body[key] = round(body[key], 1)
        body_norm = {
            "energy": body.get("energy"),
            "satiety": body.get("satiety"),
            "hydration": body.get("hydration"),
            "reasons": _normalize_body_reasons(body.get("reasons")),
        }
        return {
            "persona_id": persona_id,
            "plan_date": clock.plan_date or selected_date,
            "selected_date": selected_date,
            "available_dates": available_dates,
            "subjective_state": clock.subjective_state,
            "body": body_norm,
            "growth": dict(clock.growth or {}),
            "daily_plan": day_plan,
            "agenda": filtered_agenda,
            "agenda_total": len(agenda_items),
            "keyframes": keyframes,
            "schedule_count": len(day_plan) or len(agenda_items),
        }

    def mutate_schedule(
        self,
        persona_id: str,
        *,
        action: str,
        item: dict[str, Any],
        weather_label: str = "",
        nearby_pois: list[dict[str, Any]] | None = None,
        city_name: str = "",
        ecology_enabled: bool = False,
        active_residents: list[str] | None = None,
    ) -> dict[str, Any]:
        if action == "regenerate":
            self.clock_service.regenerate_today_plan(
                persona_id,
                weather_label=weather_label,
                nearby_pois=nearby_pois,
                city_name=city_name,
                ecology_enabled=ecology_enabled,
                active_residents=active_residents,
            )
            return self.get_schedule(persona_id)

        clock = self.clock_service.get_state(persona_id)
        tz = _tz_of(clock.timezone)
        target_id = str(item.get("id") or "").strip()
        original = next(
            (s for s in (*clock.daily_plan, *clock.agenda)
             if target_id and isinstance(s, dict) and s.get("id") == target_id),
            {},
        )
        old_date = str(original.get("date") or _fmt_date(original.get("start"), tz))
        if old_date and (action == "delete" or (item.get("date") and item["date"] != old_date)):
            archive_legacy_day(clock, old_date)

        if action == "delete":
            clock.daily_plan = [x for x in clock.daily_plan if str(x.get("id") or "") != target_id]
            clock.agenda = [x for x in clock.agenda if str(x.get("id") or "") != target_id]
            clock.revision += 1
            self.store.save_clock(clock)
            return self.get_schedule(persona_id)

        activity = str(item.get("activity", original.get("activity")) or "").strip()
        if not activity:
            raise ValueError("日程活动内容不能为空")
        date_str = str(item.get("date") or old_date or clock.plan_date or _fmt_date(time.time(), tz))
        start = _edited_time(item, original, "start", date_str, tz)
        end = _edited_time(item, original, "end", date_str, tz)
        if end < start:
            end = start + 1800.0
        # Only an activity change invalidates the server-owned POI and activity attributes.
        if activity != str(original.get("activity") or "").strip():
            activity = activity[:160]
            original = {**original, **_activity_fields(activity, nearby_pois)}
            original.pop("project_id", None)
        entry = {
            **original,
            "id": target_id or new_uid("plan_"),
            "plan_source": "appointment",
            "date": date_str,
            "start": start,
            "end": end,
            "start_label": _fmt_hhmm(start, tz),
            "end_label": _fmt_hhmm(end, tz),
            "activity": activity,
            "fact_kind": str(item.get("fact_kind") or original.get("fact_kind") or "plan"),
        }
        upsert_appointment(clock, entry, tz)
        clock.revision += 1
        self.store.save_clock(clock)
        return self.get_schedule(persona_id, date=date_str)
