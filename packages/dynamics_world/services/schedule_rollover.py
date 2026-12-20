"""Daily schedule rollover, real-time slot execution, physiological body settling, and optional LLM enrichment."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from chat_dynamics.sdk.model_profiles import supports as supports_local

from ..defaults import ACTIVITIES, DEFAULT_QUIET_HOURS, DEFAULT_TIMEZONE
from ..models import PersonaClockState, new_uid

_QUIET_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

_SLOT_RULES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("睡", "眠", "熄灯", "入梦"), "sleeping", "卧室", "安稳"),
    (("写作", "手稿", "构思", "修订", "草稿", "素描", "手账"), "writing", "书房", "专注"),
    (("阅读", "读书", "书架", "翻阅", "见闻", "笔记"), "reading", "书房", "沉静"),
    (("早饭", "早餐", "午饭", "午餐", "晚饭", "晚餐", "厨房", "料理", "泡茶", "花茶", "点心"), "eating", "餐厅", "惬意"),
    (("花圃", "菜畦", "浇水", "花草", "园艺", "绿植"), "chores", "阳台", "舒心"),
    (("散步", "采风", "出门", "街区", "逛", "咖啡馆", "书店", "公园", "便利店", "图书馆"), "walking", "附近街区", "轻快"),
    (("洗漱", "整理", "收拾", "打扫", "家务"), "chores", "客厅", "清爽"),
    (("游戏", "电玩", "棋"), "gaming", "书房", "兴致勃勃"),
    (("小憩", "发呆", "听风", "放松", "休息"), "resting", "客厅", "松弛"),
)


def tz_of(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def today_date_str(now: float, tz_name: str = DEFAULT_TIMEZONE) -> str:
    return datetime.fromtimestamp(float(now), tz_of(tz_name)).strftime("%Y-%m-%d")


def fmt_hhmm(ts: float, tz_name: str = DEFAULT_TIMEZONE) -> str:
    return datetime.fromtimestamp(float(ts), tz_of(tz_name)).strftime("%H:%M")


def parse_slot_ts(date_str: str, hhmm: str, tz: ZoneInfo) -> float:
    m = _HHMM_RE.match(str(hhmm or "09:00").strip())
    hour = max(0, min(23, int(m.group(1)))) if m else 9
    minute = max(0, min(59, int(m.group(2)))) if m else 0
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=tz)
    return dt.timestamp()


def _parse_quiet_window(spec: str) -> tuple[str, str] | None:
    raw = str(spec or "").strip()
    if raw.lower() in {"off", "none", "disabled"}:
        return None
    m = _QUIET_RE.match(raw or DEFAULT_QUIET_HOURS)
    if not m:
        return ("00:00", "08:00")
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        return ("00:00", "08:00")
    if h1 == h2 and m1 == m2:
        return None
    return (f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}")


def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _from_min(total: int) -> str:
    clamped = max(0, min(23 * 60 + 59, int(total)))
    return f"{clamped // 60:02d}:{clamped % 60:02d}"


def infer_slot_meta(activity: str) -> tuple[str, str, str]:
    text = str(activity or "").strip()
    for keywords, code, loc, mood in _SLOT_RULES:
        if any(k in text for k in keywords):
            return code, loc, mood
    return "resting", "书房", "平静"


def _normalize_meter(val: Any, default: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num <= 1.05:
        num *= 100.0
    return max(5.0, min(100.0, num))


def _normalize_reasons(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            txt = str(item.get("text") or item.get("reason") or item.get("kind") or "").strip()
        else:
            txt = str(item or "").strip()
        if txt and txt not in seen:
            seen.add(txt)
            out.append(txt)
    return out


def _pick_outing_poi(
    nearby_pois: list[dict[str, Any]] | None,
    *,
    is_rainy: bool,
    digest: bytes,
) -> dict[str, Any] | None:
    valid = [
        p for p in (nearby_pois or [])
        if isinstance(p, dict) and str(p.get("name") or "").strip() and str(p.get("id") or "") != "home" and str(p.get("kind") or "") != "home"
    ]
    if not valid:
        return None
    if is_rainy:
        indoor = [p for p in valid if str(p.get("kind") or "") in {"cafe", "bookstore", "library", "restaurant", "convenience"}]
        if indoor:
            valid = indoor
        else:
            return None
    return valid[digest[1] % len(valid)]


def _format_poi_outing(poi: dict[str, Any], *, resident: str = "") -> str:
    name = str(poi.get("name") or "").strip()
    kind = str(poi.get("kind") or "").strip()
    if kind == "cafe":
        base = f"去「{name}」坐一会儿喝杯咖啡"
    elif kind in {"bookstore", "library"}:
        base = f"去「{name}」逛逛翻翻书"
    elif kind == "park":
        base = f"去「{name}」慢慢散步透气"
    elif kind == "restaurant":
        base = f"去「{name}」吃点东西顺便走走"
    elif kind == "convenience":
        base = f"下楼去「{name}」顺路买点日用品与饮品"
    else:
        base = f"去「{name}」附近散步采风"
    if resident:
        base = f"{base}，顺便和{resident}聊几句"
    return base


def build_daily_plan_items(
    persona_id: str,
    date_str: str,
    *,
    tz_name: str = DEFAULT_TIMEZONE,
    quiet_hours: str = DEFAULT_QUIET_HOURS,
    active_projects: list[str] | None = None,
    book_titles: list[str] | None = None,
    weather_label: str = "",
    variant: int = 0,
    nearby_pois: list[dict[str, Any]] | None = None,
    city_name: str = "",
    ecology_enabled: bool = False,
    active_residents: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build a realistic persona-aware daily schedule for `date_str`, respecting `quiet_hours` and real POIs."""
    tz = tz_of(tz_name)
    qw = _parse_quiet_window(quiet_hours)
    proj = (active_projects or [""])[0].strip()
    book = (book_titles or [""])[0].strip()
    residents = [str(r).strip() for r in (active_residents or []) if str(r or "").strip()]
    digest = hashlib.sha256(f"{persona_id}:{date_str}:{variant}".encode()).digest()
    pick = digest[0] % 3

    is_rainy = any(w in str(weather_label or "") for w in ("雨", "雪", "雷"))
    if ecology_enabled:
        morning_routine = "在窗边整理干花并观察窗外雨景" if is_rainy else "照料阳台花草与菜畦，顺手浇水打理"
    else:
        morning_routine = "泡杯热茶，在窗边听雨整理今日计划" if is_rainy else "整理书桌与今日待办，顺手收拾房间"

    creative_slot = f"伏案续写与修订《{proj}》" if proj else ("整理随身素描本与零散灵感" if pick != 1 else "写一段今日观察随笔")
    reading_slot = f"泡一杯热茶，续读《{book}》并记笔记" if book else "翻阅书架旧书与近期见闻笔记"

    chosen_poi = _pick_outing_poi(nearby_pois, is_rainy=is_rainy, digest=digest)
    meetup_friend = residents[digest[2] % len(residents)] if (residents and digest[2] % 3 == 0) else ""
    outing_place_id = "home"
    outing_location = ""
    outing_flag = False
    if chosen_poi is not None:
        afternoon_outing = _format_poi_outing(chosen_poi, resident=meetup_friend)
        outing_place_id = str(chosen_poi.get("id") or "")
        outing_location = str(chosen_poi.get("name") or "").strip()
        outing_flag = True
    elif is_rainy:
        afternoon_outing = "窗边听雨、冲一杯热饮并画速写"
    else:
        area = f"{city_name.strip()}附近街区" if str(city_name or "").strip() else "附近街区"
        afternoon_outing = (f"去{area}慢慢散步透气", "在客厅窗边晒太阳并构思新片段", f"出门逛逛{area}的书店与咖啡馆")[pick]
        if pick in (0, 2):
            outing_location = area
            outing_flag = True
            outing_place_id = ""

    evening_slot = f"晚间润色《{proj}》的细节段落" if proj else "在台灯下整理见闻摘录与听音乐"
    lunch_slot = "用冰箱和储藏室食材准备午饭并慢慢用餐" if ecology_enabled else "简单准备午饭或点份热食慢慢享用"

    raw_slots: list[tuple[str, str, str, dict[str, Any]]] = []
    if qw is None:
        wake_min, sleep_start_min = _to_min("08:00"), 23 * 60 + 59
    else:
        q_start, q_end = qw
        qs_min, qe_min = _to_min(q_start), _to_min(q_end)
        if qs_min < qe_min:
            if qs_min > 0:
                raw_slots.append(("00:00", q_start, "深夜小憩、听风与整理灵感", {}))
            raw_slots.append((q_start, q_end, "夜间熟睡", {}))
            wake_min, sleep_start_min = qe_min, 23 * 60 + 59
        else:
            if qe_min > 0:
                raw_slots.append(("00:00", q_end, "夜间熟睡", {}))
            wake_min, sleep_start_min = qe_min, qs_min

    t_wash_end = min(wake_min + 40, 12 * 60)
    t_bf_end = min(t_wash_end + 40, 12 * 60)
    t_routine_end = min(max(10 * 60 + 30, t_bf_end + 50), 12 * 60) if t_bf_end < 11 * 60 + 30 else t_bf_end
    outing_meta: dict[str, Any] = (
        {"place_id": outing_place_id, "is_outing": True, "location": outing_location, "activity_code": "walking", "mood": "轻快"}
        if outing_flag
        else {}
    )
    day_candidates: list[tuple[int, int, str, dict[str, Any]]] = [
        (wake_min, t_wash_end, "醒来洗漱、开窗透气并整理床铺", {}),
        (t_wash_end, t_bf_end, "准备并享用温热早餐与早茶", {}),
        (t_bf_end, t_routine_end, morning_routine, {}),
        (t_routine_end, 12 * 60, creative_slot, {}),
        (12 * 60, 13 * 60, lunch_slot, {}),
        (13 * 60, 14 * 60 + 15, "午后小憩与发呆放空", {}),
        (14 * 60 + 15, 15 * 60 + 45, reading_slot, {}),
        (15 * 60 + 45, 17 * 60 + 15, afternoon_outing, outing_meta),
        (17 * 60 + 30, 18 * 60 + 30, "准备晚饭、收拾厨房并补充水分", {}),
        (19 * 60, 21 * 60, evening_slot, {}),
        (21 * 60, 22 * 60 + 45, "整理今日手账、泡杯热饮放松一下", {}),
        (
            22 * 60 + 45,
            23 * 60 + 59,
            "深夜小憩、听风与整理灵感" if qw is None else "睡前洗漱、拉好窗帘并准备入睡",
            {},
        ),
    ]
    cursor = wake_min
    for s_m, e_m, act, extra in day_candidates:
        adj_s = max(s_m, cursor)
        adj_e = min(e_m, sleep_start_min)
        if adj_e > adj_s:
            raw_slots.append((_from_min(adj_s), _from_min(adj_e), act, extra))
            cursor = adj_e
    if qw is not None and _to_min(qw[0]) > _to_min(qw[1]):
        raw_slots.append((qw[0], "23:59", "夜间熟睡", {}))

    items: list[dict[str, Any]] = []
    for idx, (s_hhmm, e_hhmm, act, extra) in enumerate(raw_slots):
        start_ts = parse_slot_ts(date_str, s_hhmm, tz)
        end_ts = parse_slot_ts(date_str, e_hhmm, tz)
        if end_ts <= start_ts:
            continue
        code, loc, mood = infer_slot_meta(act)
        is_outing = bool(extra.get("is_outing", code == "walking"))
        place_id = str(extra.get("place_id") if "place_id" in extra else ("" if is_outing else "home"))
        items.append({
            "id": f"plan_{date_str.replace('-', '')}_{idx:02d}",
            "date": date_str,
            "start": start_ts,
            "end": end_ts,
            "start_label": s_hhmm,
            "end_label": e_hhmm,
            "activity": act,
            "fact_kind": "plan",
            "activity_code": str(extra.get("activity_code") or code),
            "location": str(extra.get("location") or loc),
            "mood": str(extra.get("mood") or mood),
            "place_id": place_id,
            "is_outing": is_outing,
        })
    return items


