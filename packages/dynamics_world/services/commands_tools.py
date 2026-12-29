"""Chat commands and natural LLM tool handlers for Dynamics World & Horizons v2."""

from __future__ import annotations

import math
import time
from typing import Any

from ..models import new_uid
from .config_service import WorldConfigService
from .event_helpers import (
    cmd_plain,
    collect_schedule_context,
    postcard_reply,
    resolve_world_event_meta,
    snapshot_reply,
    stop_event,
    strip_cmd_prefix,
    suppress_llm,
    sync_scene_with_clock,
)
from .geography_weather import GeographyWeatherService
from .horizons import HorizonsService
from .intent_reading import ReadingPermissions
from .persona_clock import PersonaClockService
from .scenes_stream import SceneService
from .snapshot_service import SnapshotService, strip_inline_media
from .subsystems import WorldSubsystemsService
from .visibility import project
from .works_schedule import WorksScheduleService
from .world_tools import (
    build_world_catalog,
    run_cmd_anli,
    run_cmd_co_reading_progress,
    run_tool_explore_nearby_places,
    run_tool_get_world_state,
    run_tool_manage_home_or_hobby,
    run_tool_query_horizons_topics,
    run_tool_take_life_snapshot,
)
from .worldbook import WorldBookService

__all__ = [
    "WorldCommandService",
    "cmd_plain",
    "postcard_reply",
    "resolve_world_event_meta",
    "snapshot_reply",
    "stop_event",
    "strip_cmd_prefix",
    "suppress_llm",
]


