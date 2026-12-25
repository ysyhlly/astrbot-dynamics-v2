"""Shared AstrBot event helpers and clock/scene synchronization utilities for Dynamics World."""

from __future__ import annotations

import base64
import inspect
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import IdleTickEvent


def derive_group_id(umo: str, metadata: dict[str, Any] | None = None) -> str:
    if isinstance(metadata, dict) and str(metadata.get("group_id") or "").strip():
        return str(metadata["group_id"]).strip()
    parts = str(umo or "").strip().split(":", 2)
    if len(parts) == 3 and parts[1].lower() in {"groupmessage", "group_message", "guildmessage"}:
        return parts[2].strip()
    return ""


class PersonaHeartbeats:
    """Collect one Core heartbeat. Keep the most recently active session per resolved persona."""

    def __init__(self) -> None:
        self.at: float | None = None
        self.pending: dict[str, IdleTickEvent] = {}
        self.done: set[str] = set()

    def collect(self, runtime: Any, event: IdleTickEvent) -> dict[str, IdleTickEvent]:
        if event.now != self.at:
            self.at = event.now
            self.pending.clear()
            self.done.clear()
        pid = runtime._resolve_event_persona(event.persona_id)
        prev = self.pending.get(pid)
        if prev is None or (event.umo and (not prev.umo or event.idle_seconds < prev.idle_seconds)):
            self.pending[pid] = event
        if event.metadata.get("idle_batch_end") is False:
            return {}
        ticks, self.pending = self.pending, {}
        # A session never supplies a room, last activity or reading target to another persona.
        # Unbound personas still settle from their own saved interaction time.
        if not event.umo or "idle_batch_end" in event.metadata:
            known = runtime._target_personas(event.persona_id)
            if "default" not in known and "default" in ticks and not ticks["default"].umo:
                ticks.pop("default")
            for other in known:
                ticks.setdefault(other, IdleTickEvent(persona_id=other, now=event.now))
        fresh = {p: t for p, t in ticks.items() if p not in self.done}
        self.done.update(fresh)
        return fresh


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


def _is_valid_host_persona(persona_mgr: Any, pid: str) -> bool:
    if not pid or pid == "[%None]":
        return False
    if persona_mgr is None:
        return True
    getter = getattr(persona_mgr, "get_persona_v3_by_id", None)
    if callable(getter):
        try:
            return getter(pid) is not None
        except Exception:
            pass
    v3_list = getattr(persona_mgr, "personas_v3", None)
    if isinstance(v3_list, list) and v3_list:
        return any(isinstance(p, dict) and str(p.get("name") or "") == pid for p in v3_list)
    p_list = getattr(persona_mgr, "personas", None)
    if isinstance(p_list, list) and p_list:
        return any(str(getattr(p, "persona_id", "") or "") == pid for p in p_list)
    return True


async def resolve_world_event_meta(
    context: Any, event: Any, derive_gid: Any
) -> tuple[str, str, str, str, bool, str, bool]:
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    gid = derive_gid(umo)
    sid = str(event.get_sender_id() or "").strip() if callable(getattr(event, "get_sender_id", None)) else ""
    sname = (str(event.get_sender_name() or "").strip() if callable(getattr(event, "get_sender_name", None)) else "") or "群友"
    pid = str(getattr(event, "persona_id", "") or getattr(event, "active_persona_id", "") or "").strip()
    if pid == "[%None]":
        pid = ""
    if not pid and context is not None:
        persona_mgr = getattr(context, "persona_manager", None)
        conv_mgr = getattr(context, "conversation_manager", None)
        if conv_mgr is not None and umo:
            try:
                get_cid = getattr(conv_mgr, "get_curr_conversation_id", None)
                get_conv = getattr(conv_mgr, "get_conversation", None)
                if callable(get_cid) and callable(get_conv):
                    cid = await _maybe_await(get_cid(umo))
                    if cid:
                        conv = await _maybe_await(get_conv(umo, cid))
                        if conv is not None:
                            cand = str(getattr(conv, "persona_id", "") or "").strip()
                            if _is_valid_host_persona(persona_mgr, cand):
                                pid = cand
            except Exception:
                pass
        if not pid and persona_mgr is not None:
            try:
                get_def = getattr(persona_mgr, "get_default_persona_v3", None)
                if callable(get_def):
                    dp = await _maybe_await(get_def(umo=umo))
                    if isinstance(dp, dict):
                        pid = str(dp.get("name") or dp.get("persona_id") or "").strip()
            except Exception:
                pass
        if not pid:
            prov_mgr = getattr(context, "provider_manager", None)
            sel = getattr(prov_mgr, "selected_default_persona", None)
            if isinstance(sel, dict):
                pid = str(sel.get("name") or sel.get("persona_id") or "").strip()
    is_admin = (
        bool(fn())
        if callable(fn := getattr(event, "is_admin", None))
        else (str(getattr(event, "role", "admin")).lower() == "admin" if hasattr(event, "role") else True)
    )
    return umo, gid, sid, sname, bool(gid), pid, is_admin