def _merge_agenda(existing: list[dict[str, Any]], incoming: list[dict[str, Any]], *, max_items: int = 300) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for raw in (*existing, *incoming):
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("id") or "").strip() or new_uid("ag_")
        by_id[item_id] = {**raw, "id": item_id}
    ordered = sorted(by_id.values(), key=lambda x: (float(x.get("start") or 0.0), str(x.get("date") or "")))
    return ordered[-max_items:]


def rollover_daily_plan_if_needed(
    clock: PersonaClockState,
    *,
    now: float,
    active_projects: list[str] | None = None,
    book_titles: list[str] | None = None,
    weather_label: str = "",
    force: bool = False,
    nearby_pois: list[dict[str, Any]] | None = None,
    city_name: str = "",
    ecology_enabled: bool = False,
    active_residents: list[str] | None = None,
) -> bool:
    """Archive yesterday's plan into `agenda` and populate a fresh plan for today if stale or forced."""
    today = today_date_str(now, clock.timezone)
    has_today_items = bool(clock.daily_plan) and clock.plan_date == today
    if not force and has_today_items:
        return False

    prev_items = [x for x in clock.daily_plan if isinstance(x, dict)]
    if prev_items and clock.plan_date and clock.plan_date != today:
        clock.agenda = _merge_agenda(clock.agenda, prev_items, max_items=300)

    variant = int(clock.revision) + (1 if force else 0)
    fresh = build_daily_plan_items(
        clock.persona_id,
        today,
        tz_name=clock.timezone,
        quiet_hours=clock.quiet_hours,
        active_projects=active_projects,
        book_titles=book_titles,
        weather_label=weather_label,
        variant=variant,
        nearby_pois=nearby_pois,
        city_name=city_name,
        ecology_enabled=ecology_enabled,
        active_residents=active_residents,
    )
    clock.plan_date = today
    clock.daily_plan = fresh
    clock.agenda = _merge_agenda(clock.agenda, fresh, max_items=300)
    clock.revision += 1
    return True


