"""Chat commands and LLM tool handlers for Dynamics World & Horizons v2."""

from __future__ import annotations

import re
import time
from typing import Any

from ..models import HorizonCandidate, new_uid
from .config_service import WorldConfigService
from .geography_weather import GeographyWeatherService
from .horizons import HorizonsService
from .persona_clock import PersonaClockService
from .postcard import PostcardRenderer
from .scenes_stream import SceneService
from .subsystems import WorldSubsystemsService
from .works_schedule import WorksScheduleService
from .worldbook import WorldBookService

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
_CHAPTER_RE = re.compile(r"(?:第\s*)?(\d+)\s*(?:章|话|节|回)?")


class WorldCommandService:
    """Testable business logic for all v1 World & Horizons chat commands and LLM tools."""

    def __init__(
        self,
        *,
        clock: PersonaClockService,
        worldbook: WorldBookService,
        geo_weather: GeographyWeatherService,
        scenes: SceneService,
        postcard: PostcardRenderer,
        horizons: HorizonsService,
        works_schedule: WorksScheduleService,
        subsystems: WorldSubsystemsService,
        config_service: WorldConfigService,
    ) -> None:
        self.clock = clock
        self.worldbook = worldbook
        self.geo_weather = geo_weather
        self.scenes = scenes
        self.postcard = postcard
        self.horizons = horizons
        self.works_schedule = works_schedule
        self.subsystems = subsystems
        self.config_service = config_service
        self._postcard_cooldowns: dict[str, float] = {}
        self._mailbox_cooldowns: dict[str, float] = {}
        self._anli_daily: dict[tuple[str, str], int] = {}
        self._opt_outs: dict[str, set[str]] = {}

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

    def _check_group_cabin_allowed(self, is_group: bool) -> str | None:
        cfg = self._cfg()
        if not bool(cfg.get("enabled", True)):
            return "群间世界当前已停用。"
        if is_group and not bool(cfg.get("group_cabin_commands_enabled", True)):
            return "当前群聊已关闭小屋互动命令。"
        return None

    def catalog(self) -> dict[str, Any]:
        """Return structured metadata of all active World & Horizons commands and LLM tools."""
        commands = [
            {"name": "世界手账", "aliases": ["今日手账", "world_journal"], "usage": "/世界手账", "scope": "world", "desc": "查看今日角色日程、生理状态、创作与近况"},
            {"name": "小屋实况", "aliases": ["cabin"], "usage": "/小屋实况 [视角]", "scope": "world", "desc": "拍摄并返回角色小屋实况明信片"},
            {"name": "小屋", "aliases": ["小屋帮助", "cabin_help"], "usage": "/小屋", "scope": "world", "desc": "显示群间世界与小屋互动命令帮助"},
            {"name": "投递", "aliases": [], "usage": "/投递 <物品名称> [留言]", "scope": "world", "desc": "向小屋信箱投递包裹或纪念品"},
            {"name": "浇水", "aliases": ["water", "花园浇水"], "usage": "/浇水", "scope": "world", "desc": "为院落花圃与菜畦浇水促进生长"},
            {"name": "书架", "aliases": ["bookshelf", "小屋书架"], "usage": "/书架", "scope": "world", "desc": "查看阅读书架、写作手稿与近期笔记"},
            {"name": "探访", "aliases": [], "usage": "/探访", "scope": "world", "desc": "查看小屋访客策略、背景居民与邀请动态"},
            {"name": "群间世界", "aliases": ["dworld"], "usage": "/群间世界 [列表|角色卡|推进]", "scope": "admin", "desc": "查看或推进群间世界状态（管理员）"},
            {"name": "安利", "aliases": ["anli", "推荐"], "usage": "/安利 <链接或书名/话题>", "scope": "horizons", "desc": "向角色见闻队列投递安利内容"},
            {"name": "见闻退订", "aliases": [], "usage": "/见闻退订 [话题名]", "scope": "horizons", "desc": "退订本群见闻主动分享或屏蔽指定话题"},
            {"name": "见闻恢复", "aliases": [], "usage": "/见闻恢复 [话题名]", "scope": "horizons", "desc": "恢复本群见闻主动分享或取消屏蔽话题"},
            {"name": "共读进度", "aliases": ["共读", "reading_progress"], "usage": "/共读进度 [书名] [第X章]", "scope": "horizons", "desc": "查看或同步书架连载共读进度"},
        ]
        tools = [
            {"name": "get_dynamics_world_state", "scope": "world", "desc": "获取角色当前作息状态、天气、今日日程、创作与花园概览"},
            {"name": "deliver_cabin_mailbox", "scope": "world", "desc": "将群友赠送的小礼物或包裹记录到小屋纪念品陈列"},
            {"name": "visit_cabin_garden", "scope": "world", "desc": "查看小屋花圃菜畦状态，或为花园浇水"},
            {"name": "capture_cabin_postcard", "scope": "world", "desc": "拍摄一张当前小屋实况拍立得明信片并返回文字描述"},
            {"name": "query_horizons_topics", "scope": "horizons", "desc": "查询角色近期见闻阅读笔记、阶段兴趣与待聊话题"},
            {"name": "recommend_horizon_content", "scope": "horizons", "desc": "将用户推荐的链接或主题加入见闻候选阅读队列"},
        ]
        return {"commands": commands, "tools": tools, "commands_count": len(commands), "tools_count": len(tools)}

    # ---- World Chat Commands ----

    def cmd_cabin_help(self) -> str:
        lines = ["【群间世界 · 小屋与见闻指令】"]
        for c in self.catalog()["commands"]:
            lines.append(f"• {c['usage']} — {c['desc']}")
        return "\n".join(lines)

    def cmd_world_journal(self, *, persona_id: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        clk = self.clock.get_state(pid)
        sched = self.works_schedule.get_schedule(pid)
        works = self.works_schedule.get_works(pid)
        weather, _ = self.geo_weather.get_weather_cached(pid)
        cur_w = weather.get("current") or {}
        body = sched["body"]
        lines = [
            f"【今日世界手账 · {sched['selected_date']}】",
            f"状态：{clk.state} · {clk.activity_label}｜地点：{clk.location}｜心情：{clk.mood}",
        ]
        if cur_w.get("label"):
            lines.append(f"天气：{cur_w['label']} {cur_w.get('temperature', '--')}°C")
        if body.get("energy") is not None:
            e = round(float(body["energy"]) * 100) if float(body["energy"]) <= 1.0 else round(float(body["energy"]))
            lines.append(f"体能精力：{e}%｜状态注记：{'、'.join(body.get('reasons') or ['平稳'])}")
        if sched.get("subjective_state"):
            lines.append(f"心境：{sched['subjective_state'][:100]}")
        plan = sched.get("daily_plan") or []
        if plan:
            lines.append("今日日程：" + "；".join(f"{p.get('start_label', '')} {p.get('activity', '')}".strip() for p in plan[:5]))
        if works["projects"]:
            lines.append("写作作品：" + "、".join(f"《{p['title']}》({p.get('chapters_count', 0)}章)" for p in works["projects"][:3]))
        return "\n".join(lines)

    async def cmd_cabin_postcard(
        self,
        *,
        persona_id: str = "",
        shot_hint: str = "",
        umo: str = "",
        is_group: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        if err := self._check_group_cabin_allowed(is_group):
            return {"ok": False, "text": err}
        ts = time.time() if now is None else float(now)
        cfg = self._cfg()
        cd = max(0.0, float(cfg.get("cabin_postcard_cooldown_seconds") or 180))
        key = umo or "global"
        last = self._postcard_cooldowns.get(key, 0.0)
        if cd > 0 and (ts - last) < cd:
            rem = int(cd - (ts - last)) + 1
            return {"ok": False, "text": f"小屋相机冷却中，请 {rem} 秒后再拍。"}
        pid = self.resolve_persona_id(persona_id)
        clk = self.clock.get_state(pid)
        scene = self.scenes.get_scene(pid)
        weather = await self.geo_weather.get_weather(pid)
        card = self.worldbook.store.get_card_by_persona(pid)
        snap = {
            "persona_id": pid,
            "character": card.to_dict() if card else {"name": pid},
            "clock": clk.to_dict(),
            "scene": scene,
            "weather": weather,
        }
        rendered = await self.postcard.render(snap, shot_hint=shot_hint, prefer_3d=bool(cfg.get("postcard_prefer_3d", True)))
        saved = {
            "postcard_id": new_uid("pc_"),
            "persona_id": pid,
            "created_at": ts,
            **rendered,
        }
        self.clock.store.save_postcard(saved)
        self._postcard_cooldowns[key] = ts
        return {
            "ok": True,
            "text": f"【小屋实况明信片】{rendered.get('caption', '')}\n地点：{clk.location}｜活动：{clk.activity_label}｜渲染：{rendered.get('renderer', 'svg')}",
            "postcard": saved,
        }

    def cmd_cabin_deliver(
        self,
        *,
        text: str,
        sender_name: str = "群友",
        sender_id: str = "",
        persona_id: str = "",
        is_group: bool = False,
        now: float | None = None,
    ) -> str:
        if err := self._check_group_cabin_allowed(is_group):
            return err
        clean = str(text or "").strip()
        if not clean:
            return "用法：/投递 <物品名称> [附言]"
        ts = time.time() if now is None else float(now)
        cd = max(0.0, float(self._cfg().get("cabin_mailbox_cooldown_seconds") or 300))
        key = sender_id or sender_name
        if cd > 0 and (ts - self._mailbox_cooldowns.get(key, 0.0)) < cd:
            rem = int(cd - (ts - self._mailbox_cooldowns[key])) + 1
            return f"信箱投递冷却中，请 {rem} 秒后再试。"
        parts = clean.split(None, 1)
        title = parts[0][:40]
        note = parts[1][:180] if len(parts) > 1 else f"由 {sender_name} 投递到小屋信箱。"
        pid = self.resolve_persona_id(persona_id)
        self.subsystems.place_keepsake(pid, title=title, summary=note, slot="table_snack", kind="parcel", sender=sender_name)
        self._mailbox_cooldowns[key] = ts
        return f"已将「{title}」投递到小屋信箱并摆上桌面啦！"

    def cmd_cabin_water(self, *, sender_name: str = "群友", persona_id: str = "", is_group: bool = False) -> str:
        if err := self._check_group_cabin_allowed(is_group):
            return err
        pid = self.resolve_persona_id(persona_id)
        eco = self.subsystems.water_garden(pid, actor=sender_name)
        fb, vp = eco["flowerbed"], eco["veg_patch"]
        return (
            f"浇水完成！\n"
            f"• 花圃（{'/'.join(fb.get('species') or [])}）：{fb['stage']} {round(float(fb['progress']) * 100)}%（累计盛开 {fb.get('bloom_count', 0)} 次）\n"
            f"• 菜畦（{'/'.join(vp.get('crops') or [])}）：{vp['stage']} {round(float(vp['progress']) * 100)}%（累计采收 {vp.get('harvest_count', 0)} 次）"
        )

    def cmd_cabin_bookshelf(self, *, persona_id: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        books = self.horizons.store.list_books(pid)
        works = self.works_schedule.get_works(pid)["projects"]
        notes = self.horizons.store.list_notes(pid, review_state="approved", limit=5)
        lines = ["【小屋书架与手稿】"]
        if works:
            lines.append("• 写作手稿：" + "、".join(f"《{w['title']}》({w.get('chapters_count', 0)}章/{w.get('status', '')})" for w in works[:5]))
        if books:
            lines.append("• 阅读书架：" + "、".join(f"《{b['title']}》(第{b.get('chapter_index', 0)}/{b.get('total_chapters', 0)}章)" for b in books[:5]))
        if notes:
            lines.append("• 近期读后感：" + "；".join(f"《{n.title}》" for n in notes[:4]))
        if len(lines) == 1:
            lines.append("书架目前空空的，可以用 /安利 推荐好内容。")
        return "\n".join(lines)

    def cmd_cabin_visit(self, *, persona_id: str = "", is_group: bool = False) -> str:
        if err := self._check_group_cabin_allowed(is_group):
            return err
        pid = self.resolve_persona_id(persona_id)
        bundle = self.subsystems.get_residents_bundle(pid)
        policy = bundle["visitor_policy"]["mode"]
        enabled_res = [r["name"] for r in bundle["residents"] if r.get("enabled")]
        recent_inv = bundle["invitations"][:3]
        lines = [
            f"【小屋探访 · 策略：{policy}】",
            f"活跃邻居（{len(enabled_res)}/{bundle['stats']['total']}）：{'、'.join(enabled_res[:8]) or '暂无'}",
        ]
        if recent_inv:
            lines.append("近期邀请：" + "；".join(f"{i['host_name']}→{i['guest_name']}({i['status']})" for i in recent_inv))
        return "\n".join(lines)

    def cmd_world_admin(self, *, text: str = "", persona_id: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        arg = str(text or "").strip()
        if arg in {"推进", "tick"}:
            st, is_idle = self.clock.advance_tick(pid)
            return f"已推进角色时钟：{st.state} · {st.activity_label}（idle={is_idle}）"
        if arg in {"列表", "list"}:
            books = self.worldbook.store.list_worldbooks()
            cards = self.worldbook.store.list_cards()
            return f"世界书（{len(books)}）：{'、'.join(b.name for b in books[:8]) or '无'}\n角色卡（{len(cards)}）：{'、'.join(c.name for c in cards[:8]) or '无'}"
        clk = self.clock.get_state(pid)
        return f"群间世界 v2 运行中｜角色：{pid}｜状态：{clk.state}({clk.activity_label})｜世界书：{len(self.worldbook.store.list_worldbooks())} 本"

    # ---- Horizons Chat Commands ----

    def cmd_anli(
        self,
        *,
        text: str,
        sender_id: str = "anon",
        sender_name: str = "群友",
        group_id: str = "",
        persona_id: str = "",
        now: float | None = None,
    ) -> str:
        clean = str(text or "").strip()
        if not clean:
            return "用法：/安利 <链接 或 书名/想安利的内容>"
        cfg = self._cfg()
        ts = time.time() if now is None else float(now)
        day_key = time.strftime("%Y-%m-%d", time.localtime(ts))
        m_limit = max(1, int(cfg.get("anli_daily_per_member") or 10))
        g_limit = max(1, int(cfg.get("anli_daily_per_group") or 30))
        mk = (day_key, f"m:{sender_id}")
        gk = (day_key, f"g:{group_id or 'private'}")
        if self._anli_daily.get(mk, 0) >= m_limit:
            return f"你今天已经安利了 {m_limit} 次，明天再继续吧。"
        if group_id and self._anli_daily.get(gk, 0) >= g_limit:
            return f"本群今日安利名额（{g_limit}）已满，明天再投递吧。"
        pid = self.resolve_persona_id(persona_id)
        m_url = _URL_RE.search(clean)
        url = m_url.group(0) if m_url else ""
        title = clean.replace(url, "").strip()[:80] or (url[:80] if url else clean[:80])
        cand = HorizonCandidate(
            persona_id=pid,
            source_id="anli",
            provider_id="clippings",
            source_kind="clippings",
            external_id=new_uid("anli_"),
            title=title,
            creator=sender_name,
            summary=f"来自 {sender_name} 的安利：{clean[:240]}",
            url=url,
            full_text=clean[:2000],
            content_ready=True,
            status="new",
            published_at=ts,
            meta={"recommended_by": sender_name, "group_id": group_id},
        )
        self.horizons.store.upsert_candidate(cand)
        self._anli_daily[mk] = self._anli_daily.get(mk, 0) + 1
        if group_id:
            self._anli_daily[gk] = self._anli_daily.get(gk, 0) + 1
        return f"收到来自 {sender_name} 的安利「{title}」，已加入待阅读见闻队列！"

    def cmd_horizons_opt_out(self, *, text: str = "", scope_key: str = "global") -> str:
        topic = str(text or "").strip()[:60]
        bucket = self._opt_outs.setdefault(scope_key, set())
        if topic:
            bucket.add(topic)
            return f"已为你屏蔽见闻话题「{topic}」。"
        bucket.add("*")
        return "已暂停本会话的见闻主动分享，随时可用 /见闻恢复 重新开启。"

    def cmd_horizons_opt_in(self, *, text: str = "", scope_key: str = "global") -> str:
        topic = str(text or "").strip()[:60]
        bucket = self._opt_outs.setdefault(scope_key, set())
        if topic:
            bucket.discard(topic)
            return f"已恢复见闻话题「{topic}」。"
        bucket.clear()
        return "已恢复本会话的见闻主动分享！"

    def is_opted_out(self, scope_key: str, topic: str = "") -> bool:
        bucket = self._opt_outs.get(scope_key)
        if not bucket:
            return False
        return "*" in bucket or (bool(topic) and topic in bucket)

    def cmd_co_reading_progress(self, *, text: str = "", persona_id: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        books = self.horizons.store.list_books(pid)
        if not books:
            return "书架上还没有连载或电子书。"
        arg = str(text or "").strip()
        if not arg:
            return "【共读进度】\n" + "\n".join(
                f"• 《{b['title']}》：第 {b.get('chapter_index', 0)} / {b.get('total_chapters', 0)} 章（{b.get('status', 'reading')}）"
                for b in books[:6]
            )
        m = _CHAPTER_RE.search(arg)
        target_ch = int(m.group(1)) if m else None
        title_hint = _CHAPTER_RE.sub("", arg).strip()
        book = next((b for b in books if title_hint and title_hint in b["title"]), books[0])
        if target_ch is not None:
            book["chapter_index"] = max(0, target_ch)
            self.horizons.store.save_book(pid, book)
            return f"已更新《{book['title']}》共读进度至第 {book['chapter_index']} 章！"
        return f"《{book['title']}》当前共读进度：第 {book.get('chapter_index', 0)} / {book.get('total_chapters', 0)} 章。"

    # ---- LLM Tools ----

    def tool_get_world_state(self, *, persona_id: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        journal = self.cmd_world_journal(persona_id=pid)
        eco = self.subsystems.get_ecology(pid)
        ks = self.subsystems.get_keepsakes(pid)
        slot_titles = [s.get("title", "") for s in ks["slot_list"][:4] if s.get("title")]
        extra = (
            f"\n花园：花圃({eco['flowerbed']['stage']}) / 菜畦({eco['veg_patch']['stage']})"
            f"\n桌面与窗台陈列：{'、'.join(slot_titles) or '暂无'}"
        )
        return journal + extra

    def tool_deliver_mailbox(self, *, title: str, message: str = "", sender_name: str = "群友", persona_id: str = "") -> str:
        return self.cmd_cabin_deliver(text=f"{title} {message}".strip(), sender_name=sender_name, persona_id=persona_id)

    def tool_visit_garden(self, *, action: str = "inspect", actor: str = "角色", persona_id: str = "") -> str:
        if str(action or "").strip().lower() in {"water", "浇水"}:
            return self.cmd_cabin_water(sender_name=actor, persona_id=persona_id)
        pid = self.resolve_persona_id(persona_id)
        eco = self.subsystems.get_ecology(pid)
        fb, vp = eco["flowerbed"], eco["veg_patch"]
        pantry = "、".join(f"{k}×{v}" for k, v in eco["pantry"].items() if int(v or 0) > 0) or "空"
        return f"花园实况：花圃 {fb['stage']}({round(float(fb['progress'])*100)}%)；菜畦 {vp['stage']}({round(float(vp['progress'])*100)}%)；储藏室：{pantry}"

    async def tool_capture_postcard(self, *, shot_hint: str = "", persona_id: str = "") -> str:
        res = await self.cmd_cabin_postcard(persona_id=persona_id, shot_hint=shot_hint, now=time.time() + 999999.0)
        return str(res.get("text") or "明信片生成失败。")

    def tool_query_horizons_topics(self, *, persona_id: str = "", group_id: str = "", query: str = "") -> str:
        pid = self.resolve_persona_id(persona_id)
        notes = self.horizons.store.list_notes(pid, review_state="approved", limit=6)
        interests = self.horizons.list_interests(pid)
        topics = self.horizons.store.list_discussions(pid, group_id=group_id, status="open")
        q = str(query or "").strip().lower()
        if q:
            notes = [n for n in notes if q in n.title.lower() or q in n.digest.lower() or q in n.reflection.lower()] or notes[:3]
        lines = ["【近期见闻与兴趣】"]
        if interests:
            lines.append("• 关注话题：" + "、".join(f"{i['topic']}({i['decayed_heat']})" for i in interests[:5]))
        if notes:
            lines.append("• 近期读完：" + "；".join(f"《{n.title}》：{n.reflection[:60] or n.digest[:60]}" for n in notes[:4]))
        if topics:
            lines.append("• 待聊问题：" + "；".join(t.question[:70] for t in topics[:3]))
        return "\n".join(lines) if len(lines) > 1 else "近期还没有已审通过的见闻笔记。"

    def tool_recommend_horizon(self, *, content: str, sender_name: str = "群友", persona_id: str = "") -> str:
        return self.cmd_anli(text=content, sender_id=f"tool:{sender_name}", sender_name=sender_name, persona_id=persona_id)
