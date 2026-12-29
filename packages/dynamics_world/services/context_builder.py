"""Layered, zero-I/O world context builder for decision middleware and reply prompts."""

from __future__ import annotations

import re
import time
from typing import Any

from .geography_weather import GeographyWeatherService
from .persona_clock import PersonaClockService
from .scenes_stream import SceneService
from .subsystems import WorldSubsystemsService

_STATE_CN: dict[str, str] = {
    "awake": "清醒",
    "busy": "忙碌",
    "idle": "空闲",
    "sleep": "熟睡中",
}

_WEATHER_TRIGGER_WORDS: tuple[str, ...] = (
    "天气", "下雨", "下雪", "小雨", "大雨", "暴雨", "阴天", "晴天", "刮风",
    "大风", "多云", "温度", "气温", "好热", "好冷", "好晒", "带伞", "雨伞",
    "出门", "台风", "雾", "雪", "雨",
)

_POI_KIND_KEYWORDS: dict[str, tuple[str, ...]] = {
    "cafe": ("咖啡", "拿铁", "美式", "下午茶", "甜点"),
    "bookstore": ("书店", "买书", "看书", "书"),
    "park": ("公园", "散步", "逛逛", "遛弯", "绿地"),
    "restaurant": ("吃饭", "餐厅", "美食", "午饭", "晚饭", "宵夜", "吃啥", "吃什么"),
    "convenience": ("便利店", "零食", "饮料", "买水"),
    "mall": ("商圈", "商场", "逛街", "购物"),
    "library": ("图书馆", "自习", "借书"),
}

_OUTING_ACTIVITY_CODES: frozenset[str] = frozenset({
    "commuting", "walking", "strolling", "errands", "outing", "shopping", "cafe",
})

_ECOLOGY_EVENT_KEYWORDS: tuple[str, ...] = ("花园", "花圃", "菜畦", "浇水", "采收", "盛开")

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,6}|[a-zA-Z0-9]{3,16}")


def _extract_tokens(text: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tok in _TOKEN_RE.findall(str(text or "")):
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            out.append(low)
    return out


def _build_scan_text(trigger_text: str, history: list[dict[str, Any]] | None) -> str:
    chunks: list[str] = []
    if trigger_text and str(trigger_text).strip():
        chunks.append(str(trigger_text).strip())
    if isinstance(history, list):
        recent = history[-3:]
        for item in recent:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or item.get("text") or "").strip()
            if content:
                chunks.append(content[:200])
    return "\n".join(chunks)


def _format_weather(weather: dict[str, Any]) -> tuple[str, str]:
    cur = weather.get("current") if isinstance(weather.get("current"), dict) else {}
    label = str(cur.get("label") or "").strip()
    temp = cur.get("temperature")
    if not label:
        return "", ""
    if temp is not None and temp != "":
        try:
            temp_str = f"{round(float(temp))}°C"
        except (TypeError, ValueError):
            temp_str = f"{temp}°C"
        return label, f"{label} {temp_str}"
    return label, label


def _resolve_room_name(scene: dict[str, Any], fallback_location: str) -> str:
    cur_room = str(scene.get("current_room") or "").strip()
    rooms = scene.get("rooms") if isinstance(scene.get("rooms"), dict) else {}
    if cur_room and isinstance(rooms.get(cur_room), dict):
        name = str(rooms[cur_room].get("name") or "").strip()
        if name:
            return name
    if fallback_location and fallback_location not in {"小屋", "home"}:
        return fallback_location
    return "书房" if cur_room == "study" else (cur_room or "家里")


def _resolve_nearby_items(scene: dict[str, Any]) -> list[str]:
    carrying = [str(x).strip() for x in (scene.get("carrying") or []) if str(x or "").strip()]
    cur_room = str(scene.get("current_room") or "").strip()
    rooms = scene.get("rooms") if isinstance(scene.get("rooms"), dict) else {}
    room_objs: list[str] = []
    if cur_room and isinstance(rooms.get(cur_room), dict):
        raw_objs = rooms[cur_room].get("objects") or rooms[cur_room].get("items") or []
        if isinstance(raw_objs, list):
            for obj in raw_objs:
                if isinstance(obj, dict):
                    label = str(obj.get("name") or obj.get("title") or "").strip()
                else:
                    label = str(obj or "").strip()
                if label and label not in carrying and label not in room_objs:
                    room_objs.append(label)
    combined = carrying + room_objs
    return combined[:3]


