"""Tests for full v1 UI parity REST endpoints across World & Horizons v2."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from chat_dynamics.sdk import get_hub, reset_hub
from dynamics_world.main import DynamicsWorldRuntime
from dynamics_world.store.schema import SCHEMA_SQL


@pytest.fixture
def runtime(tmp_path: Path):
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_parity.db")
    yield rt
    rt.dispose()
    reset_hub()


def test_world_cards_export_worldbook_entry_clock_events_outreach_projects(runtime: DynamicsWorldRuntime) -> None:
    hub = get_hub()
    pid = "wb_anan"

    # 1. Card save + SillyTavern V2 export
    card = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/cards",
        body={"name": "夏目安安", "personality": "沉静敏锐", "persona_id": pid, "group_addendum": "群聊简洁自然"},
    ))["data"]
    exported = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/cards/export", query={"card_id": card["id"]}))["data"]
    assert exported["spec"] == "chara_card_v2" and exported["data"]["name"] == "夏目安安"

    # 2. Worldbook entry CRUD (upsert / toggle / delete)
    wb = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/worldbooks", body={"name": "群间设定", "entries": []}))["data"]
    wb = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks/entry",
        body={"book_id": wb["id"], "action": "upsert", "entry": {"uid": "e1", "name": "港口", "keys": ["港口"], "content": "海风习习", "priority": 180}},
    ))["data"]
    assert len(wb["entries"]) == 1 and wb["entries"][0]["enabled"] is True
    wb = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks/entry",
        body={"book_id": wb["id"], "action": "toggle", "entry": {"uid": "e1"}},
    ))["data"]
    assert wb["entries"][0]["enabled"] is False
    wb = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks/entry",
        body={"book_id": wb["id"], "action": "delete", "entry": {"uid": "e1"}},
    ))["data"]
    assert wb["entries"] == []

    # 3. Clock quiet_hours + timezone update
    clk = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/clock",
        body={"persona_id": pid, "quiet_hours": "23:30-07:30", "timezone": "Asia/Tokyo", "mood": "惬意"},
    ))["data"]["clock"]
    assert clk["quiet_hours"] == "23:30-07:30" and clk["timezone"] == "Asia/Tokyo"

    # 4. Events filterable list + delete
    ev1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/events", body={"persona_id": pid, "kind": "diary", "title": "海边散步", "detail": "拾到贝壳"}))["data"]
    asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/events", body={"persona_id": pid, "kind": "observation", "title": "书房整理", "detail": "理顺书签"}))
    filtered = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/events", query={"persona_id": pid, "kind": "diary", "q": "贝壳"}))["data"]
    assert filtered["total"] == 1 and filtered["items"][0]["event_id"] == ev1["event_id"]
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/events", body={"persona_id": pid, "action": "delete", "event_id": ev1["event_id"]}))["data"]["deleted"] is True

    # 5. Outreach create / approve / send / delete
    out = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/outreach", body={"persona_id": pid, "target_umo": "qq:GroupMessage:1", "topic": "问候", "draft_text": "早安"}))["data"]
    out = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/outreach", body={"persona_id": pid, "action": "approve", "intent_id": out["intent_id"]}))["data"]
    assert out["status"] == "claimed"
    assert len(asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/outreach", query={"persona_id": pid}))["data"]["items"]) == 1
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/outreach", body={"persona_id": pid, "action": "delete", "intent_id": out["intent_id"]}))["data"]["deleted"] is True

    # 6. Projects detail + outline edit + delete
    proj = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/projects", body={"persona_id": pid, "action": "start", "title": "短篇集", "outline": "初始大纲", "target_parts": 2}))["data"]
    asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/projects", body={"persona_id": pid, "action": "write", "project_id": proj["project_id"], "title": "第一章", "text": "正文一"}))
    asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/projects", body={"persona_id": pid, "action": "update_outline", "project_id": proj["project_id"], "text": "修订大纲"}))
    detail = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/projects/detail", query={"project_id": proj["project_id"]}))["data"]
    assert detail["outline"] == "修订大纲" and len(detail["parts"]) == 1
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/projects", body={"persona_id": pid, "action": "delete", "project_id": proj["project_id"]}))["data"]["deleted"] is True


def test_map_real_geo_places_keepsakes_and_snapshot_gallery(runtime: DynamicsWorldRuntime) -> None:
    hub = get_hub()
    pid = "wb_anan"

    # Real geo configure / place upsert & delete / reset
    cfg_geo = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/map",
        body={
            "persona_id": pid,
            "action": "configure_real",
            "city": "上海",
            "district": "静安区",
            "name": "静安寺附近住处",
            "latitude": 31.223,
            "longitude": 121.445,
            "geocode": False,
            "refresh_pois": False,
        },
    ))["data"]
    assert cfg_geo["map_type"] == "real" and cfg_geo["city"] == "上海"
    m_place = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/map",
        body={"persona_id": pid, "action": "upsert_place", "place_id": "cafe", "name": "海风咖啡馆", "x": 121.441, "y": 31.221, "kind": "cafe"},
    ))["data"]
    assert any(p["id"] == "cafe" for p in m_place["places"])
    m_del = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/map", body={"persona_id": pid, "action": "delete_place", "place_id": "cafe"}))["data"]
    assert all(p["id"] != "cafe" for p in m_del["places"])
    m_rst = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/map", body={"persona_id": pid, "action": "reset"}))["data"]
    assert m_rst["map_type"] == "real"

    # Keepsake add + delete via slotless keepsakes API
    ks_added = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/keepsakes",
        body={"persona_id": pid, "action": "place", "title": "贝壳标本", "summary": "海边拾得"},
    ))["data"]
    assert any(it["title"] == "贝壳标本" for it in ks_added["items"])
    item_id = next(it["id"] for it in ks_added["items"] if it["title"] == "贝壳标本")
    ks_after = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/keepsakes",
        body={"persona_id": pid, "action": "delete", "item_id": item_id},
    ))["data"]
    assert all(it["id"] != item_id for it in ks_after["items"])

    # Snapshot capture persists to gallery + list + delete (both /snapshot & /postcard aliases)
    pc = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/snapshot", body={"persona_id": pid, "shot_hint": "窗外雨景"}))["data"]
    assert pc["postcard_id"] and pc["renderer"] == "text_only" and pc["caption"]
    gal = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/snapshots", query={"persona_id": pid}))["data"]["items"]
    assert len(gal) == 1 and gal[0]["postcard_id"] == pc["postcard_id"]
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/snapshots", body={"action": "delete", "postcard_id": pc["postcard_id"]}))["data"]["deleted"] is True


def test_horizons_full_parity_sources_bookshelf_candidates_notes_discussions_interests(runtime: DynamicsWorldRuntime) -> None:
    hub = get_hub()
    pid = "wb_anan"

    # 1. Source create + update/toggle + secret preservation
    src = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/horizons/sources",
        body={"persona_id": pid, "source_kind": "bilibili", "name": "B站热门", "config": {"mode": "popular", "cookie": "SESSDATA=secret123"}},
    ))["data"]
    upd = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/horizons/sources",
        body={"persona_id": pid, "action": "update", "source_id": src["source_id"], "name": "B站精选", "enabled": False, "config": {"mode": "popular", "cookie": "********"}},
    ))["data"]
    assert upd["name"] == "B站精选" and upd["enabled"] is False
    assert runtime.store.get_horizon_source(src["source_id"]).config["cookie"] == "SESSDATA=secret123"

    # 2. Bookshelf upload + chapter list + chapter reader + progress update + delete
    bk = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/horizons/bookshelf",
        body={"persona_id": pid, "filename": "ocean.txt", "author": "海洋学者", "text": "第一章 潮汐\n潮汐由引力驱动。\n\n第二章 珊瑚\n珊瑚礁孕育万千生命。"},
    ))["data"]
    ch_meta = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/horizons/bookshelf/chapters", query={"book_id": bk["book_id"]}))["data"]
    assert len(ch_meta["chapters_meta"]) == 2
    ch1 = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/horizons/bookshelf/chapter", query={"book_id": bk["book_id"], "index": 1}))["data"]
    assert "珊瑚礁" in ch1["text"]
    prog = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/horizons/bookshelf",
        body={"persona_id": pid, "action": "update_progress", "book_id": bk["book_id"], "chapter_index": 1, "status": "reading"},
    ))["data"]
    assert prog["chapter_index"] == 1
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/bookshelf", body={"persona_id": pid, "action": "delete", "book_id": bk["book_id"]}))["data"]["deleted"] is True

    # 3. Candidates queue dismiss / restore / delete + Notes edit / delete
    cand = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/clippings", body={"persona_id": pid, "title": "潮间带笔记", "text": "潮间带生物适应干湿交替。"}))["data"]
    asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/candidates", body={"persona_id": pid, "action": "dismiss", "candidate_id": cand["candidate_id"]}))
    assert len(asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/horizons/candidates", query={"persona_id": pid, "status": "skipped"}))["data"]["items"]) == 1
    asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/candidates", body={"persona_id": pid, "action": "restore", "candidate_id": cand["candidate_id"]}))
    read_res = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/notes", body={"persona_id": pid, "action": "read_now"}))["data"]
    note_id = read_res["note"]["note_id"]
    edited = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/notes", body={"persona_id": pid, "action": "edit", "note_id": note_id, "reflection": "修订后的手记随感"}))["data"]
    assert edited["reflection"] == "修订后的手记随感"
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/notes", body={"persona_id": pid, "action": "delete", "note_id": note_id}))["data"]["deleted"] is True

    # 4. Discussions CRUD + Interests upsert/boost/delete
    disc = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/discussions", body={"persona_id": pid, "group_id": "g1", "topic": "潮汐", "question": "大家喜欢看海吗？"}))["data"]
    disc_u = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/discussions", body={"persona_id": pid, "action": "update", "topic_id": disc["topic_id"], "status": "used"}))["data"]
    assert disc_u["status"] == "used"
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/discussions", body={"persona_id": pid, "action": "delete", "topic_id": disc["topic_id"]}))["data"]["deleted"] is True

    it = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/interests", body={"persona_id": pid, "topic": "海洋生物", "summary": "喜欢观察潮间带"}))["data"]
    boosted = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/interests", body={"persona_id": pid, "action": "boost", "interest_id": it["interest_id"], "delta": 1.0}))["data"]
    assert boosted["heat_score"] > it["heat_score"]
    assert asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/horizons/interests", body={"persona_id": pid, "action": "delete", "interest_id": it["interest_id"]}))["data"]["deleted"] is True


def test_schema_v1_to_v2_live_upgrade_adds_postcards_without_data_loss(tmp_path: Path) -> None:
    db_file = tmp_path / "existing_v1_live.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(SCHEMA_SQL)
    conn.execute("CREATE TABLE _sdk_schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version', '1')")
    conn.execute("INSERT INTO persona_clock VALUES ('wb_anan', '{\"persona_id\":\"wb_anan\",\"mood\":\"平静\"}', 1000.0)")
    conn.commit()
    conn.close()

    reset_hub()
    rt = DynamicsWorldRuntime(db_path=db_file)
    try:
        assert rt.clock.get_state("wb_anan").mood == "平静"
        rt.store.save_postcard({"postcard_id": "pc1", "persona_id": "wb_anan", "data_url": "data:image/svg+xml;base64,AA=="})
        assert len(rt.store.list_postcards("wb_anan")) == 1
    finally:
        rt.dispose()
        reset_hub()


def test_world_config_batch_toggle_and_horizons_templates(runtime: DynamicsWorldRuntime) -> None:
    hub = get_hub()

    # 1. GET/POST /api/dynamics/world/config + live apply + reset
    cfg_res = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/config"))["data"]
    assert "schema" in cfg_res and "horizons_daily_read_limit" in cfg_res["schema"]
    assert cfg_res["config"]["horizons_daily_read_limit"] == 4

    upd = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/config",
        body={"config": {"horizons_daily_read_limit": 9, "horizons_review_mode": "llm_then_human", "worldbook_max_entries": 18}},
    ))["data"]
    assert upd["config"]["horizons_daily_read_limit"] == 9
    assert runtime.horizons.daily_read_limit == 9
    assert runtime.horizons.review_mode == "llm_then_human"
    assert runtime.worldbook.max_entries == 18

    rst = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/config", body={"action": "reset"}))["data"]
    assert rst["config"]["horizons_daily_read_limit"] == 4
    assert runtime.horizons.daily_read_limit == 4

    # 2. POST /api/dynamics/world/worldbooks/batch_toggle
    wb = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks",
        body={"name": "批量测试", "entries": [
            {"uid": "u1", "name": "条1", "keys": ["a"], "content": "c1", "enabled": True},
            {"uid": "u2", "name": "条2", "keys": ["b"], "content": "c2", "enabled": True},
            {"uid": "u3", "name": "条3", "keys": ["c"], "content": "c3", "enabled": True},
        ]},
    ))["data"]
    bt = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks/batch_toggle",
        body={"book_id": wb["id"], "uids": ["u1", "u3"], "enabled": False},
    ))["data"]
    assert bt["affected"] == 2
    states = {e["uid"]: e["enabled"] for e in bt["book"]["entries"]}
    assert states == {"u1": False, "u2": True, "u3": False}

    # 3. GET /api/dynamics/world/horizons/templates covers all 5 source kinds
    tpls = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/horizons/templates"))["data"]["items"]
    kinds = {t["source_kind"] for t in tpls}
    assert kinds == {"bilibili", "rss", "ebook", "video_media", "clippings"}
    assert all(t.get("fields") and t.get("default_config") is not None for t in tpls)


def test_full_config_schema_groups_secret_masking_reset_group_and_draft_worldbook_preview(runtime: DynamicsWorldRuntime) -> None:
    hub = get_hub()

    # 1. Full grouped config_schema.json payload (>= 85 keys across 6 groups)
    cfg_payload = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/config"))["data"]
    assert len(cfg_payload["groups"]) == 6
    assert cfg_payload["total_keys"] >= 85
    assert cfg_payload["config"]["bilibili_shared_cookie_set"] is False

    # 2. Secret field masking + preservation on masked round-trip + single-group reset
    saved = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/config",
        body={"config": {"bilibili_shared_cookie": "SESSDATA=topsecret", "horizons_daily_read_limit": 12, "worldbook_max_chars": 9000}},
    ))["data"]
    assert saved["config"]["bilibili_shared_cookie_set"] is True
    assert saved["config"]["bilibili_shared_cookie"] != "SESSDATA=topsecret"
    assert "horizons_daily_read_limit" in saved["modified_keys"]
    assert "worldbook_max_chars" in saved["modified_keys"]

    # Round-trip with masked secret preserves real secret
    asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/config",
        body={"config": {"bilibili_shared_cookie": saved["config"]["bilibili_shared_cookie"], "horizons_daily_read_limit": 11}},
    ))
    assert runtime.config_service.effective()["bilibili_shared_cookie"] == "SESSDATA=topsecret"

    # Single-group reset resets ONLY horizons_poll_quota, keeping worldbook_max_chars modified!
    after_grp_reset = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/config",
        body={"reset": True, "group_id": "horizons_poll_quota"},
    ))["data"]
    assert after_grp_reset["config"]["horizons_daily_read_limit"] == 4
    assert after_grp_reset["config"]["worldbook_max_chars"] == 9000

    # 3. Worldbook live preview with draft_config overrides & budget_pct
    asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks",
        body={"name": "预算测试", "entries": [
            {"uid": "c1", "name": "常驻1", "constant": True, "content": "A" * 120, "priority": 200},
            {"uid": "c2", "name": "常驻2", "constant": True, "content": "B" * 120, "priority": 190},
            {"uid": "k1", "name": "关键词1", "keys": ["灯塔"], "content": "老灯塔在海湾尽头。", "priority": 150},
        ]},
    ))
    prev = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/worldbooks",
        body={
            "action": "preview",
            "text": "今晚去灯塔散步",
            "draft_config": {"max_constant_entries": 1, "worldbook_max_entries": 5, "worldbook_max_chars": 500, "inject_mode": "both"},
        },
    ))["data"]
    assert prev["constant_count"] == 1
    assert prev["keyword_count"] == 1
    assert prev["max_chars"] == 500
    assert prev["used_chars"] > 0 and 0 < prev["budget_pct"] <= 100.0
    assert prev["inject_mode"] == "both"


def test_works_and_schedule_apis_overview_and_scene_fallback(runtime: DynamicsWorldRuntime) -> None:
    from dynamics_world.models import CreativeProject

    hub = get_hub()
    pid = "wb_natsuume_anan"

    # 1. Seed a real written story + a commitment + carrier notes in room_scenes
    runtime.store.save_project(CreativeProject(
        project_id="project_cat",
        persona_id=pid,
        title="不肯问答案的猫",
        outline="一只总在门槛前停步的猫",
        status="completed",
        stage="completed",
        kind="story",
        carrier_name="随身素描本",
        target_parts=2,
        chapters=[
            {"index": 1, "title": "构思", "stage": "concept", "carrier_name": "随身素描本", "note_id": "n1", "text": "猫从不问答案，只看窗台上的影子。"},
            {"index": 2, "title": "定稿", "stage": "revision", "carrier_name": "随身素描本", "note_id": "n2", "text": "雨停之后，猫把爪印留在木阶上。"},
        ],
    ))
    runtime.store.save_project(CreativeProject(
        project_id="commit_1",
        persona_id=pid,
        title="约好明天分享书评",
        stage="commitment",
        kind="commitment",
    ))
    runtime.store.save_scene(pid, 2, {
        "persona_id": pid,
        "revision": 2,
        "cabin_style": "cottage",
        "carrier_notes": [{"id": "cn1", "carrier": "随身素描本", "title": "午后速记", "text": "窗外有两只麻雀。", "created_at": 1000.0}],
        "items": {
            "item_nb": {
                "name": "随身素描本",
                "notes": [{"id": "n_fb", "title": "构思草稿", "text": "那只手在翻页时总会微微发抖。", "created_at": 2000.0}],
            }
        },
        "projects": {
            "project_hand": {
                "id": "project_hand",
                "title": "会抖的那只手",
                "status": "active",
                "stage": "revision",
                "target_parts": 3,
                "records": [{"item_id": "item_nb", "record_id": "n_fb", "role": "draft"}],
            }
        },
    })

    # 2. Seed rich PersonaClockState (schedule, agenda, body, growth, keyframes) and verify clock.save preserves it!
    clk = runtime.clock.get_state(pid)
    clk.plan_date = "2026-12-01"
    clk.subjective_state = "刚收拾完书桌，窗外很安静。"
    clk.body = {
        "energy": 82,
        "satiety": 74,
        "hydration": 68,
        "reasons": [
            {"kind": "chores", "from": 1796090000.0, "until": 1796093600.0, "text": "已确认活动消耗精力"},
            {"kind": "chores", "text": "已确认活动消耗精力"},
            {"kind": "walk"},
            "刚喝完温茶",
            "",
        ],
    }
    clk.growth = {"gardening": 5, "writing": 12}
    clk.daily_plan = [
        {"id": "p1", "start": 1796054400.0, "end": 1796077800.0, "activity": "夜间熟睡", "fact_kind": "plan"},
        {"id": "p2", "start": 1796097600.0, "end": 1796101200.0, "activity": "午间读书与写手稿", "fact_kind": "plan"},
    ]
    clk.agenda = list(clk.daily_plan)
    clk.timeline_keyframes = [{"occurred": 1796098000.0, "kind": "pose", "payload": {"clock_label": "12:06", "weather_label": "晴", "place_name": "书房", "pose": "writing"}}]
    runtime.store.save_clock(clk)
    # Trigger a normal clock transition and ensure rich fields are NOT dropped!
    runtime.clock.transition(pid, mood="专注")
    reloaded = runtime.clock.get_state(pid)
    assert reloaded.subjective_state == "刚收拾完书桌，窗外很安静。"
    assert len(reloaded.daily_plan) == 2 and reloaded.body["energy"] == 82

    # 3. GET /api/dynamics/world/works returns stories sorted first (incl. scene fallback) + commitments + carrier_notes
    works = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/works", query={"persona_id": pid}))["data"]
    titles = [p["title"] for p in works["projects"]]
    assert "不肯问答案的猫" in titles and "会抖的那只手" in titles
    assert titles[0] == "不肯问答案的猫"
    assert len(works["commitments"]) == 1
    assert len(works["carrier_notes"]) == 2

    # 4. GET /api/dynamics/world/schedule + POST /api/dynamics/world/schedule upsert & delete
    sched = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/schedule", query={"persona_id": pid, "date": "2026-12-01"}))["data"]
    assert sched["plan_date"] == "2026-12-01"
    assert "2026-12-01" in sched["available_dates"]
    assert sched["body"]["energy"] == 82 and sched["growth"]["writing"] == 12
    assert len(sched["daily_plan"]) == 2 and sched["daily_plan"][0]["start_label"]
    assert len(sched["keyframes"]) == 1 and sched["keyframes"][0]["place_name"] == "书房"

    sched_add = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/schedule",
        body={"persona_id": pid, "action": "upsert", "item": {"id": "p_custom", "date": "2026-12-01", "start_label": "15:00", "end_label": "16:30", "activity": "院子浇花"}},
    ))["data"]
    assert any(x["id"] == "p_custom" and x["activity"] == "院子浇花" for x in sched_add["daily_plan"])
    sched_del = asyncio.run(hub.panel.dispatch(
        "POST", "/api/dynamics/world/schedule",
        body={"persona_id": pid, "action": "delete", "item": {"id": "p_custom"}},
    ))["data"]
    assert all(x["id"] != "p_custom" for x in sched_del["daily_plan"])

    # 5. GET /api/dynamics/world/overview exposes works_count, schedule_count, body, subjective_state
    ov = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/overview", query={"persona_id": pid}))["data"]
    assert ov["works_count"] == 2 and ov["schedule_count"] == 2
    assert ov["body"]["energy"] == 82 and ov["subjective_state"] == "刚收拾完书桌，窗外很安静。"
    assert ov["body"]["reasons"] == ["已确认活动消耗精力", "walk", "刚喝完温茶"]

    # 6. Regression: body.reasons normalized to deduplicated list[str], and omitting persona_id / passing "default" auto-resolves real persona
    assert sched["body"]["reasons"] == ["已确认活动消耗精力", "walk", "刚喝完温茶"]
    for q in ({}, {"persona_id": "default"}):
        auto_works = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/works", query=q))["data"]
        assert auto_works["persona_id"] == pid and auto_works["works_count"] == 2
        auto_sched = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/schedule", query=q))["data"]
        assert auto_sched["persona_id"] == pid and auto_sched["body"]["reasons"] == ["已确认活动消耗精力", "walk", "刚喝完温茶"]



