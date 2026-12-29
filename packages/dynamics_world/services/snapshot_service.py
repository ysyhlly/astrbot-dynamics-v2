"""Loosely-coupled life snapshot service bridging `dynamics_world` -> `visual_media` via SDK PanelRouter."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from chat_dynamics.sdk import ExtensionHandle
from chat_dynamics.sdk.growth import group_id as room_id
from chat_dynamics.sdk.growth import group_scope

from ..defaults import DEFAULT_TIMEZONE
from ..models import new_uid

logger = logging.getLogger("dynamics_world.snapshot")

VISUAL_GENERATE_PATH = "/api/dynamics/visual/generate"
VISUAL_CHARACTERS_PATH = "/api/dynamics/visual/characters"
VISUAL_JOB_PREVIEW_PATH = "/api/dynamics/visual/jobs/preview"
CORE_OUTREACH_DISPATCH_PATH = "/api/dynamics/core/outreach/dispatch"

HIGHLIGHT_KINDS: frozenset[str] = frozenset({
    "new_poi",
    "weather_shift",
    "new_gift",
    "hobby_highlight",
    "meal_cooked",
    "garden_bloom",
})

_SHOT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("desk", ("书桌", "桌面", "桌角", "电脑", "手账", "desk")),
    ("window", ("窗边", "窗外", "窗户", "阳台", "window")),
    ("street", ("街景", "街头", "路边", "外面", "公园", "咖啡", "street", "cafe")),
    ("selfie", ("自拍", "近景", "人像", "特写", "selfie", "portrait")),
    ("food", ("食物", "美食", "甜品", "咖啡杯", "料理", "茶", "food")),
    ("overview", ("全景", "整体", "房间", "overview", "wide")),
)


def parse_shot_override(shot_hint: str) -> str:
    """Parse an optional user shot hint into a normalized shot tag."""
    raw = str(shot_hint or "").strip()
    if not raw:
        return "auto"
    low = raw.lower()
    for tag, keywords in _SHOT_KEYWORDS:
        if any(k in low for k in keywords):
            return tag
    return "custom"


def strip_inline_media(record: dict[str, Any]) -> dict[str, Any]:
    """Return a storage-safe snapshot copy without bulky Base64 image blobs."""
    out = {k: v for k, v in record.items() if k != "data_base64"}
    file_path = str(out.get("file_path") or "").strip()
    raw_url = str(out.get("data_url") or "")
    if file_path or (raw_url.startswith("data:image/") and ";base64," in raw_url and len(raw_url) > 16_384):
        out["data_url"] = ""
    return out


def _guess_mime(path: Path, raw_bytes: bytes | None = None) -> str:
    if raw_bytes:
        if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw_bytes.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw_bytes.startswith(b"RIFF") and b"WEBP" in raw_bytes[:16]:
            return "image/webp"
        if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    return "image/png"


def _time_of_day_lighting(tz_name: str, is_day: bool | None, now: float | None = None) -> str:
    ts = time.time() if now is None else float(now)
    try:
        hour = datetime.fromtimestamp(ts, ZoneInfo(tz_name or DEFAULT_TIMEZONE)).hour
    except Exception:
        hour = datetime.fromtimestamp(ts).hour
    if 5 <= hour < 9:
        return "清晨柔和微光"
    if 9 <= hour < 16:
        return "自然明亮日光"
    if 16 <= hour < 19:
        return "黄昏暖金色逆光"
    if is_day is True:
        return "柔和自然日光"
    return "夜晚温馨室内暖光与城市夜景"


class SnapshotService:
    """Generates candid life snapshots via optional `visual_media` routes, with clean text_only fallback."""

    def __init__(
        self,
        handle: ExtensionHandle,
        *,
        store: Any | None = None,
        clock: Any | None = None,
        geo_weather: Any | None = None,
        scenes: Any | None = None,
        subsystems: Any | None = None,
        worldbook: Any | None = None,
    ) -> None:
        self.handle = handle
        self.store = store
        self.clock = clock
        self.geo_weather = geo_weather
        self.scenes = scenes
        self.subsystems = subsystems
        self.worldbook = worldbook

        self.snapshot_enabled: bool = True
        self.snapshot_proactive_enabled: bool = True
        self.snapshot_proactive_cooldown_seconds: float = 14400.0
        self.snapshot_cooldown_seconds: float = 180.0
        self.snapshot_character_key: str = ""

        self._proactive_last_shared: dict[str, float] = {}
        if self.store is not None:
            saved = self.store.get_internal_state("snapshot_proactive_last", {})
            if isinstance(saved, dict):
                self._proactive_last_shared = {
                    str(k): float(v) for k, v in saved.items() if isinstance(v, (int, float))
                }

    def apply_config(self, cfg: dict[str, Any]) -> None:
        if "snapshot_enabled" in cfg:
            self.snapshot_enabled = bool(cfg.get("snapshot_enabled", True))
        if "snapshot_proactive_enabled" in cfg:
            self.snapshot_proactive_enabled = bool(cfg.get("snapshot_proactive_enabled", True))
        raw_pcd = cfg.get("snapshot_proactive_cooldown_seconds")
        if raw_pcd is not None and raw_pcd != "":
            self.snapshot_proactive_cooldown_seconds = max(0.0, float(raw_pcd))
        raw_cd = cfg.get("snapshot_cooldown_seconds")
        if raw_cd is not None and raw_cd != "":
            self.snapshot_cooldown_seconds = max(0.0, float(raw_cd))
        if "snapshot_character_key" in cfg:
            self.snapshot_character_key = str(cfg.get("snapshot_character_key") or "").strip()

    def is_visual_available(self) -> bool:
        """Check loosely whether `visual_media` image generation route is registered on PanelRouter."""
        return self.handle.panel.resolve_route("POST", VISUAL_GENERATE_PATH) is not None

    def build_snapshot_prompt(
        self,
        snapshot: dict[str, Any],
        *,
        shot_hint: str = "",
        now: float | None = None,
    ) -> tuple[str, str]:
        """Build `(image_prompt, text_caption)` from unified world snapshot."""
        persona_id = str(snapshot.get("persona_id") or "default").strip()
        character = snapshot.get("character") if isinstance(snapshot.get("character"), dict) else {}
        char_name = str(character.get("name") or persona_id).strip()
        clock = snapshot.get("clock") if isinstance(snapshot.get("clock"), dict) else {}
        scene = snapshot.get("scene") if isinstance(snapshot.get("scene"), dict) else {}
        geo = snapshot.get("map") if isinstance(snapshot.get("map"), dict) else {}
        weather = snapshot.get("weather") if isinstance(snapshot.get("weather"), dict) else {}
        cur_w = weather.get("current") if isinstance(weather.get("current"), dict) else {}

        location_mode = str(scene.get("location_mode") or "home").strip().lower()
        city = str(geo.get("city") or "").strip()
        district = str(geo.get("district") or "").strip()
        rooms = scene.get("rooms") if isinstance(scene.get("rooms"), dict) else {}
        cur_room = str(scene.get("current_room") or "").strip()
        room_name = ""
        if cur_room and isinstance(rooms.get(cur_room), dict):
            room_name = str(rooms[cur_room].get("name") or "").strip()
        if not room_name:
            room_name = str(clock.get("location") or "书房").strip()

        if location_mode == "outing":
            active_place = str(scene.get("active_place_name") or clock.get("location") or "街角").strip()
            area = "".join(p for p in (city, district) if p)
            loc_phrase = f"{area}{active_place}" if (area and area not in active_place) else active_place
            setting_phrase = f"正在外出，身处{loc_phrase}"
        else:
            area = city or ""
            loc_phrase = f"{area}家中{room_name}" if area else f"家中{room_name}"
            setting_phrase = f"在家里的{room_name}"

        activity = str(clock.get("summary") or clock.get("activity_label") or "放松休息").strip()
        outfit = "穿着" + str(clock.get("outfit") or "日常便服").strip()
        mood = str(clock.get("mood") or "平静").strip()
        wx_label = str(cur_w.get("label") or "").strip()
        wx_temp = cur_w.get("temperature")
        wx_str = f"{wx_label} {round(float(wx_temp))}°C" if (wx_label and wx_temp is not None and wx_temp != "") else wx_label
        lighting = _time_of_day_lighting(str(clock.get("timezone") or DEFAULT_TIMEZONE), cur_w.get("is_day"), now=now)

        carrying = [str(x).strip() for x in (scene.get("carrying") or []) if str(x or "").strip()][:3]
        props: list[str] = list(carrying)
        extra_highlight = str(snapshot.get("highlight_text") or "").strip()
        if extra_highlight:
            props.append(extra_highlight)
        hint_clean = str(shot_hint or "").strip()[:120]
        if hint_clean and any(word in hint_clean for word in ("穿搭", "卫衣", "阔腿裤", "上衣", "外套", "穿着", "身穿")):
            # A requested outfit should not conflict with a different clock wardrobe.
            outfit = "服装以镜头重点描述的日常穿搭为准"

        prompt_parts = [
            f"生活随手拍风格，真实手机抓拍质感，自然构图与{lighting}",
            f"角色：{char_name}，{outfit}，神情{mood}",
            f"场景：{loc_phrase}，正在{activity}",
        ]
        if wx_str:
            prompt_parts.append(f"天气与氛围：{wx_str}")
        if props:
            prompt_parts.append(f"画面细节/随身物件：{'、'.join(props[:4])}")
        if hint_clean:
            prompt_parts.append(f"镜头重点：{hint_clean}")
        image_prompt = "；".join(prompt_parts) + "。高画质，生活气息，无水印无文字。"

        caption_parts = [f"{char_name}此刻{setting_phrase}"]
        if activity:
            caption_parts.append(f"正在{activity}")
        if wx_str:
            caption_parts.append(f"外面{wx_str}")
        if carrying:
            caption_parts.append(f"手边带着{'、'.join(carrying[:2])}")
        if hint_clean:
            caption_parts.append(f"随手拍下了「{hint_clean}」")
        text_caption = "，".join(caption_parts) + "。"
        return image_prompt, text_caption

    async def _resolve_character_key(self, persona_id: str, *, override: str = "", char_name: str = "") -> str:
        if override.strip():
            return override.strip()
        if self.snapshot_character_key:
            return self.snapshot_character_key
        if self.handle.panel.resolve_route("GET", VISUAL_CHARACTERS_PATH) is None:
            return ""
        try:
            res = await self.handle.panel.dispatch("GET", VISUAL_CHARACTERS_PATH)
        except Exception:
            return ""
        items = res.get("items") if isinstance(res, dict) and isinstance(res.get("items"), list) else []
        targets = {t.lower() for t in (persona_id, char_name) if str(t or "").strip()}
        if not targets:
            return ""
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            name = str(item.get("name") or "").strip()
            pid = str(item.get("persona_id") or "").strip()
            if key and any(cand.lower() in targets for cand in (key, name, pid) if cand):
                return key
        return ""

    async def _load_preview(self, *, job_id: str, file_path: str, max_bytes: int = 4_000_000) -> tuple[str, str]:
        if job_id and self.handle.panel.resolve_route("GET", VISUAL_JOB_PREVIEW_PATH) is not None:
            try:
                prev = await self.handle.panel.dispatch(
                    "GET", VISUAL_JOB_PREVIEW_PATH, query={"job_id": job_id, "index": 0},
                )
                if isinstance(prev, dict) and str(prev.get("data_base64") or "").strip():
                    b64 = str(prev["data_base64"]).strip()
                    if len(b64) <= int(max_bytes * 1.4):
                        mime = str(prev.get("mime_type") or "image/png").strip() or "image/png"
                        return mime, b64
            except Exception:
                pass
        if file_path:
            def _read_local() -> tuple[str, str] | None:
                path = Path(file_path)
                if not path.is_file():
                    return None
                if path.stat().st_size > max_bytes:
                    return None
                raw = path.read_bytes()
                return _guess_mime(path, raw), base64.b64encode(raw).decode("ascii")

            try:
                loaded = await asyncio.to_thread(_read_local)
                if loaded is not None:
                    return loaded
            except Exception:
                pass
        return "image/png", ""

    async def hydrate_preview(self, record: dict[str, Any], *, max_bytes: int = 4_000_000) -> dict[str, Any]:
        """Lazy-load `data_url` from disk/visual preview for API responses when DB row omits Base64 blobs."""
        out = dict(record)
        if str(out.get("data_url") or "").strip():
            return out
        file_path = str(out.get("file_path") or "").strip()
        job_id = str(out.get("job_id") or "").strip()
        if not file_path and not job_id:
            return out
        mime, data_b64 = await self._load_preview(job_id=job_id, file_path=file_path, max_bytes=max_bytes)
        if data_b64:
            out["mime"] = mime or str(out.get("mime") or "image/png")
            out["data_url"] = f"data:{out['mime']};base64,{data_b64}"
        return out

    async def capture(
        self,
        snapshot: dict[str, Any],
        *,
        shot_hint: str = "",
        requester_scope: str = "",
        requester_user: str = "",
        character_key: str = "",
        now: float | None = None,
        include_preview: bool = True,
    ) -> dict[str, Any]:
        """Generate a life snapshot via `visual_media` if available, else gracefully fall back to `text_only`."""
        prompt, caption = self.build_snapshot_prompt(snapshot, shot_hint=shot_hint, now=now)
        shot = parse_shot_override(shot_hint)
        fallback: dict[str, Any] = {
            "renderer": "text_only",
            "mime": "text/plain",
            "shot": shot,
            "caption": caption,
            "prompt": prompt,
            "file_path": "",
            "data_url": "",
            "data_base64": "",
            "job_id": "",
        }
        if not self.snapshot_enabled or not self.is_visual_available():
            return fallback

        persona_id = str(snapshot.get("persona_id") or "").strip()
        char_name = str((snapshot.get("character") or {}).get("name") or "").strip()
        try:
            resolved_key = await self._resolve_character_key(persona_id, override=character_key, char_name=char_name)
            res = await self.handle.panel.dispatch(
                "POST",
                VISUAL_GENERATE_PATH,
                body={
                    "prompt": prompt,
                    "mode": "generate",
                    "character_key": resolved_key,
                    "persona_id": persona_id,
                    "requester_scope": requester_scope,
                    "requester_user": requester_user,
                    "background": False,
                },
            )
        except Exception as exc:
            logger.warning("Snapshot visual_media dispatch failed, falling back to text_only: %s", exc)
            return fallback

        if not isinstance(res, dict):
            return fallback
        job = res.get("job") if isinstance(res.get("job"), dict) else res
        status = str(job.get("status") or "").strip().lower()
        output_paths = job.get("output_paths") if isinstance(job.get("output_paths"), list) else []
        if status not in {"completed", "succeeded", "success", "ok"} or not output_paths:
            return fallback

        file_path = str(output_paths[0] or "").strip()
        if not file_path:
            return fallback
        job_id = str(job.get("job_id") or "").strip()
        if include_preview:
            mime, data_b64 = await self._load_preview(job_id=job_id, file_path=file_path)
            data_url = f"data:{mime};base64,{data_b64}" if data_b64 else ""
        else:
            mime = _guess_mime(Path(file_path)) if file_path else "image/png"
            data_b64 = ""
            data_url = ""
        return {
            "renderer": "visual_media",
            "mime": mime,
            "shot": shot,
            "caption": caption,
            "prompt": prompt,
            "file_path": file_path,
            "data_url": data_url,
            "data_base64": data_b64,
            "job_id": job_id,
        }

    def _build_local_snapshot(self, persona_id: str, *, highlight_text: str = "", now: float | None = None) -> dict[str, Any]:
        clk_dict = self.clock.get_state(persona_id).to_dict() if self.clock is not None else {}
        scene_dict = self.scenes.get_scene(persona_id) if self.scenes is not None else {}
        geo_dict = {}
        wx_dict = {}
        if self.geo_weather is not None:
            getter = getattr(self.geo_weather, "get_geo_cached", None)
            geo_dict = getter(persona_id) if callable(getter) else self.geo_weather.get_map(persona_id)
            wx_dict, _ = self.geo_weather.get_weather_cached(persona_id, now=now)
        card = self.worldbook.store.get_card_by_persona(persona_id) if self.worldbook is not None else None
        return {
            "persona_id": persona_id,
            "character": card.to_dict() if card else {"name": persona_id},
            "clock": clk_dict,
            "scene": scene_dict,
            "map": geo_dict,
            "weather": wx_dict,
            "highlight_text": highlight_text,
        }

    def _save_proactive_timestamps(self) -> None:
        if self.store is not None:
            self.store.set_internal_state("snapshot_proactive_last", dict(self._proactive_last_shared))

    async def before_highlight(self) -> bool:
        return self.snapshot_proactive_enabled and not self.handle.disposed

    async def maybe_share_highlight(
        self,
        persona_id: str,
        *,
        highlight_kind: str,
        highlight_text: str,
        target_umo: str = "",
        group_id: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Low-frequency proactive snapshot share for notable highlights, respecting cooldown & Core outreach."""
        if not self.snapshot_proactive_enabled:
            return None
        kind = str(highlight_kind or "").strip().lower()
        if not kind or kind not in HIGHLIGHT_KINDS:
            return None
        ts = time.time() if now is None else float(now)
        last = self._proactive_last_shared.get(persona_id, 0.0)
        if self.snapshot_proactive_cooldown_seconds > 0 and last > 0 and (ts - last) < self.snapshot_proactive_cooldown_seconds:
            return None

        clean_hl = str(highlight_text or "").strip()
        snap_input = self._build_local_snapshot(persona_id, highlight_text=clean_hl, now=ts)
        result = await self.capture(
            snap_input,
            shot_hint=clean_hl,
            requester_scope=target_umo or group_id,
            now=ts,
            include_preview=False,
        )
        saved_record = strip_inline_media(
            {
                "postcard_id": new_uid("snap_"),
                "persona_id": persona_id,
                "created_at": ts,
                **result,
            }
        )
        if self.store is not None:
            self.store.save_postcard(saved_record)

        share_text = clean_hl or str(result.get("caption") or "").strip()
        if clean_hl and result.get("caption") and clean_hl not in str(result["caption"]):
            share_text = f"{clean_hl}——{result['caption']}"
        attachments: list[dict[str, Any]] = (
            [{"type": "image", "file_path": result["file_path"]}] if result.get("file_path") else []
        )

        business_id = saved_record["postcard_id"]
        if target_umo and self.handle.panel.resolve_route("POST", CORE_OUTREACH_DISPATCH_PATH) is not None:
            gid = group_id or (room_id(target_umo) if group_scope(target_umo) else "")
            guard = "before_group_segment" if gid else "before_segment"
            try:
                dispatch_res = await self.handle.panel.dispatch(
                    "POST",
                    CORE_OUTREACH_DISPATCH_PATH,
                    body={
                        "umo": target_umo,
                        "group_id": gid,
                        "business_id": business_id,
                        "persona_id": persona_id,
                        "text": share_text,
                        "reason": f"world_highlight:{kind}",
                        "attachments": attachments,
                    },
                    **{guard: self.before_highlight},
                )
                if not isinstance(dispatch_res, dict) or not isinstance(dispatch_res.get("sent"), bool):
                    raise RuntimeError("missing_delivery_receipt")
                sent = dispatch_res["sent"]
                if sent:
                    self._proactive_last_shared[persona_id] = ts
                    self._save_proactive_timestamps()
                return {
                    "dispatched": sent,
                    "via": "core_outreach",
                    "highlight_kind": kind,
                    "snapshot": saved_record,
                    "attachments": attachments,
                    "dispatch_result": dispatch_res,
                }
            except (Exception, asyncio.CancelledError) as exc:
                # Dispatch has already been attempted. A lost receipt must never
                # create another sendable intent, even if the task was cancelled.
                self._proactive_last_shared[persona_id] = ts
                saved_record.update(delivery_status="unconfirmed", business_id=business_id)
                if self.store is not None:
                    with self.store.transaction():
                        self.store.save_postcard(saved_record)
                        self._save_proactive_timestamps()
                logger.warning("Highlight %s awaiting receipt: %s", business_id, type(exc).__name__)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return {"dispatched": False, "via": "core_outreach", "reason": "unconfirmed",
                        "business_id": business_id, "snapshot": saved_record, "attachments": attachments}

        intent_dict: dict[str, Any] | None = None
        if self.clock is not None:
            try:
                intent = self.clock.propose_outreach(
                    persona_id,
                    target_umo=target_umo,
                    topic=f"随手拍分享：{kind}",
                    draft_text=share_text, payload={"business_id": business_id},
                    dedupe_key="highlight:" + business_id,
                )
                intent_dict = intent.to_dict()
                if attachments:
                    intent_dict["attachments"] = attachments
            except Exception as exc:
                logger.warning("Proactive snapshot OutreachIntent skipped: %s", exc)

        if intent_dict is not None:
            self._proactive_last_shared[persona_id] = ts
            self._save_proactive_timestamps()

        return {
            "dispatched": False,
            "via": "outreach_intent",
            "highlight_kind": kind,
            "snapshot": saved_record,
            "attachments": attachments,
            "intent": intent_dict,
        }