def _format_location_display(
    *,
    location_mode: str,
    city: str,
    district: str,
    place_name: str,
) -> str:
    if location_mode != "outing":
        return place_name or "家里"
    area = "·".join(part for part in (city, district) if part)
    if area and place_name and area not in place_name:
        if city and city in place_name:
            return place_name
        return f"{area} {place_name}"
    return place_name or area or "外出中"


class WorldContextBuilder:
    """Distills unified world state into compact, zero-I/O, layered context blocks."""

    def __init__(
        self,
        *,
        clock: PersonaClockService,
        geo_weather: GeographyWeatherService,
        scenes: SceneService,
        subsystems: WorldSubsystemsService,
    ) -> None:
        self.clock = clock
        self.geo_weather = geo_weather
        self.scenes = scenes
        self.subsystems = subsystems

    def _get_geo_cached(self, persona_id: str) -> dict[str, Any]:
        getter = getattr(self.geo_weather, "get_geo_cached", None)
        if callable(getter):
            return getter(persona_id)
        return self.geo_weather.get_map(persona_id)

    def _compute_busy_hint(
        self,
        *,
        state: str,
        activity_code: str,
        activity_label: str,
        location_mode: str,
    ) -> str:
        if state == "sleep" or activity_code == "sleeping":
            return "深夜熟睡中"
        if state == "busy":
            lbl = activity_label or "处理事务"
            if location_mode == "outing":
                return f"正在外出{lbl}"
            return f"正在专注{lbl}"
        if location_mode == "outing" and activity_code in _OUTING_ACTIVITY_CODES:
            return "正在外出散步/赶路"
        return ""

    def build_decision_snapshot(
        self,
        persona_id: str,
        *,
        sender_name: str = "", umo: str = "", sender_id: str = "",
        text: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Build a compact zero-I/O world snapshot (<5ms) for `before_decision_context`."""
        ts = time.time() if now is None else float(now)
        clk = self.clock.get_state(persona_id)
        scene = self.scenes.get_scene(persona_id)
        geo = self._get_geo_cached(persona_id)
        weather, _ = self.geo_weather.get_weather_cached(persona_id, now=ts)

        location_mode = str(scene.get("location_mode") or "home").strip().lower()
        if location_mode not in {"home", "outing"}:
            location_mode = "home"
        city = str(geo.get("city") or "").strip()
        district = str(geo.get("district") or "").strip()
        if location_mode == "outing":
            location = str(scene.get("active_place_name") or clk.location or "").strip() or "外出中"
        else:
            location = _resolve_room_name(scene, clk.location)

        activity = str(clk.summary or clk.activity_label or clk.activity_code or "").strip()[:60]
        weather_label, weather_str = _format_weather(weather)
        busy_hint = self._compute_busy_hint(
            state=clk.state,
            activity_code=clk.activity_code,
            activity_label=clk.activity_label,
            location_mode=location_mode,
        )

        # Populate topic_hooks ONLY when current text or sender_name directly hits relevance.
        topic_hooks: list[str] = []
        raw_text = str(text or "").strip()
        low_text = raw_text.lower()
        clean_sender = str(sender_name or "").strip()
        clean_sender_low = clean_sender.lower()

        def _add_hook(hook: str) -> None:
            h = str(hook or "").strip()
            if h and h not in topic_hooks and len(topic_hooks) < 4:
                topic_hooks.append(h)

        # 1. Weather relevance
        if weather_label and raw_text:
            if weather_label in raw_text or any(w in raw_text for w in _WEATHER_TRIGGER_WORDS):
                _add_hook(weather_str or weather_label)

        # 2. Current location / city / nearby POIs relevance
        if raw_text:
            if location and location not in {"家里", "小屋", "外出中"} and location.lower() in low_text:
                _add_hook(location)
            elif district and district.lower() in low_text:
                _add_hook(district)
            elif city and city.lower() in low_text:
                _add_hook(city)

            places = geo.get("places") if isinstance(geo.get("places"), list) else []
            for p in places:
                if not isinstance(p, dict) or str(p.get("kind") or "") == "home":
                    continue
                pname = str(p.get("name") or "").strip()
                pkind = str(p.get("kind") or "").strip().lower()
                if not pname:
                    continue
                if pname.lower() in low_text:
                    _add_hook(pname)
                    break
                kind_kws = _POI_KIND_KEYWORDS.get(pkind, ())
                if kind_kws and any(kw in raw_text for kw in kind_kws):
                    _add_hook(pname)
                    break

        # 3. Keepsake / gift sender or title relevance
        if clean_sender or raw_text:
            matcher = getattr(self.subsystems, "match_relevant_keepsakes", None)
            if callable(matcher):
                matched_ks = matcher(persona_id, umo=umo, sender_id=sender_id, sender_name=clean_sender, text=raw_text, now=ts, limit=2)
                for ks in matched_ks:
                    title = str(ks.get("title") or "").strip()
                    ks_sender = str(ks.get("sender") or "").strip()
                    sender_hit = ks.get("match_reason") == "sender" and (
                        bool(ks.get("origin_sender")) or clean_sender_low == ks_sender.lower()
                    )
                    text_hit = bool(raw_text and title and title.lower() in low_text)
                    if sender_hit or text_hit:
                        _add_hook(f"{ks_sender}送的{title}" if ks_sender else title)

        # 4. Recent social / life events relevance
        if raw_text:
            text_tokens = _extract_tokens(raw_text)
            if text_tokens:
                eco = self.subsystems.get_ecology(persona_id)
                eco_enabled = bool(eco.get("enabled", False))
                social_fn = getattr(self.subsystems, "recent_social_events", None)
                if callable(social_fn):
                    for ev_txt in social_fn(persona_id, within_hours=36.0, now=ts)[:4]:
                        ev_low = str(ev_txt).lower()
                        if any(tok in ev_low for tok in text_tokens):
                            _add_hook(str(ev_txt)[:28])
                            break
                for ev in self.clock.list_events(persona_id, limit=6):
                    if str(ev.get("kind", "")).startswith(("autonomy.life_", "clock.transition", "horizons.read")):
                        continue
                    if (ts - float(ev.get("occurred_at") or 0.0)) > 86400.0:
                        continue
                    title = str(ev.get("title") or "").strip()
                    if not title:
                        continue
                    if not eco_enabled and any(kw in title for kw in _ECOLOGY_EVENT_KEYWORDS):
                        continue
                    if any(tok in title.lower() for tok in text_tokens):
                        _add_hook(title[:28])
                        break

        return {
            "state": clk.state,
            "activity": activity,
            "location_mode": location_mode,
            "location": location,
            "city": city,
            "weather": weather_str,
            "busy_hint": busy_hint,
            "topic_hooks": topic_hooks,
        }

    def build_reply_context_blocks(
        self,
        persona_id: str,
        *,
        sender_name: str = "", umo: str = "", sender_id: str = "",
        trigger_text: str = "",
        history: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> list[tuple[str, str]]:
        """Build layered reply context blocks: always-on `world_now` (1-2 lines) + on-demand `world_cues`."""
        ts = time.time() if now is None else float(now)
        clk = self.clock.get_state(persona_id)
        scene = self.scenes.get_scene(persona_id)
        geo = self._get_geo_cached(persona_id)
        weather, _ = self.geo_weather.get_weather_cached(persona_id, now=ts)

        state_cn = _STATE_CN.get(clk.state, clk.state or "清醒")
        location_mode = str(scene.get("location_mode") or "home").strip().lower()
        if location_mode not in {"home", "outing"}:
            location_mode = "home"
        city = str(geo.get("city") or "").strip()
        district = str(geo.get("district") or "").strip()
        _, weather_str = _format_weather(weather)
        activity = str(clk.summary or clk.activity_label or "").strip()[:50]

        # ---- Layer 1: world_now (always 1-2 compact lines) ----
        carrying = [str(x).strip() for x in (scene.get("carrying") or []) if str(x or "").strip()][:4]
        if location_mode == "outing":
            raw_place = str(scene.get("active_place_name") or clk.location or "").strip()
            loc_disp = _format_location_display(
                location_mode="outing",
                city=city,
                district=district,
                place_name=raw_place,
            )
            traffic = geo.get("traffic_hint") if isinstance(geo.get("traffic_hint"), dict) else {}
            traffic_sum = str(traffic.get("summary") or "").strip()
            traffic_ts = float(traffic.get("updated_at") or 0.0)
            traffic_part = f"（{traffic_sum}）" if (traffic_sum and (traffic_ts <= 0 or (ts - traffic_ts) <= 7200.0)) else ""
            line1_parts = [f"现在状态：{state_cn}（外出中）", f"地点：{loc_disp}{traffic_part}"]
            if activity:
                line1_parts.append(f"正在：{activity}")
            line2_parts: list[str] = []
            if carrying:
                line2_parts.append(f"随身：{'、'.join(carrying)}")
            if weather_str:
                line2_parts.append(f"天气：{weather_str}")
        else:
            room_name = _resolve_room_name(scene, clk.location)
            nearby_items = _resolve_nearby_items(scene)
            line1_parts = [f"现在状态：{state_cn}（居家·{room_name}）"]
            if activity:
                line1_parts.append(f"正在：{activity}")
            if nearby_items:
                line1_parts.append(f"手边：{'、'.join(nearby_items)}")
            line2_parts = []
            if weather_str:
                wx_prefix = f"{city} " if city else ""
                line2_parts.append(f"城市天气：{wx_prefix}{weather_str}")

        if clk.outfit:
            line2_parts.append(f"穿搭：{clk.outfit}")
        if clk.mood:
            line2_parts.append(f"心情：{clk.mood}")
        line2_parts.append("仅作背景，未问起勿提自己在干什么")

        now_lines = ["｜".join(line1_parts)]
        if line2_parts:
            now_lines.append("｜".join(line2_parts))
        blocks: list[tuple[str, str]] = [("world_now", "\n".join(now_lines))]

        # ---- Layer 2: world_cues (ONLY emitted when triggered, max 2 cues total) ----
        scan_text = _build_scan_text(trigger_text, history)
        cues: list[str] = []

        def _push_cue(text_item: str) -> None:
            clean = str(text_item or "").strip()
            if clean and clean not in cues and len(cues) < 2:
                cues.append(clean)

        # 2a. Matched keepsakes (sender match, text keyword match, or newly received within 48h)
        matcher = getattr(self.subsystems, "match_relevant_keepsakes", None)
        if callable(matcher):
            matched_ks = matcher(persona_id, umo=umo, sender_id=sender_id, sender_name=sender_name, text=scan_text, now=ts, limit=2)
            for ks in matched_ks:
                title = str(ks.get("title") or "").strip()
                if not title:
                    continue
                ks_sender = str(ks.get("sender") or "").strip()
                ks_summary = str(ks.get("summary") or ks.get("note") or "").strip()[:36]
                if ks_sender:
                    cue = f"手边正用着{ks_sender}送的「{title}」"
                else:
                    cue = f"手边放着「{title}」"
                if ks_summary and ks_summary not in cue and f"由 {ks_sender}" not in ks_summary:
                    cue += f"（{ks_summary}）"
                _push_cue(cue)

        # 2b. Recent social events (friends/colleagues/neighbors encounters)
        if len(cues) < 2:
            social_fn = getattr(self.subsystems, "recent_social_events", None)
            if callable(social_fn):
                for ev_txt in social_fn(persona_id, within_hours=36.0, now=ts):
                    _push_cue(ev_txt)
                    if len(cues) >= 2:
                        break

        # 2c. Recent ecology highlights (STRICTLY only if ecology.enabled is True!)
        eco = self.subsystems.get_ecology(persona_id)
        eco_enabled = bool(eco.get("enabled", False))
        if len(cues) < 2 and eco_enabled:
            eco_fn = getattr(self.subsystems, "recent_ecology_highlights", None)
            if callable(eco_fn):
                for hl in eco_fn(persona_id, within_hours=24.0, now=ts):
                    _push_cue(hl)
                    if len(cues) >= 2:
                        break

        # 2d. Recent notable life events (within 24h)
        if len(cues) < 2:
            for ev in self.clock.list_events(persona_id, limit=6):
                occurred = float(ev.get("occurred_at") or 0.0)
                if occurred <= 0 or (ts - occurred) > 86400.0:
                    continue
                kind = str(ev.get("kind") or "").strip().lower()
                if kind.startswith("autonomy.life_") or kind in {"clock.tick", "clock.transition", "persona.changed", "system", "horizons.read"}:
                    continue
                title = str(ev.get("title") or "").strip()
                if not title:
                    continue
                if not eco_enabled and any(kw in title for kw in _ECOLOGY_EVENT_KEYWORDS):
                    continue
                detail = str(ev.get("detail") or "").strip()[:48]
                _push_cue(f"近期小事：{title}" + (f"（{detail}）" if detail else ""))
                if len(cues) >= 2:
                    break

        if cues:
            cues.append("以上为你的日常背景，仅在被问起或话题直接相关时自然带出，不要主动播报状态或汇报自己在干什么。")
            blocks.append(("world_cues", "\n".join(cues)))

        return blocks