def _append_keyframe(clock: PersonaClockState, *, now: float, weather_label: str, kind: str = "state.transition") -> None:
    entry = {
        "id": new_uid("kf_"),
        "occurred": float(now),
        "kind": kind,
        "payload": {
            "clock_label": fmt_hhmm(now, clock.timezone),
            "weather_label": str(weather_label or ""),
            "place_name": clock.location,
            "pose": clock.activity_code,
            "summary": f"{clock.activity_label}（{clock.mood}）",
        },
    }
    frames = [f for f in clock.timeline_keyframes if isinstance(f, dict)]
    frames.insert(0, entry)
    frames.sort(key=lambda f: float(f.get("occurred") or f.get("occurred_at") or 0.0), reverse=True)
    clock.timeline_keyframes = frames[:80]


def settle_body_and_active_slot(
    clock: PersonaClockState,
    *,
    now: float,
    is_quiet: bool,
    weather_label: str = "",
    rolled_over: bool = False,
) -> bool:
    """Sync active daily_plan slot (or quiet-hours sleep), settle physiological body meters, and log keyframes."""
    prev_sig = (clock.state, clock.activity_label, clock.location)
    body = dict(clock.body or {})
    energy = _normalize_meter(body.get("energy"), 80.0)
    satiety = _normalize_meter(body.get("satiety"), 65.0)
    hydration = _normalize_meter(body.get("hydration"), 70.0)
    settled_at = float(body.get("settled_at") or clock.updated_at or now)
    elapsed_hours = max(0.0, min(12.0, (float(now) - settled_at) / 3600.0))
    explicit_meal = float(body.get("explicit_meal_until") or 0.0)
    reasons: list[str] = []

    if is_quiet:
        clock.state = "sleep"
        clock.activity_code = "sleeping"
        clock.activity_label = "深夜熟睡"
        clock.location = "卧室"
        clock.outfit = "睡衣"
        clock.mood = "安稳"
        clock.summary = "夜深人静，正在卧室安稳熟睡。"
        clock.subjective_state = "夜色安静，正裹着被子沉沉熟睡，精力在一寸寸恢复。"
        if elapsed_hours > 0.0:
            energy = min(100.0, energy + 12.0 * elapsed_hours)
            satiety = max(10.0, satiety - 2.5 * elapsed_hours)
            hydration = max(15.0, hydration - 2.0 * elapsed_hours)
        reasons.append("深夜熟睡缓慢恢复精力")
    else:
        is_manual_busy = clock.state == "busy" and float(clock.busy_until or 0.0) > float(now)
        active_slot = (
            None
            if is_manual_busy
            else next(
                (s for s in clock.daily_plan if isinstance(s, dict) and float(s.get("start") or 0) <= now < float(s.get("end") or 0)),
                None,
            )
        )
        if active_slot is not None:
            act_text = str(active_slot.get("activity") or "").strip()
            code, loc, mood = infer_slot_meta(act_text)
            clock.activity_code = str(active_slot.get("activity_code") or code)
            clock.activity_label = act_text[:36] or ACTIVITIES.get(clock.activity_code, "休息")
            clock.location = str(active_slot.get("location") or loc)
            clock.mood = str(active_slot.get("mood") or mood)
            if clock.outfit == "睡衣":
                clock.outfit = "日常常服"
            clock.summary = f"正在{clock.location}{clock.activity_label}。"
            if rolled_over or prev_sig != (clock.state, clock.activity_label, clock.location) or "熟睡" in clock.subjective_state or not clock.subjective_state:
                clock.subjective_state = f"此刻在{clock.location}，正按今日节奏{clock.activity_label}，心境{clock.mood}。"
        elif clock.outfit == "睡衣":
            clock.outfit = "日常常服"

        if elapsed_hours > 0.0:
            if clock.activity_code == "eating" and explicit_meal <= now:
                satiety = min(100.0, satiety + 32.0 * elapsed_hours)
                hydration = min(100.0, hydration + 24.0 * elapsed_hours)
                energy = min(100.0, energy + 4.0 * elapsed_hours)
                reasons.append("用餐饮茶补充了饱腹与水分")
            elif clock.activity_code == "resting":
                energy = min(100.0, energy + 6.0 * elapsed_hours)
                satiety = max(10.0, satiety - 3.5 * elapsed_hours)
                hydration = max(15.0, hydration - 3.0 * elapsed_hours)
                reasons.append("短暂小憩缓解了疲倦")
            else:
                energy = max(15.0, energy - 5.5 * elapsed_hours)
                satiety = max(10.0, satiety - 5.0 * elapsed_hours)
                hydration = max(15.0, hydration - 4.5 * elapsed_hours)
                reasons.append(f"日常活动（{clock.activity_label[:16]}）消耗精力")
        else:
            reasons = _normalize_reasons(body.get("reasons")) or ["作息平稳"]

    if satiety < 25.0 and "有点饿了" not in reasons:
        reasons.append("有点饿了")
    if hydration < 30.0 and "需要补充水分" not in reasons:
        reasons.append("需要补充水分")

    clock.body = {
        "energy": round(energy, 1),
        "satiety": round(satiety, 1),
        "hydration": round(hydration, 1),
        "settled_at": float(now),
        "basis": "live_clock_tick",
        "reasons": reasons[:4],
    }

    if explicit_meal > now:
        clock.body["explicit_meal_until"] = explicit_meal
    changed = rolled_over or (prev_sig != (clock.state, clock.activity_label, clock.location))
    if changed:
        _append_keyframe(clock, now=now, weather_label=weather_label, kind="schedule.rollover" if rolled_over else "state.transition")
    return changed


