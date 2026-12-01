"""Room scenes (rooms, belongings, timed actions, cabin style) and SSE WorldEventBus stream."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from ..defaults import CABIN_STYLES, SCENE_ACTION_DURATIONS
from ..store import WorldSQLiteStore


def _default_scene(persona_id: str) -> dict[str, Any]:
    return {
        "persona_id": persona_id,
        "revision": 1,
        "cabin_style": "cottage",
        "current_room": "study",
        "rooms": {
            "study": {"id": "study", "name": "书房", "items": ["notebook", "desk_lamp", "teacup"]},
            "bedroom": {"id": "bedroom", "name": "卧室", "items": ["bed", "blanket"]},
            "garden": {"id": "garden", "name": "庭院", "items": ["watering_can", "mailbox"]},
        },
        "carrying": [],
        "keepsakes": [],
        "active_action": None,
        "updated_at": time.time(),
    }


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
    """Manages cabin style, room scenes, timed fictional actions, keepsakes, and stream notifications."""

    def __init__(self, store: WorldSQLiteStore, bus: WorldEventBus | None = None, *, default_cabin_style: str = "cottage") -> None:
        self.store = store
        self.bus = bus or WorldEventBus()
        self.default_cabin_style = default_cabin_style if default_cabin_style in CABIN_STYLES else "cottage"

    def get_scene(self, persona_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        state = self.store.get_scene(persona_id)
        if state is None:
            state = _default_scene(persona_id)
            state["cabin_style"] = self.default_cabin_style
            self.store.save_scene(persona_id, 1, state)
        active = state.get("active_action")
        if isinstance(active, dict) and float(active.get("ends_at") or 0) <= ts:
            state["active_action"] = None
            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = ts
            self.store.save_scene(persona_id, state["revision"], state)
        return state

    def set_cabin_style(self, persona_id: str, style: str) -> dict[str, Any]:
        clean = str(style or "").strip()
        if clean not in CABIN_STYLES:
            raise ValueError(f"不支持的小屋风格：{clean}（可选：{', '.join(CABIN_STYLES)}）")
        state = self.get_scene(persona_id)
        state["cabin_style"] = clean
        state["revision"] = int(state.get("revision", 1)) + 1
        state["updated_at"] = time.time()
        self.store.save_scene(persona_id, state["revision"], state)
        self.bus.publish(persona_id, "scene.cabin_style", {"cabin_style": clean, "revision": state["revision"]})
        return state

    def perform_action(self, persona_id: str, *, kind: str, target: str = "", now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        if kind not in SCENE_ACTION_DURATIONS:
            raise ValueError(f"未知场景动作：{kind}")
        state = self.get_scene(persona_id, now=ts)
        rooms = state.get("rooms") or {}
        if kind == "enter":
            if target not in rooms:
                raise ValueError(f"房间不存在：{target}")
            state["current_room"] = target
        elif kind == "take":
            room_items = rooms.get(state["current_room"], {}).get("items", [])
            if target not in room_items:
                raise ValueError(f"当前房间没有物品：{target}")
            room_items.remove(target)
            state.setdefault("carrying", []).append(target)
        elif kind == "put":
            carrying = state.setdefault("carrying", [])
            if target not in carrying:
                raise ValueError(f"未携带物品：{target}")
            carrying.remove(target)
            rooms.setdefault(state["current_room"], {"id": state["current_room"], "name": state["current_room"], "items": []})["items"].append(target)

        dur = SCENE_ACTION_DURATIONS[kind]
        state["active_action"] = {
            "kind": kind,
            "target": target,
            "started_at": ts,
            "ends_at": ts + dur,
        }
        state["revision"] = int(state.get("revision", 1)) + 1
        state["updated_at"] = ts
        self.store.save_scene(persona_id, state["revision"], state)
        self.bus.publish(persona_id, "scene.action", {"kind": kind, "target": target, "revision": state["revision"]})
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
