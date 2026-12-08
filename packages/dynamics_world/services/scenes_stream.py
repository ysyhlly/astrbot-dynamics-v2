"""Unified home/outing location state machine (rooms, belongings, timed actions) and SSE WorldEventBus stream."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from ..defaults import SCENE_ACTION_DURATIONS
from ..store import WorldSQLiteStore

_DEFAULT_ROOMS: dict[str, dict[str, Any]] = {
    "study": {"id": "study", "name": "书房", "items": ["手账本", "台灯", "热茶"]},
    "bedroom": {"id": "bedroom", "name": "卧室", "items": ["床", "抱枕"]},
    "living_room": {"id": "living_room", "name": "客厅", "items": ["沙发", "靠垫", "耳机"]},
    "kitchen": {"id": "kitchen", "name": "厨房", "items": ["水杯", "茶壶"]},
}

_ROOM_NAME_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("卧室", "床", "睡"), "bedroom"),
    (("厨房", "餐厅", "餐桌", "早饭", "午饭", "晚饭", "做饭", "料理"), "kitchen"),
    (("客厅", "窗边", "沙发", "阳台", "玄关"), "living_room"),
    (("书房", "书桌", "电脑", "写作", "阅读"), "study"),
)

_ACTIVITY_ROOM_MAP: dict[str, str] = {
    "sleeping": "bedroom",
    "eating": "kitchen",
    "writing": "study",
    "reading": "study",
    "gaming": "study",
    "resting": "living_room",
    "chores": "living_room",
    "idle": "living_room",
}


def _default_scene(persona_id: str) -> dict[str, Any]:
    rooms = {k: {"id": v["id"], "name": v["name"], "items": list(v["items"])} for k, v in _DEFAULT_ROOMS.items()}
    return {
        "persona_id": persona_id,
        "revision": 1,
        "location_mode": "home",
        "current_room": "study",
        "active_place_id": "home",
        "active_place_name": "家里",
        "rooms": rooms,
        "carrying": [],
        "keepsakes": [],
        "active_action": None,
        "updated_at": time.time(),
    }


def _normalize_scene(persona_id: str, raw: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw, dict):
        return _default_scene(persona_id), True
    changed = False
    raw_rooms = raw.get("rooms") if isinstance(raw.get("rooms"), dict) else {}
    rooms: dict[str, dict[str, Any]] = {}
    for rid, defaults in _DEFAULT_ROOMS.items():
        if isinstance(raw_rooms.get(rid), dict):
            r = raw_rooms[rid]
            rooms[rid] = {
                "id": rid,
                "name": str(r.get("name") or defaults["name"]),
                "items": [str(x) for x in (r.get("items") or []) if str(x).strip()],
            }
        else:
            rooms[rid] = {"id": defaults["id"], "name": defaults["name"], "items": list(defaults["items"])}
            changed = True
    for rid, r in raw_rooms.items():
        if rid not in rooms and isinstance(r, dict):
            rooms[str(rid)] = {
                "id": str(r.get("id") or rid),
                "name": str(r.get("name") or rid),
                "items": [str(x) for x in (r.get("items") or []) if str(x).strip()],
            }
    loc_mode = str(raw.get("location_mode") or "home").strip()
    if loc_mode not in {"home", "outing"}:
        loc_mode = "home"
        changed = True
    cur_room = str(raw.get("current_room") or "study").strip()
    if cur_room not in rooms:
        cur_room = "study"
        changed = True
    active_place_id = str(raw.get("active_place_id") or ("home" if loc_mode == "home" else "outing")).strip() or "home"
    active_place_name = str(raw.get("active_place_name") or ("家里" if loc_mode == "home" else "外出中")).strip() or "家里"
    if "location_mode" not in raw or "active_place_id" not in raw or "active_place_name" not in raw:
        changed = True
    state = {
        "persona_id": persona_id,
        "revision": int(raw.get("revision") or 1),
        "location_mode": loc_mode,
        "current_room": cur_room,
        "active_place_id": active_place_id,
        "active_place_name": active_place_name,
        "rooms": rooms,
        "carrying": [str(x) for x in (raw.get("carrying") or []) if str(x).strip()],
        "keepsakes": list(raw.get("keepsakes") or []) if isinstance(raw.get("keepsakes"), list) else [],
        "active_action": raw.get("active_action") if isinstance(raw.get("active_action"), dict) else None,
        "updated_at": float(raw.get("updated_at") or time.time()),
    }
    for extra_key, extra_val in raw.items():
        if extra_key not in state and not str(extra_key).endswith("_style"):
            state[extra_key] = extra_val
    return state, changed


def _resolve_room_id(target: str, rooms: dict[str, dict[str, Any]]) -> str:
    clean = str(target or "").strip()
    if not clean:
        return ""
    if clean in rooms:
        return clean
    low = clean.lower()
    for rid, rinfo in rooms.items():
        rname = str(rinfo.get("name") or "").strip() if isinstance(rinfo, dict) else ""
        if rid.lower() == low or (rname and (rname == clean or rname.lower() == low)):
            return rid
    for keywords, rid in _ROOM_NAME_HINTS:
        if rid in rooms and any(k in clean for k in keywords):
            return rid
    return ""


def _infer_room(location_label: str, activity_code: str, rooms: dict[str, dict[str, Any]], fallback: str = "study") -> str:
    label = str(location_label or "").strip()
    for rid, rinfo in rooms.items():
        rname = str(rinfo.get("name") or "")
        if label and (label == rid or (rname and rname in label)):
            return rid
    for keywords, rid in _ROOM_NAME_HINTS:
        if any(k in label for k in keywords) and rid in rooms:
            return rid
    mapped = _ACTIVITY_ROOM_MAP.get(str(activity_code or "").strip(), "")
    if mapped and mapped in rooms:
        return mapped
    return fallback if fallback in rooms else "study"


class WorldEventBus:
    """In-memory pub/sub with bounded ring buffer for incremental polling (`since_seq`) and SSE delta streaming."""

    def __init__(self, *, max_subscribers: int = 24, max_history: int = 100) -> None:
        self._max = max(1, max_subscribers)
        self._max_history = max(10, max_history)
        self._seq: dict[str, int] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._subs: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}

    def latest_seq(self, persona_id: str) -> int:
        return self._seq.get(persona_id, 0)

    def poll_events(self, persona_id: str, *, since_seq: int = 0) -> tuple[int, list[dict[str, Any]]]:
        cur_seq = self._seq.get(persona_id, 0)
        events = [e for e in self._history.get(persona_id, []) if int(e["seq"]) > int(since_seq)]
        return cur_seq, events

    def publish(self, persona_id: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        seq = self._seq.get(persona_id, 0) + 1
        self._seq[persona_id] = seq
        msg = {"seq": seq, "type": event_type, "persona_id": persona_id, "ts": time.time(), "data": payload}
        hist = self._history.setdefault(persona_id, [])
        hist.append(msg)
        if len(hist) > self._max_history:
            del hist[: len(hist) - self._max_history]
        for q in list(self._subs.get(persona_id, [])):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass
        return msg

    async def subscribe(self, persona_id: str, *, max_events: int | None = None, heartbeat_seconds: float = 18.0) -> AsyncIterator[str]:
        bucket = self._subs.setdefault(persona_id, [])
        if len(bucket) >= self._max:
            raise RuntimeError("World stream subscriber limit reached")
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        bucket.append(q)
        sent = 0
        try:
            yield f"event: hello\ndata: {json.dumps({'persona_id': persona_id, 'ts': time.time()})}\n\n"
            while max_events is None or sent < max_events:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=heartbeat_seconds)
                    sent += 1
                    yield f"event: {msg['type']}\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield f": heartbeat {int(time.time())}\n\n"
        finally:
            if q in bucket:
                bucket.remove(q)


class SceneService:
    """Unified home/outing space state machine: rooms, belongings, timed actions, and stream notifications."""

    def __init__(self, store: WorldSQLiteStore, bus: WorldEventBus | None = None, **_compat: Any) -> None:
        self.store = store
        self.bus = bus or WorldEventBus()

    def get_scene(self, persona_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        raw = self.store.get_scene(persona_id)
        state, changed = _normalize_scene(persona_id, raw)
        active = state.get("active_action")
        if isinstance(active, dict) and float(active.get("ends_at") or 0) <= ts:
            state["active_action"] = None
            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = ts
            changed = True
        if raw is None or changed:
            self.store.save_scene(persona_id, state["revision"], state)
        return state

    def sync_with_clock_slot(
        self,
        persona_id: str,
        *,
        location_label: str,
        activity_code: str = "",
        place_id: str = "",
        is_outing: bool = False,
        now: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Keep room / outing mode strictly consistent with the active persona clock slot."""
        ts = time.time() if now is None else float(now)
        state = self.get_scene(persona_id, now=ts)
        manual_until = float(state.get("manual_override_until") or 0.0)
        if not force and manual_until > ts:
            return state
        if manual_until and manual_until <= ts:
            state.pop("manual_override_until", None)
        clean_label = str(location_label or "").strip()[:60]
        clean_pid = str(place_id or "").strip()[:60]
        outing_flag = bool(is_outing) or (bool(clean_pid) and clean_pid != "home") or activity_code == "walking"

        prev_sig = (state["location_mode"], state["current_room"], state["active_place_id"], state["active_place_name"])
        if outing_flag:
            state["location_mode"] = "outing"
            state["active_place_id"] = clean_pid or "outing"
            state["active_place_name"] = clean_label or "外出中"
        else:
            state["location_mode"] = "home"
            state["active_place_id"] = "home"
            state["active_place_name"] = "家里"
            state["current_room"] = _infer_room(clean_label, activity_code, state["rooms"], fallback=state["current_room"])

        new_sig = (state["location_mode"], state["current_room"], state["active_place_id"], state["active_place_name"])
        if new_sig != prev_sig:
            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = ts
            self.store.save_scene(persona_id, state["revision"], state)
            self.bus.publish(persona_id, "scene.sync", {
                "location_mode": state["location_mode"],
                "current_room": state["current_room"],
                "active_place_id": state["active_place_id"],
                "active_place_name": state["active_place_name"],
                "revision": state["revision"],
            })
        return state

    def perform_action(
        self,
        persona_id: str,
        *,
        kind: str,
        target: str = "",
        place_id: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        if kind not in SCENE_ACTION_DURATIONS:
            raise ValueError(f"未知场景动作：{kind}")
        state = self.get_scene(persona_id, now=ts)
        rooms = state.get("rooms") or {}
        clean_target = str(target or "").strip()[:60]
        clean_pid = str(place_id or "").strip()[:60]

        if kind == "enter":
            resolved = _resolve_room_id(clean_target, rooms)
            if not resolved:
                avail = "、".join(str(v.get("name") or k) for k, v in rooms.items() if isinstance(v, dict))
                raise ValueError(f"房间不存在：{clean_target}（可选：{avail}）")
            state["location_mode"] = "home"
            state["active_place_id"] = "home"
            state["active_place_name"] = "家里"
            state["current_room"] = resolved
            state["manual_override_until"] = ts + 1800.0
        elif kind == "depart":
            state["location_mode"] = "outing"
            state["active_place_id"] = clean_pid or clean_target or "outing"
            state["active_place_name"] = clean_target or clean_pid or "外出中"
            state["manual_override_until"] = ts + 1800.0
        elif kind == "return_home":
            state["location_mode"] = "home"
            state["active_place_id"] = "home"
            state["active_place_name"] = "家里"
            resolved = _resolve_room_id(clean_target, rooms)
            if resolved:
                state["current_room"] = resolved
            elif "living_room" in rooms:
                state["current_room"] = "living_room"
            state["manual_override_until"] = ts + 1800.0
        elif kind == "take":
            room_items = rooms.get(state["current_room"], {}).get("items", [])
            if clean_target not in room_items:
                raise ValueError(f"当前房间没有物品：{clean_target}")
            room_items.remove(clean_target)
            state.setdefault("carrying", []).append(clean_target)
        elif kind == "put":
            carrying = state.setdefault("carrying", [])
            if clean_target not in carrying:
                raise ValueError(f"未携带物品：{clean_target}")
            carrying.remove(clean_target)
            rooms.setdefault(state["current_room"], {"id": state["current_room"], "name": state["current_room"], "items": []})["items"].append(clean_target)

        dur = SCENE_ACTION_DURATIONS[kind]
        state["active_action"] = {
            "kind": kind,
            "target": clean_target,
            "place_id": clean_pid,
            "started_at": ts,
            "ends_at": ts + dur,
        }
        state["revision"] = int(state.get("revision", 1)) + 1
        state["updated_at"] = ts
        self.store.save_scene(persona_id, state["revision"], state)
        self.bus.publish(persona_id, "scene.action", {
            "kind": kind,
            "target": clean_target,
            "location_mode": state["location_mode"],
            "active_place_name": state["active_place_name"],
            "revision": state["revision"],
        })
        return state

    def add_keepsake(self, persona_id: str, *, title: str, note: str = "") -> dict[str, Any]:
        clean = str(title or "").strip()[:60]
        if not clean:
            raise ValueError("纪念品标题不能为空")
        state = self.get_scene(persona_id)
        keepsakes = state.setdefault("keepsakes", [])
        keepsakes.append({"title": clean, "note": str(note or "").strip()[:200], "created_at": time.time()})
        state["keepsakes"] = keepsakes[-24:]
        state["revision"] = int(state.get("revision", 1)) + 1
        state["updated_at"] = time.time()
        self.store.save_scene(persona_id, state["revision"], state)
        self.bus.publish(persona_id, "scene.keepsake", {"title": clean})
        return state

    def delete_keepsake(self, persona_id: str, *, title: str = "", index: int | None = None) -> dict[str, Any]:
        state = self.get_scene(persona_id)
        keepsakes = list(state.get("keepsakes") or [])
        if index is not None and 0 <= int(index) < len(keepsakes):
            keepsakes.pop(int(index))
        elif title:
            keepsakes = [k for k in keepsakes if str(k.get("title") or "") != title]
        state["keepsakes"] = keepsakes
        state["revision"] = int(state.get("revision", 1)) + 1
        state["updated_at"] = time.time()
        self.store.save_scene(persona_id, state["revision"], state)
        self.bus.publish(persona_id, "scene.keepsake_removed", {"title": title, "index": index})
        return state