async def enrich_daily_plan_with_llm(
    handle: Any,
    clock_service: Any,
    persona_id: str,
    *,
    now: float,
    card_name: str = "",
    card_desc: str = "",
    active_projects: list[str] | None = None,
    weather_label: str = "",
    recent_titles: list[str] | None = None,
    provider_id: str = "",
    timeout: float = 25.0,
    nearby_pois: list[dict[str, Any]] | None = None,
    city_name: str = "",
    ecology_enabled: bool = False,
    active_residents: list[str] | None = None,
) -> bool:
    """Optionally upgrade today's `daily_plan` using LLM in-character; returns True if applied."""
    clock = clock_service.get_state(persona_id)
    today = today_date_str(now, clock.timezone)
    qw = _parse_quiet_window(clock.quiet_hours)
    quiet_desc = f"{qw[0]}-{qw[1]}（此段为夜间熟睡）" if qw else "无固定安静时段"
    poi_list = [p for p in (nearby_pois or []) if isinstance(p, dict) and str(p.get("name") or "").strip()]
    poi_desc = "、".join(f"{p['name']}({p.get('kind', 'place')})" for p in poi_list[:8]) or "周边街区与咖啡馆"
    res_desc = "、".join(str(r).strip() for r in (active_residents or []) if str(r or "").strip()) or "无"
    hobby_note = "已开启园艺/料理爱好，可自然安排照料花草或做饭。" if ecology_enabled else "未开启园艺/种菜爱好，请勿安排院落花圃或菜畦劳作。"
    prompt = (
        f"请为角色「{card_name or persona_id}」规划 {today} 的生活日程（8~11个时段，时间连续不重叠）。\n"
        f"所在城市：{city_name or '当前城市'}｜周边真实地点池：{poi_desc}。\n"
        f"作息安静时段：{quiet_desc}。天气：{weather_label or '晴'}。\n"
        f"进行中创作：{'、'.join(active_projects or []) or '无'}｜群外亲友：{res_desc}。\n"
        f"近期动态：{'；'.join(recent_titles or []) or '平静日常'}。{hobby_note}\n"
        f"角色简介：{card_desc[:220] or '自然鲜活的普通人'}\n"
        "外出时段请自然选用上述周边真实地点名称，居家房间用书房/卧室/客厅/餐厅。\n"
        '仅输出严格 JSON：{"items": [{"start": "00:00", "end": "08:00", "activity": "夜间熟睡", "location": "卧室", "is_outing": false}, ...]}'
    )
    try:
        llm_kw: dict[str, Any] = {"system": "你是角色生活作息编排助手，只输出严格 JSON 对象。", "timeout": timeout}
        if str(provider_id or "").strip():
            llm_kw["provider_id"] = str(provider_id).strip()
            if supports_local(llm_kw["provider_id"], "structured"):
                llm_kw.update(group_sampling="world_schedule", call_type="world_schedule")
        raw = await handle.llm.chat(prompt, **llm_kw)
        txt = str(raw or "").strip()
        if m := re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", txt, re.I):
            txt = m.group(1).strip()
        if not txt.startswith("{"):
            s, e = txt.find("{"), txt.rfind("}")
            if 0 <= s < e:
                txt = txt[s : e + 1]
        parsed = json.loads(txt)
        raw_items = parsed.get("items") if isinstance(parsed, dict) else None
        if not isinstance(raw_items, list) or len(raw_items) < 4:
            return False
    except Exception:
        return False

    tz = tz_of(clock.timezone)
    built: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_items[:16]):
        if not isinstance(row, dict):
            continue
        s_hhmm = str(row.get("start") or row.get("start_label") or "").strip()
        e_hhmm = str(row.get("end") or row.get("end_label") or "").strip()
        act = str(row.get("activity") or "").strip()[:120]
        if not (_HHMM_RE.match(s_hhmm) and _HHMM_RE.match(e_hhmm) and act):
            continue
        st = parse_slot_ts(today, s_hhmm, tz)
        en = parse_slot_ts(today, e_hhmm, tz)
        if en <= st:
            continue
        code, loc, mood = infer_slot_meta(act)
        raw_loc = str(row.get("location") or "").strip()[:60]
        matched_poi = next((p for p in poi_list if str(p.get("name") or "") in act or (raw_loc and str(p.get("name") or "") in raw_loc)), None)
        is_outing = bool(row.get("is_outing")) or (matched_poi is not None) or code == "walking"
        place_id = str(matched_poi.get("id") or "") if matched_poi else ("" if is_outing else "home")
        final_loc = str(matched_poi.get("name") or raw_loc or loc) if matched_poi else (raw_loc or loc)
        built.append({
            "id": f"plan_{today.replace('-', '')}_llm_{idx:02d}",
            "date": today,
            "start": st,
            "end": en,
            "start_label": s_hhmm,
            "end_label": e_hhmm,
            "activity": act,
            "fact_kind": "plan",
            "activity_code": "walking" if matched_poi else code,
            "location": final_loc,
            "mood": mood,
            "place_id": place_id,
            "is_outing": is_outing,
        })
    if len(built) < 4:
        return False
    built.sort(key=lambda x: x["start"])
    fresh_clock = clock_service.get_state(persona_id)
    # Late background generation cannot replace a plan the persona or operator just changed.
    if fresh_clock.plan_date != clock.plan_date or fresh_clock.daily_plan != clock.daily_plan:
        return False
    fresh_clock.plan_date = today
    fresh_clock.daily_plan = built
    fresh_clock.agenda = _merge_agenda(fresh_clock.agenda, built, max_items=300)
    fresh_clock.revision += 1
    clock_service.store.save_clock(fresh_clock)
    return True