class WorldCommandService:
    """Testable business logic for World & Horizons chat commands and natural LLM tools."""

    def __init__(
        self,
        *,
        clock: PersonaClockService,
        worldbook: WorldBookService,
        geo_weather: GeographyWeatherService,
        scenes: SceneService,
        snapshot: SnapshotService,
        horizons: HorizonsService,
        works_schedule: WorksScheduleService,
        subsystems: WorldSubsystemsService,
        config_service: WorldConfigService,
    ) -> None:
        self.clock = clock
        self.worldbook = worldbook
        self.geo_weather = geo_weather
        self.scenes = scenes
        self.snapshot = snapshot
        self.horizons = horizons
        self.works_schedule = works_schedule
        self.subsystems = subsystems
        self.config_service = config_service
        self._snapshot_cooldowns: dict[str, float] = {}
        self._snapshot_inflight: set[str] = set()
        self._mailbox_cooldowns: dict[str, float] = {}
        self._anli_daily: dict[tuple[str, str], int] = {}
        saved_opt = self.clock.store.get_internal_state("horizons_opt_outs", {})
        self._opt_outs: dict[str, set[str]] = (
            {str(k): {str(x) for x in v if str(x)} for k, v in saved_opt.items() if isinstance(v, list)}
            if isinstance(saved_opt, dict)
            else {}
        )

    def _save_opt_outs(self) -> None:
        payload = {k: sorted(v) for k, v in self._opt_outs.items() if v}
        with self.clock.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self.clock.store.set_internal_state("horizons_opt_outs", payload)
            self.cancel_disallowed_readings()

    def cancel_disallowed_readings(self) -> None:
        ReadingPermissions(self.clock.store, self.horizons).cancel_disallowed()

    def _check_write_permission(self, is_admin: bool) -> str | None:
        if bool(self._cfg().get("admin_only_writes", False)) and not is_admin:
            return "当前已开启「聊天写指令仅限管理员」，普通成员暂无法执行该操作。"
        return None

    def resolve_persona_id(self, persona_id: str = "") -> str:
        raw = str(persona_id or "").strip()
        if raw and raw != "default":
            return raw
        cfg_pid = str(self.config_service.effective().get("persona_id") or "").strip()
        if cfg_pid:
            return cfg_pid
        personas = self.clock.store.list_personas()
        if personas and (not raw or (raw == "default" and "default" not in personas)):
            return personas[0]
        return raw or "default"

    def _cfg(self) -> dict[str, Any]:
        return self.config_service.effective()

    def _check_world_enabled(self) -> str | None:
        if not bool(self._cfg().get("enabled", True)):
            return "群间世界当前已停用。"
        return None

    def _check_legacy_cabin_allowed(self, is_group: bool) -> str | None:
        if err := self._check_world_enabled():
            return err
        cfg = self._cfg()
        if not bool(cfg.get("legacy_cabin_commands_enabled", False)):
            return "传统小屋指令默认已关闭，直接用自然语言和角色聊天互动就可以啦（如需开启请在「群间世界」控制台设置中开启「启用传统小屋斜杠指令」）。"
        return None

    def _format_unified_location(self, persona_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
        clk = self.clock.get_state(persona_id)
        scene = self.scenes.get_scene(persona_id)
        geo_getter = getattr(self.geo_weather, "get_geo_cached", None)
        geo = geo_getter(persona_id) if callable(geo_getter) else self.geo_weather.get_map(persona_id)
        city = str(geo.get("city") or "").strip()
        district = str(geo.get("district") or "").strip()
        mode = str(scene.get("location_mode") or "home").strip().lower()
        if mode == "outing":
            place = str(scene.get("active_place_name") or clk.location or "外出中").strip()
            area = "·".join(p for p in (city, district) if p)
            loc = f"外出 · {area} {place}".strip() if (area and area not in place) else f"外出 · {place}"
        else:
            rooms = scene.get("rooms") if isinstance(scene.get("rooms"), dict) else {}
            cur_room = str(scene.get("current_room") or "").strip()
            rname = str(rooms.get(cur_room, {}).get("name") or "") if isinstance(rooms.get(cur_room), dict) else ""
            rname = rname or (clk.location if clk.location and clk.location != "小屋" else "家里")
            loc = f"居家 · {rname}" + (f"（{city}）" if city else "")
        return loc, scene, geo

    def catalog(self) -> dict[str, Any]:
        """Return structured metadata of all World & Horizons commands and natural LLM tools."""
        return build_world_catalog(legacy_on=bool(self._cfg().get("legacy_cabin_commands_enabled", False)))

    # ---- World Chat Commands ----

    def cmd_cabin_help(self, *, is_group: bool = False) -> str:
        if err := self._check_legacy_cabin_allowed(is_group):
            return err
        lines = ["【群间世界与见闻指令】"]
        for c in self.catalog()["commands"]:
            if c.get("enabled", True):
                lines.append(f"• {c['usage']} — {c['desc']}")
        return "\n".join(lines)

    def cmd_world_journal(self, *, persona_id: str = "") -> str:
        if err := self._check_world_enabled():
            return err
        pid = self.resolve_persona_id(persona_id)
        clk = self.clock.get_state(pid)
        sched = self.works_schedule.get_schedule(pid)
        works = self.works_schedule.get_works(pid)
        weather, _ = self.geo_weather.get_weather_cached(pid)
        cur_w = weather.get("current") or {}
        loc_disp, scene, geo = self._format_unified_location(pid)
        body = sched["body"]
        lines = [
            f"【今日世界手账 · {sched['selected_date']}】",
            f"状态：{clk.state} · {clk.activity_label}｜位置：{loc_disp}｜心情：{clk.mood}",
        ]
        if cur_w.get("label"):
            lines.append(f"天气：{cur_w['label']} {cur_w.get('temperature', '--')}°C")
        carrying = [str(x) for x in (scene.get("carrying") or []) if str(x).strip()]
        if carrying:
            lines.append("随身：" + "、".join(carrying[:4]))
        traffic = geo.get("traffic_hint") if isinstance(geo.get("traffic_hint"), dict) else {}
        if scene.get("location_mode") == "outing" and traffic.get("summary"):
            lines.append(f"路况：{traffic['summary']}")
        if body.get("energy") is not None:
            e = round(float(body["energy"]) * 100) if float(body["energy"]) <= 1.0 else round(float(body["energy"]))
            lines.append(f"体能精力：{e}%｜状态注记：{'、'.join(body.get('reasons') or ['平稳'])}")
        if sched.get("subjective_state"):
            lines.append(f"心境：{sched['subjective_state'][:100]}")
        plan = sched.get("daily_plan") or []
        if plan:
            lines.append("今日日程：" + "；".join(f"{p.get('start_label', '')} {p.get('activity', '')}".strip() for p in plan[:5]))
        if works["projects"]:
            lines.append("写作作品：" + "、".join(f"《{p['title']}》({p.get('chapter_count', 0)}章)" for p in works["projects"][:3]))
        return "\n".join(lines)

    async def cmd_life_snapshot(
        self,
        *,
        persona_id: str = "",
        shot_hint: str = "",
        umo: str = "",
        sender_id: str = "",
        is_group: bool = False,
        bypass_cooldown: bool = False,
        cooldown_key: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        if err := self._check_world_enabled():
            return {"ok": False, "text": err}
        cfg = self._cfg()
        ts = time.time() if now is None else float(now)
        raw_cd = cfg.get("snapshot_cooldown_seconds")
        cd = max(0.0, 180.0 if raw_cd is None or raw_cd == "" else float(raw_cd))
        key = cooldown_key or umo or "global"
        guarded = not bypass_cooldown and cd > 0
        if guarded:
            if key in self._snapshot_inflight:
                return {"ok": False, "text": "本会话的随手拍正在生成，请稍后再试。"}
            last = self._snapshot_cooldowns.get(key)
            if last is not None and ts - last < cd:
                rem = math.ceil(cd - (ts - last))
                return {"ok": False, "text": f"随手拍冷却中，请 {rem} 秒后再试。"}
            # Commands and tools share this key. Reserve it before even awaiting weather.
            self._snapshot_inflight.add(key)
        try:
            result = await self._capture_life_snapshot(persona_id, shot_hint, umo, sender_id, ts)
            if guarded and result["ok"]:
                self._snapshot_cooldowns[key] = time.time() if now is None else ts
            return result
        finally:
            if guarded:
                self._snapshot_inflight.discard(key)

    async def _capture_life_snapshot(
        self, persona_id: str, shot_hint: str, umo: str, sender_id: str, ts: float
    ) -> dict[str, Any]:
        pid = self.resolve_persona_id(persona_id)
        clk = self.clock.get_state(pid)
        loc_disp, scene, geo = self._format_unified_location(pid)
        weather = await self.geo_weather.get_weather(pid)
        card = self.worldbook.store.get_card_by_persona(pid)
        snap_input = {
            "persona_id": pid,
            "character": card.to_dict() if card else {"name": pid},
            "clock": clk.to_dict(),
            "scene": scene,
            "map": geo,
            "weather": weather,
        }
        rendered = await self.snapshot.capture(
            snap_input,
            shot_hint=shot_hint,
            requester_scope=umo,
            requester_user=sender_id,
            now=ts,
        )
        if not rendered or rendered.get("ok") is False:
            return {"ok": False, "text": "随手拍生成失败，请稍后再试。"}
        saved = {
            "postcard_id": new_uid("snap_"),
            "persona_id": pid,
            "created_at": ts,
            **rendered,
        }
        self.clock.store.save_postcard(strip_inline_media(saved))
        renderer = str(rendered.get("renderer") or "text_only")
        caption = str(rendered.get("caption") or "").strip()
        text = f"【生活随手拍】{caption}\n位置：{loc_disp}｜状态：{clk.activity_label}"
        if renderer == "text_only":
            text += "（纯文字实况）"
        return {
            "ok": True,
            "text": text,
            "snapshot": saved,
            "postcard": saved,
        }

    # Compatibility alias
    cmd_cabin_postcard = cmd_life_snapshot

    def _record_gift_internal(
        self,
        *,
        title: str,
        note: str,
        sender_name: str,
        sender_id: str,
        persona_id: str,
        now: float | None = None,
        umo: str = "",
        enforce_cooldown: bool = True,
    ) -> str:
        ts = time.time() if now is None else float(now)
        cd = max(0.0, float(self._cfg().get("cabin_mailbox_cooldown_seconds") or 300))
        key = sender_id or sender_name
        if enforce_cooldown and cd > 0 and (ts - self._mailbox_cooldowns.get(key, 0.0)) < cd:
            rem = int(cd - (ts - self._mailbox_cooldowns[key])) + 1
            return f"礼物投递冷却中，请 {rem} 秒后再试。"
        pid = self.resolve_persona_id(persona_id)
        clean_title = str(title or "").strip()[:40]
        clean_note = str(note or "").strip()[:180] or f"由 {sender_name} 送出的礼物。"
        self.subsystems.place_keepsake(pid, title=clean_title, summary=clean_note, kind="gift", sender=sender_name, umo=umo, sender_id=sender_id)
        if enforce_cooldown:
            self._mailbox_cooldowns[key] = ts
        return f"已收下 {sender_name} 送的「{clean_title}」，记在身边物件里啦！"

    def cmd_cabin_deliver(
        self,
        *,
        text: str,
        umo: str = "",
        sender_name: str = "群友",
        sender_id: str = "",
        persona_id: str = "",
        is_group: bool = False,
        is_admin: bool = True,
        now: float | None = None,
    ) -> str:
        if err := self._check_legacy_cabin_allowed(is_group):
            return err
        if err := self._check_write_permission(is_admin):
            return err
        clean = str(text or "").strip()
        if not clean:
            return "用法：/投递 <物品名称> [附言]"
        parts = clean.split(None, 1)
        title = parts[0][:40]
        note = parts[1][:180] if len(parts) > 1 else f"由 {sender_name} 送出的礼物。"
        return self._record_gift_internal(
            title=title, note=note, umo=umo, sender_name=sender_name, sender_id=sender_id, persona_id=persona_id, now=now,
        )

    def cmd_cabin_water(self, *, sender_name: str = "群友", persona_id: str = "", is_group: bool = False, is_admin: bool = True) -> str:
        if err := self._check_legacy_cabin_allowed(is_group):
            return err
        if err := self._check_write_permission(is_admin):
            return err
        pid = self.resolve_persona_id(persona_id)
        eco_state = self.subsystems.get_ecology(pid)
        if not bool(eco_state.get("enabled", False)):
            return "当前角色未开启园艺/料理爱好，可在「群间世界」控制台按需启用。"
        eco = self.subsystems.water_garden(pid, actor=sender_name)
        fb, vp = eco["flowerbed"], eco["veg_patch"]
        return (
            f"浇水完成！\n"
            f"• 花圃（{'/'.join(fb.get('species') or [])}）：{fb['stage']} {round(float(fb['progress']) * 100)}%（累计盛开 {fb.get('bloom_count', 0)} 次）\n"
            f"• 菜畦（{'/'.join(vp.get('crops') or [])}）：{vp['stage']} {round(float(vp['progress']) * 100)}%（累计采收 {vp.get('harvest_count', 0)} 次）"
        )

    def cmd_cabin_bookshelf(self, *, persona_id: str = "", umo: str = "", group_id: str = "", sender_id: str = "") -> str:
        if err := self._check_world_enabled():
            return err
        pid = self.resolve_persona_id(persona_id)
        books = self.horizons.store.list_books(pid)
        works = self.works_schedule.get_works(pid)["projects"]
        notes, _, _ = project(self.horizons, pid, umo, group_id, sender_id)
        lines = ["【书架与手稿】"]
        if works:
            lines.append("• 写作手稿：" + "、".join(f"《{w['title']}》({w.get('chapter_count', 0)}章/{w.get('status', '')})" for w in works[:5]))
        if books:
            lines.append("• 阅读书架：" + "、".join(f"《{b['title']}》(第{b.get('chapter_index', 0)}/{b.get('total_chapters', 0)}章)" for b in books[:5]))
        if notes:
            lines.append("• 近期读后感：" + "；".join(f"《{n.title}》" for n in notes[:4]))
        if len(lines) == 1:
            lines.append("书架目前空空的，可以用 /安利 推荐好内容。")
        return "\n".join(lines)

    def cmd_cabin_visit(self, *, persona_id: str = "", is_group: bool = False) -> str:
        if err := self._check_legacy_cabin_allowed(is_group):
            return err
        pid = self.resolve_persona_id(persona_id)
        bundle = self.subsystems.get_residents_bundle(pid)
        enabled_res = [
            f"{r['name']}({r.get('relation') or r.get('profile', {}).get('relation') or '亲友'})"
            for r in bundle["residents"]
            if r.get("enabled")
        ]
        recent_inv = bundle["invitations"][:3]
        lines = [
            f"【群外社交圈与亲友动态】（{len(enabled_res)}/{bundle['stats']['total']} 活跃）",
            f"亲友名单：{'、'.join(enabled_res[:8]) or '暂无'}",
        ]
        if recent_inv:
            lines.append("近期邀约：" + "；".join(f"{i['host_name']}→{i['guest_name']}({i['status']})" for i in recent_inv))
        return "\n".join(lines)

    def _sync_scene_with_clock(self, persona_id: str, clock_state: Any, *, now: float) -> None:
        sync_scene_with_clock(self.scenes, self.geo_weather, persona_id, clock_state, now=now)

    def cmd_world_admin(self, *, text: str = "", persona_id: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        arg = str(text or "").strip()
        if arg in {"推进", "tick"}:
            ts = time.time()
            weather, _ = self.geo_weather.get_weather_cached(pid, now=ts)
            w_lbl = str((weather.get("current") or {}).get("label") or "")
            sctx = collect_schedule_context(self.geo_weather, self.subsystems, pid)
            st, is_idle = self.clock.advance_tick(
                pid,
                now=ts,
                weather_label=w_lbl,
                nearby_pois=sctx["nearby_pois"],
                city_name=sctx["city_name"],
                ecology_enabled=sctx["ecology_enabled"],
                active_residents=sctx["active_residents"],
            )
            self._sync_scene_with_clock(pid, st, now=ts)
            return f"已推进角色时钟：{st.state} · {st.activity_label}（idle={is_idle}）"
        if arg in {"列表", "list"}:
            books = self.worldbook.store.list_worldbooks()
            cards = self.worldbook.store.list_cards()
            return f"世界书（{len(books)}）：{'、'.join(b.name for b in books[:8]) or '无'}\n角色卡（{len(cards)}）：{'、'.join(c.name for c in cards[:8]) or '无'}"
        if arg in {"角色卡", "cards", "card"}:
            cards = self.worldbook.store.list_cards()
            if not cards:
                return "当前尚未导入任何角色卡。"
            return "【已登记角色卡】\n" + "\n".join(
                f"• {c.name}（persona={c.persona_id or '未绑定'}｜来源={c.source}）" for c in cards[:10]
            )
        clk = self.clock.get_state(pid)
        loc_disp, _, _ = self._format_unified_location(pid)
        return f"群间世界 v2 运行中｜角色：{pid}｜状态：{clk.state}({clk.activity_label})｜位置：{loc_disp}｜世界书：{len(self.worldbook.store.list_worldbooks())} 本"

    # ---- Horizons Chat Commands ----

    def cmd_anli(
        self,
        *,
        text: str,
        umo: str = "",
        sender_id: str = "anon",
        sender_name: str = "群友",
        group_id: str = "",
        persona_id: str = "",
        now: float | None = None,
    ) -> str:
        return run_cmd_anli(
            self, text=text, umo=umo, sender_id=sender_id, sender_name=sender_name, group_id=group_id, persona_id=persona_id, now=now,
        )

    def cmd_horizons_opt_out(self, *, text: str = "", scope_key: str = "global", is_admin: bool = True) -> str:
        if err := self._check_world_enabled():
            return err
        if err := self._check_write_permission(is_admin):
            return err
        topic = str(text or "").strip()[:60]
        bucket = self._opt_outs.setdefault(scope_key, set())
        if topic:
            bucket.add(topic)
            self._save_opt_outs()
            return f"已为本会话屏蔽见闻话题「{topic}」。"
        bucket.add("*")
        self._save_opt_outs()
        return "已暂停本会话的见闻主动分享，随时可用 /见闻恢复 重新开启。"

    def cmd_horizons_opt_in(self, *, text: str = "", scope_key: str = "global", is_admin: bool = True) -> str:
        if err := self._check_world_enabled():
            return err
        if err := self._check_write_permission(is_admin):
            return err
        # A read started before opt-out can finish while the room is still muted.
        self.cancel_disallowed_readings()
        topic = str(text or "").strip()[:60]
        bucket = self._opt_outs.setdefault(scope_key, set())
        if topic:
            bucket.discard(topic)
            self._save_opt_outs()
            return f"已恢复本会话见闻话题「{topic}」。"
        bucket.clear()
        self._save_opt_outs()
        return "已恢复本会话的见闻主动分享！"

    def is_opted_out(self, scope_key: str, topic: str = "") -> bool:
        bucket = self._opt_outs.get(scope_key)
        if not bucket:
            return False
        return "*" in bucket or (bool(topic) and topic in bucket)

    def muted_topics(self, scope_key: str) -> set[str]:
        bucket = self._opt_outs.get(scope_key)
        return {t for t in bucket if t != "*"} if bucket else set()

    def cmd_co_reading_progress(self, *, text: str = "", persona_id: str = "", is_admin: bool = True) -> str:
        return run_cmd_co_reading_progress(self, text=text, persona_id=persona_id, is_admin=is_admin)

    # ---- Natural LLM Tools (delegated to world_tools.py) ----

    def tool_get_world_state(self, *, persona_id: str = "", umo: str = "", sender_id: str = "") -> str:
        return run_tool_get_world_state(self, persona_id=persona_id, umo=umo, sender_id=sender_id)

    def tool_receive_gift_or_item(
        self,
        *,
        title: str,
        message: str = "",
        umo: str = "",
        sender_name: str = "群友",
        sender_id: str = "",
        persona_id: str = "",
        now: float | None = None,
    ) -> str:
        if err := self._check_world_enabled():
            return err
        if not str(title or "").strip():
            return "请告诉我收到的物品名称。"
        return self._record_gift_internal(
            title=title,
            note=message, umo=umo,
            sender_name=sender_name,
            sender_id=sender_id or f"tool:{sender_name}",
            persona_id=persona_id,
            now=now,
            enforce_cooldown=True,
        )

    tool_deliver_mailbox = tool_receive_gift_or_item

    async def tool_take_life_snapshot(
        self,
        *,
        shot_hint: str = "",
        persona_id: str = "",
        umo: str = "",
        sender_id: str = "",
        now: float | None = None,
    ) -> str:
        return await run_tool_take_life_snapshot(
            self, shot_hint=shot_hint, persona_id=persona_id, umo=umo, sender_id=sender_id, now=now,
        )

    tool_capture_postcard = tool_take_life_snapshot

    def tool_explore_nearby_places(self, *, query: str = "", kind: str = "", persona_id: str = "") -> str:
        return run_tool_explore_nearby_places(self, query=query, kind=kind, persona_id=persona_id)

    def tool_manage_home_or_hobby(
        self, *, action: str = "inspect", target: str = "", actor: str = "角色", persona_id: str = ""
    ) -> str:
        return run_tool_manage_home_or_hobby(self, action=action, target=target, actor=actor, persona_id=persona_id)

    def tool_visit_garden(self, *, action: str = "inspect", actor: str = "角色", persona_id: str = "") -> str:
        return self.tool_manage_home_or_hobby(action=action, actor=actor, persona_id=persona_id)

    def tool_query_horizons_topics(self, *, persona_id: str = "", group_id: str = "", query: str = "", umo: str = "", sender_id: str = "") -> str:
        return run_tool_query_horizons_topics(self, persona_id=persona_id, group_id=group_id, query=query, umo=umo, sender_id=sender_id)

    def tool_recommend_horizon(
        self,
        *,
        content: str,
        umo: str = "",
        sender_name: str = "群友",
        sender_id: str = "",
        group_id: str = "",
        persona_id: str = "",
        now: float | None = None,
    ) -> str:
        return self.cmd_anli(
            text=content, umo=umo,
            sender_id=sender_id or f"tool:{sender_name}",
            sender_name=sender_name,
            group_id=group_id,
            persona_id=persona_id,
            now=now,
        )
