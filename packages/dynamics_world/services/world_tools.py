"""Catalog definitions and natural LLM tool implementations for Dynamics World & Horizons."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

from ..adapters.bilibili import parse_bilibili_video_ref
from ..adapters.ssrf import SSRFBlockedError, clean_external_text, clean_inline_field, validate_url_sync
from ..models import HorizonCandidate, new_uid

_URL_RE = re.compile(r"https?://[^\s<>\"'\]）)》】]+", re.I)
_TRAILING_CHAPTER_RE = re.compile(r"(?:^|\s+)(?:第\s*(\d+)\s*(?:章|话|节|回)?|(\d+)\s*(?:章|话|节|回))$")
_URL_TRAIL_PUNCT = ".,;:!?，。；：！？"


def build_world_catalog(*, legacy_on: bool) -> dict[str, Any]:
    """Return structured metadata of all World & Horizons commands and natural LLM tools."""
    commands = [
        {"name": "世界手账", "aliases": ["今日手账", "world_journal"], "usage": "/世界手账", "scope": "world", "enabled": True, "desc": "查看今日角色日程、位置天气、精力与近况"},
        {"name": "随手拍", "aliases": ["小屋实况", "cabin", "snapshot"], "usage": "/随手拍 [镜头提示]", "scope": "world", "enabled": True, "desc": "联动视觉工坊拍摄一张当前生活随手拍（无图时返回文字实况）"},
        {"name": "书架", "aliases": ["bookshelf", "小屋书架"], "usage": "/书架", "scope": "world", "enabled": True, "desc": "查看阅读书架、写作手稿与近期笔记"},
        {"name": "群间世界", "aliases": ["dworld"], "usage": "/群间世界 [列表|角色卡|推进]", "scope": "admin", "enabled": True, "desc": "查看或推进群间世界状态（管理员）"},
        {"name": "安利", "aliases": ["anli", "推荐"], "usage": "/安利 <链接或书名/话题>", "scope": "horizons", "enabled": True, "desc": "向角色见闻队列投递安利内容"},
        {"name": "见闻退订", "aliases": [], "usage": "/见闻退订 [话题名]", "scope": "horizons", "enabled": True, "desc": "退订本群见闻主动分享或屏蔽指定话题"},
        {"name": "见闻恢复", "aliases": [], "usage": "/见闻恢复 [话题名]", "scope": "horizons", "enabled": True, "desc": "恢复本群见闻主动分享或取消屏蔽话题"},
        {"name": "共读进度", "aliases": ["共读", "reading_progress"], "usage": "/共读进度 [书名] [第X章]", "scope": "horizons", "enabled": True, "desc": "查看或同步书架连载共读进度"},
        {"name": "小屋", "aliases": ["小屋帮助", "cabin_help"], "usage": "/小屋", "scope": "world", "legacy": True, "enabled": legacy_on, "desc": "传统帮助指令（默认关闭，推荐直接自然对话）"},
        {"name": "投递", "aliases": [], "usage": "/投递 <物品名称> [留言]", "scope": "world", "legacy": True, "enabled": legacy_on, "desc": "传统送礼指令（默认关闭，推荐直接聊天送东西）"},
        {"name": "浇水", "aliases": ["water", "花园浇水"], "usage": "/浇水", "scope": "world", "legacy": True, "enabled": legacy_on, "desc": "传统花园浇水指令（默认关闭，需同时开启园艺爱好）"},
        {"name": "探访", "aliases": [], "usage": "/探访", "scope": "world", "legacy": True, "enabled": legacy_on, "desc": "传统亲友动态查看指令（默认关闭）"},
    ]
    tools = [
        {"name": "get_dynamics_world_state", "scope": "world", "desc": "获取角色当前位置（居家房间/现实城市POI）、天气路况、日程、随身物件与近况"},
        {"name": "receive_gift_or_item", "scope": "world", "desc": "在自然对话中记录群友送的小礼物或身边物件"},
        {"name": "take_life_snapshot", "scope": "world", "desc": "联动视觉工坊拍摄一张当前生活随手拍（未安装时返回自然文字实况）"},
        {"name": "explore_nearby_places", "scope": "world", "desc": "查询角色所在城市的周边真实咖啡馆、书店、公园、餐厅与路况"},
        {"name": "manage_home_or_hobby", "scope": "world", "desc": "切换居家房间、拿取/放下随身物件，或在启用园艺/料理爱好时照料花草与做饭"},
        {"name": "query_horizons_topics", "scope": "horizons", "desc": "查询角色近期见闻阅读笔记、阶段兴趣与待聊话题"},
        {"name": "recommend_horizon_content", "scope": "horizons", "desc": "将用户推荐的链接或主题加入见闻候选阅读队列"},
    ]
    return {"commands": commands, "tools": tools, "commands_count": len(commands), "tools_count": len(tools)}


def run_tool_get_world_state(cmd_svc: Any, *, persona_id: str = "") -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    pid = cmd_svc.resolve_persona_id(persona_id)
    journal = cmd_svc.cmd_world_journal(persona_id=pid)
    extras: list[str] = []
    ks = cmd_svc.subsystems.get_keepsakes(pid)
    raw_items = ks.get("items") if isinstance(ks.get("items"), list) else (ks.get("slot_list") or [])
    item_titles = [
        f"{it.get('title', '')}" + (f"({it['sender']}送)" if it.get("sender") else "")
        for it in raw_items[:4]
        if isinstance(it, dict) and it.get("title")
    ]
    if item_titles:
        extras.append("身边物件与礼物：" + "、".join(item_titles))
    eco = cmd_svc.subsystems.get_ecology(pid)
    if bool(eco.get("enabled", False)):
        extras.append(f"园艺/料理爱好：花圃({eco['flowerbed']['stage']}) / 菜畦({eco['veg_patch']['stage']})")
    return journal + ("\n" + "\n".join(extras) if extras else "")


async def run_tool_take_life_snapshot(
    cmd_svc: Any,
    *,
    shot_hint: str = "",
    persona_id: str = "",
    umo: str = "",
    sender_id: str = "",
    now: float | None = None,
) -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    try:
        from chat_dynamics.sdk.snapshot_turn import current
    except ImportError:  # Older Core versions keep the original gallery-only behavior.
        binding = None
    else:
        binding = current()
    if binding is not None and not binding.claim(umo, sender_id, persona_id):
        return "本轮不能再次拍照。不要重试或声称又发了一张。"
    cd_key = umo or f"tool:{sender_id or persona_id or 'anon'}"
    res = await cmd_svc.cmd_life_snapshot(
        persona_id=persona_id,
        shot_hint=shot_hint,
        umo=umo,
        sender_id=sender_id,
        bypass_cooldown=False,
        cooldown_key=cd_key,
        now=now,
    )
    text = str(res.get("text") or "随手拍生成失败。")
    snap = res.get("snapshot") if isinstance(res.get("snapshot"), dict) else {}
    if res.get("ok") and snap.get("renderer") == "visual_media":
        # Never send directly. The current reply can still be interrupted or cancelled.
        handle = getattr(cmd_svc.snapshot, "handle", None)
        path = str(snap.get("file_path") or "").strip()
        job_id = str(snap.get("job_id") or "").strip()
        if (binding is not None and path and job_id and Path(path).suffix.lower() in {".jpg", ".png", ".jpeg", ".webp"}
                and await asyncio.to_thread(Path(path).is_file) and not getattr(handle, "disposed", False)):
            if binding.attach(path, job_id):
                return "随手拍已保存到画廊，照片已附在本轮回复中，等待发送。用一句口语配文即可，不要重复拍摄。"
        return "随手拍已存入画廊，但未附到当前回复。不要说已经发出，也不要重复拍摄。"
    if res.get("ok"):
        return f"{text}\n本次没有生成照片。不要声称已拍摄或发送，也不要重复拍摄。"
    return text


def run_tool_explore_nearby_places(
    cmd_svc: Any, *, query: str = "", kind: str = "", persona_id: str = ""
) -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    pid = cmd_svc.resolve_persona_id(persona_id)
    geo_getter = getattr(cmd_svc.geo_weather, "get_geo_cached", None)
    geo = geo_getter(pid) if callable(geo_getter) else cmd_svc.geo_weather.get_map(pid)
    pois_fn = getattr(cmd_svc.geo_weather, "list_nearby_pois", None)
    pois = pois_fn(pid, limit=12) if callable(pois_fn) else [
        p for p in (geo.get("places") or []) if isinstance(p, dict) and p.get("kind") != "home"
    ]
    q_low = str(query or "").strip().lower()
    k_low = str(kind or "").strip().lower()
    filtered: list[dict[str, Any]] = []
    for p in pois:
        if not isinstance(p, dict):
            continue
        pname = str(p.get("name") or "")
        pkind = str(p.get("kind") or "")
        paddr = str(p.get("address") or "")
        if k_low and k_low not in pkind.lower():
            continue
        if q_low and q_low not in pname.lower() and q_low not in pkind.lower() and q_low not in paddr.lower():
            continue
        filtered.append(p)
    shown = filtered[:8] if filtered else pois[:6]

    city = str(geo.get("city") or "").strip()
    district = str(geo.get("district") or "").strip()
    area = "·".join(x for x in (city, district) if x) or "当前区域"
    lines = [f"【{area} 周边地点与路况】"]
    traffic = geo.get("traffic_hint") if isinstance(geo.get("traffic_hint"), dict) else {}
    if traffic.get("summary"):
        lines.append(f"• 周边路况：{traffic['summary']}")
    if shown:
        for p in shown:
            dist = f"（约{int(p['distance_m'])}m）" if p.get("distance_m") else ""
            addr = f" - {p['address']}" if p.get("address") else ""
            lines.append(f"• {p.get('name', '未命名地点')} [{p.get('kind', 'place')}]{dist}{addr}")
    else:
        lines.append("• 周边地点池暂无缓存，可在控制台配置现实城市并刷新周边地点池。")
    return "\n".join(lines)


def run_tool_manage_home_or_hobby(
    cmd_svc: Any,
    *,
    action: str = "inspect",
    target: str = "",
    actor: str = "角色",
    persona_id: str = "",
) -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    pid = cmd_svc.resolve_persona_id(persona_id)
    act = str(action or "inspect").strip().lower()
    if act in {"enter", "take", "put", "depart", "return_home"}:
        try:
            sc = cmd_svc.scenes.perform_action(pid, kind=act, target=str(target or ""))
        except ValueError as exc:
            return f"无法执行该动作：{exc}"
        loc_disp, _, _ = cmd_svc._format_unified_location(pid)
        carrying = "、".join(str(x) for x in (sc.get("carrying") or [])[:4]) or "空手"
        return f"已更新生活状态：当前位置 {loc_disp}｜随身物品：{carrying}"
    if act in {"inspect_home", "home"}:
        loc_disp, sc, _ = cmd_svc._format_unified_location(pid)
        rooms = sc.get("rooms") if isinstance(sc.get("rooms"), dict) else {}
        room_names = "、".join(str(v.get("name") or k) for k, v in rooms.items() if isinstance(v, dict)) or "书房、卧室、客厅、厨房"
        carrying = "、".join(str(x) for x in (sc.get("carrying") or [])[:4]) or "无"
        return f"当前位置：{loc_disp}｜家里房间：{room_names}｜随身物品：{carrying}"

    eco = cmd_svc.subsystems.get_ecology(pid)
    if not bool(eco.get("enabled", False)):
        loc_disp, sc, _ = cmd_svc._format_unified_location(pid)
        carrying = "、".join(str(x) for x in (sc.get("carrying") or [])[:4]) or "无"
        return f"当前位置：{loc_disp}｜随身物品：{carrying}。（当前人设未启用园艺/料理爱好，可在控制台开启）"

    if act in {"water", "浇水"}:
        eco2 = cmd_svc.subsystems.water_garden(pid, actor=actor)
        fb, vp = eco2["flowerbed"], eco2["veg_patch"]
        return (
            f"浇水完成！花圃：{fb['stage']}({round(float(fb['progress']) * 100)}%)；"
            f"菜畦：{vp['stage']}({round(float(vp['progress']) * 100)}%)。"
        )
    if act in {"cook", "做饭", "泡茶"}:
        eco2 = cmd_svc.subsystems.cook_meal(pid, title=str(target or ""), kind="tea" if act == "泡茶" else "meal")
        latest = (eco2.get("recent_meals") or [{}])[0]
        return f"做好了「{latest.get('title') or target or '家常小点'}」！"
    fb, vp = eco["flowerbed"], eco["veg_patch"]
    pantry = "、".join(f"{k}×{v}" for k, v in (eco.get("pantry") or {}).items() if int(v or 0) > 0) or "空"
    return (
        f"爱好实况：花圃 {fb['stage']}({round(float(fb['progress']) * 100)}%)；"
        f"菜畦 {vp['stage']}({round(float(vp['progress']) * 100)}%)；食材：{pantry}"
    )


def run_tool_query_horizons_topics(
    cmd_svc: Any, *, persona_id: str = "", group_id: str = "", query: str = ""
) -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    pid = cmd_svc.resolve_persona_id(persona_id)
    notes = cmd_svc.horizons.store.list_notes(pid, review_state="approved", limit=6)
    interests = cmd_svc.horizons.list_interests(pid)
    topics = cmd_svc.horizons.store.list_discussions(pid, group_id=group_id, status="open")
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


def run_cmd_anli(
    cmd_svc: Any,
    *,
    text: str,
    sender_id: str = "anon",
    sender_name: str = "群友",
    group_id: str = "",
    persona_id: str = "",
    now: float | None = None,
) -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    clean = str(text or "").strip()
    if not clean:
        return "用法：/安利 <链接 或 书名/想安利的内容>"
    cfg = cmd_svc._cfg()
    ts = time.time() if now is None else float(now)
    day_key = time.strftime("%Y-%m-%d", time.localtime(ts))
    m_limit = max(1, int(cfg.get("anli_daily_per_member") or 10))
    g_limit = max(1, int(cfg.get("anli_daily_per_group") or 30))
    mk = (day_key, f"m:{sender_id}")
    gk = (day_key, f"g:{group_id or 'private'}")
    if cmd_svc._anli_daily.get(mk, 0) >= m_limit:
        return f"你今天已经安利了 {m_limit} 次，明天再继续吧。"
    if group_id and cmd_svc._anli_daily.get(gk, 0) >= g_limit:
        return f"本群今日安利名额（{g_limit}）已满，明天再投递吧。"
    pid = cmd_svc.resolve_persona_id(persona_id)
    m_url = _URL_RE.search(clean)
    raw_url = m_url.group(0).rstrip(_URL_TRAIL_PUNCT) if m_url else ""
    bili_ref = parse_bilibili_video_ref(raw_url or clean)
    if not bili_ref and not raw_url:
        for tok in clean.split():
            bili_ref = parse_bilibili_video_ref(tok.strip(_URL_TRAIL_PUNCT))
            if bili_ref:
                break
    url = raw_url or (str(bili_ref.get("canonical_url") or "") if bili_ref else "")
    if url:
        try:
            url = validate_url_sync(url, allow_private=False, require_dns=False)
        except SSRFBlockedError:
            return "安利链接未通过安全校验（仅支持公开的 HTTP/HTTPS 链接）。"
    raw_title = (clean.replace(raw_url, "").strip() if raw_url else clean).strip()
    title = clean_inline_field(raw_title or url or clean, max_chars=80) or "群友安利"
    if bili_ref:
        prov_id, src_kind, ready, full_txt = "builtin:bilibili", "bilibili", False, ""
        meta = {"recommended_by": sender_name, "group_id": group_id, "bvid": bili_ref.get("bvid") or ""}
    elif url:
        prov_id, src_kind, ready, full_txt = "builtin:clippings", "clippings", False, ""
        meta = {"recommended_by": sender_name, "group_id": group_id}
    else:
        prov_id, src_kind, ready, full_txt = "builtin:clippings", "clippings", True, clean_external_text(clean, max_chars=2000)
        meta = {"recommended_by": sender_name, "group_id": group_id}
    cand = HorizonCandidate(
        persona_id=pid, source_id="anli", provider_id=prov_id, source_kind=src_kind,
        external_id=new_uid("anli_"), title=title,
        creator=clean_inline_field(sender_name, max_chars=60) or "群友",
        summary=clean_inline_field(f"来自 {sender_name} 的安利：{clean[:240]}", max_chars=280),
        url=url, full_text=full_txt, content_ready=ready, status="new", published_at=ts, meta=meta,
    )
    cmd_svc.horizons.store.upsert_candidate(cand)
    cmd_svc._anli_daily[mk] = cmd_svc._anli_daily.get(mk, 0) + 1
    if group_id:
        cmd_svc._anli_daily[gk] = cmd_svc._anli_daily.get(gk, 0) + 1
    return f"收到来自 {sender_name} 的安利「{title}」，已加入待阅读见闻队列！"


def run_cmd_co_reading_progress(
    cmd_svc: Any, *, text: str = "", persona_id: str = "", is_admin: bool = True
) -> str:
    if err := cmd_svc._check_world_enabled():
        return err
    pid = cmd_svc.resolve_persona_id(persona_id)
    books = cmd_svc.horizons.store.list_books(pid)
    if not books:
        return "书架上还没有连载或电子书。"
    arg = str(text or "").strip()
    if not arg:
        return "【共读进度】\n" + "\n".join(
            f"• 《{b['title']}》：第 {b.get('chapter_index', 0)} / {b.get('total_chapters', 0)} 章（{b.get('status', 'reading')}）"
            for b in books[:6]
        )
    target_ch: int | None = None
    title_hint = arg
    m = _TRAILING_CHAPTER_RE.search(arg)
    if m:
        target_ch = int(m.group(1) or m.group(2))
        title_hint = arg[: m.start()].strip()
    elif arg.isdigit() and not any(arg in b["title"] for b in books):
        target_ch = int(arg)
        title_hint = ""
    if title_hint:
        book = next((b for b in books if title_hint in b["title"]), None)
        if book is None:
            return f"书架上未找到与「{title_hint}」匹配的书籍。"
    else:
        book = books[0]
    if target_ch is not None:
        if err := cmd_svc._check_write_permission(is_admin):
            return err
        total_ch = max(0, int(book.get("total_chapters") or 0))
        clamped = max(0, min(target_ch, total_ch)) if total_ch > 0 else max(0, target_ch)
        new_status = "finished" if (total_ch > 0 and clamped >= total_ch) else "reading"
        cmd_svc.horizons.store.update_book_progress(
            book["book_id"],
            chapter_index=clamped,
            status=new_status,
            continuity=book.get("continuity") if isinstance(book.get("continuity"), dict) else {},
        )
        return f"已更新《{book['title']}》共读进度至第 {clamped} 章！"
    return f"《{book['title']}》当前共读进度：第 {book.get('chapter_index', 0)} / {book.get('total_chapters', 0)} 章。"