def suppress_llm(event: Any) -> None:
    if callable(fn := getattr(event, "should_call_llm", None)):
        fn(True)
    elif hasattr(event, "call_llm"):
        event.call_llm = True


def stop_event(event: Any) -> None:
    suppress_llm(event)
    if callable(stop := getattr(event, "stop_event", None)):
        stop()


def cmd_plain(event: Any, text: str) -> Any:
    suppress_llm(event)
    return event.plain_result(text)


def snapshot_reply(event: Any, res: dict[str, Any], data_dir: Path) -> Any:
    suppress_llm(event)
    text = str(res.get("text") or "随手拍生成失败。")
    snap = res.get("snapshot") if isinstance(res.get("snapshot"), dict) else (res.get("postcard") if isinstance(res.get("postcard"), dict) else {})
    file_path = str(snap.get("file_path") or "").strip()
    data_url = str(snap.get("data_url") or "").strip()
    if res.get("ok") and snap.get("renderer") == "visual_media":
        try:
            from astrbot.api.message_components import Image, Plain  # type: ignore

            if file_path and Path(file_path).is_file():
                return event.chain_result([Image.fromFileSystem(file_path), Plain(f"\n{text}")])
            if data_url.startswith("data:image/") and ";base64," in data_url:
                header = data_url.split(";", 1)[0].lower()
                ext = ".jpg" if header in {"data:image/jpeg", "data:image/jpg"} else (
                    ".webp" if header == "data:image/webp" else (
                        ".gif" if header == "data:image/gif" else ".png"
                    )
                )
                cache_dir = data_dir / "snapshot_cache"
                cache_dir.mkdir(parents=True, exist_ok=True)
                img_path = cache_dir / f"{snap.get('postcard_id', 'latest')}{ext}"
                img_path.write_bytes(base64.b64decode(data_url.split(",", 1)[1]))
                cached_files = [p for p in cache_dir.iterdir() if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}]
                for stale in sorted(cached_files, key=lambda p: p.stat().st_mtime, reverse=True)[12:]:
                    stale.unlink(missing_ok=True)
                return event.chain_result([Image.fromFileSystem(str(img_path)), Plain(f"\n{text}")])
        except Exception:
            pass
    return event.plain_result(text)


postcard_reply = snapshot_reply


def strip_cmd_prefix(event: Any) -> str:
    parts = str(getattr(event, "message_str", "") or "").strip().split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def collect_schedule_context(geo_weather: Any, subsystems: Any, persona_id: str) -> dict[str, Any]:
    """Gather cached geography, ecology, and active resident names for clock/schedule generation."""
    geo_getter = getattr(geo_weather, "get_geo_cached", None)
    geo = geo_getter(persona_id) if callable(geo_getter) else geo_weather.get_map(persona_id)
    pois_fn = getattr(geo_weather, "list_nearby_pois", None)
    nearby_pois = pois_fn(persona_id, limit=8) if callable(pois_fn) else []
    eco = subsystems.get_ecology(persona_id)
    res_bundle = subsystems.get_residents_bundle(persona_id)
    active_residents = [
        str(r.get("name") or "").strip()
        for r in (res_bundle.get("residents") or [])
        if isinstance(r, dict) and r.get("enabled") and str(r.get("name") or "").strip()
    ]
    return {
        "nearby_pois": nearby_pois,
        "city_name": str(geo.get("city") or "").strip(),
        "ecology_enabled": bool(eco.get("enabled", False)),
        "active_residents": active_residents,
    }


def sync_scene_with_clock(
    scenes: Any, geo_weather: Any, persona_id: str, clock_state: Any, *, now: float
) -> None:
    """Keep home/outing scene state synchronized with the active daily plan slot."""
    sync_fn = getattr(scenes, "sync_with_clock_slot", None)
    if not callable(sync_fn):
        return
    place_id = ""
    is_outing = False
    for slot in (clock_state.daily_plan or []):
        if not isinstance(slot, dict):
            continue
        if float(slot.get("start") or 0.0) <= now < float(slot.get("end") or 0.0):
            place_id = str(slot.get("place_id") or "").strip()
            is_outing = bool(slot.get("is_outing", False))
            break
    if not is_outing and clock_state.location:
        pois_fn = getattr(geo_weather, "list_nearby_pois", None)
        if callable(pois_fn):
            for poi in pois_fn(persona_id, limit=12):
                if isinstance(poi, dict) and str(poi.get("name") or "").strip() == str(clock_state.location).strip():
                    is_outing = True
                    place_id = str(poi.get("id") or "")
                    break
    sync_fn(
        persona_id,
        location_label=str(clock_state.location or ""),
        activity_code=str(clock_state.activity_code or ""),
        place_id=place_id,
        is_outing=is_outing,
        now=now,
    )
