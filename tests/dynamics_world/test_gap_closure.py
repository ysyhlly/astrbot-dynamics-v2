"""Gap closure tests: v4 subsystems (residents, ecology, activity, keepsakes, avatars), commands/tools, and config wiring."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from chat_dynamics.sdk import ReplyContext, get_hub, reset_hub
from dynamics_world.main import DynamicsWorldRuntime
from dynamics_world.models import ReadingNote, WorldBook, WorldEntry


def _make_runtime(tmp_path: Path, *, config: dict | None = None) -> tuple[DynamicsWorldRuntime, object]:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_gap.db", config=config or {})
    return rt, get_hub()


def test_v3_to_v4_live_upgrade_and_subsystems_rest_apis(tmp_path: Path) -> None:
    # Simulate an existing v3 live DB and verify clean auto-upgrade to v4
    db_file = tmp_path / "upgrade.db"
    reset_hub()
    rt0 = DynamicsWorldRuntime(db_path=db_file)
    pid = "wb_natsuume_anan"
    rt0.clock.transition(pid, mood="宁静")
    rt0.dispose()
    with sqlite3.connect(db_file) as conn:
        conn.execute("UPDATE _sdk_schema_meta SET value = '3' WHERE key = 'schema_version'")
        conn.execute("DROP TABLE IF EXISTS world_residents")
        conn.commit()

    reset_hub()
    hub = get_hub()
    rt = DynamicsWorldRuntime(db_path=db_file)
    try:
        # 1. Residents & Invitations (with relation field & omitted persona_id auto-resolving to real persona!)
        r1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/residents", body={
            "action": "upsert_resident",
            "resident": {"id": "res_ema", "name": "樱羽艾玛", "relation": "朋友", "description": "明亮亲近人的少女"},
        }))["data"]
        assert r1["persona_id"] == pid and r1["stats"]["total"] == 1 and r1["stats"]["enabled"] == 1

        r2 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/residents", body={
            "action": "toggle_resident", "resident_id": "res_ema", "enabled": False,
        }))["data"]
        assert r2["stats"]["enabled"] == 0

        r3 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/residents", body={
            "action": "create_invitation", "host": pid, "guest": "res_ema", "reason": "下午茶邀约",
        }))["data"]
        assert len(r3["invitations"]) == 1
        inv = r3["invitations"][0]
        assert inv["guest_name"] == "樱羽艾玛" and inv["status"] == "pending"

        r4 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/residents", body={
            "action": "respond_invitation", "invitation_id": inv["id"], "status": "accepted",
        }))["data"]
        assert r4["invitations"][0]["status"] == "accepted"

        # 2. Ecology: defaults to enabled=False, toggle ON -> water -> progress increases + cook
        eco0 = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/ecology", query={}))["data"]
        assert eco0["persona_id"] == pid and eco0["enabled"] is False
        eco_on = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/ecology", body={"action": "toggle", "enabled": True}))["data"]
        assert eco_on["enabled"] is True
        p0 = eco_on["flowerbed"]["progress"]
        eco1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/ecology", body={"action": "water", "actor": "安安"}))["data"]
        assert eco1["flowerbed"]["progress"] > p0
        eco2 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/ecology", body={"action": "cook", "kind": "tea"}))["data"]
        assert len(eco2["recent_meals"]) == 1 and eco2["recent_meals"][0]["kind"] == "tea"

        # 3. Keepsakes slotless items + archive/restore lifecycle
        ks1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "place", "title": "晨露花束", "kind": "bouquet", "sender": "小明",
        }))["data"]
        assert any(it["title"] == "晨露花束" for it in ks1["items"])
        ks2 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "place", "title": "晚安薄荷束", "kind": "bouquet", "sender": "小红",
        }))["data"]
        # Slotless keepsakes keep both active items without evicting!
        assert len(ks2["items"]) == 2
        first_id = next(it["id"] for it in ks2["items"] if it["title"] == "晨露花束")
        ks_arch = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "archive", "item_id": first_id,
        }))["data"]
        assert any(it["id"] == first_id for it in ks_arch["archive"])
        ks3 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "restore", "item_id": first_id,
        }))["data"]
        assert any(it["id"] == first_id for it in ks3["items"])

        # 4. 3D Avatars route has been removed
        assert hub.panel.resolve_route("GET", "/api/dynamics/world/avatars") is None
        assert hub.panel.resolve_route("POST", "/api/dynamics/world/avatars") is None

        # 5. Paginated Activity Feed with categories & search
        rt.subsystems.record_activity(pid, kind="movement.arrived", summary="抵达愚园路咖啡馆", source="map")
        rt.subsystems.record_activity(pid, kind="project.write", summary="续写手稿第3章", source="receipt")
        act_all = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/activity", query={"category": "all", "limit": 5, "offset": 0}))["data"]
        assert act_all["total"] >= 6 and len(act_all["items"]) == 5
        assert act_all["counts"]["residents"] >= 3 and act_all["counts"]["room"] >= 3
        assert act_all["counts"]["movement"] >= 1 and act_all["counts"]["projects"] >= 1
        act_mov = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/activity", query={"category": "movement"}))["data"]
        assert act_mov["total"] == 1 and "愚园路咖啡馆" in act_mov["items"][0]["summary"]

        # 6. Overview exposes new summary counts & /commands returns catalog
        ov = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/overview", query={}))["data"]
        assert ov["residents_count"] == 1 and ov["invitations_count"] == 1
        assert ov["ecology_enabled"] is True
        assert ov["keepsakes_count"] >= 2 and ov["activity_count"] >= 6
        assert ov["commands_count"] == 12 and ov["tools_count"] == 7
        cmds = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/commands", query={}))["data"]
        assert len(cmds["commands"]) == 12 and len(cmds["tools"]) == 7
    finally:
        rt.dispose()


def test_world_and_horizons_commands_and_llm_tools(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path, config={"anli_daily_per_member": 2, "cabin_mailbox_cooldown_seconds": 60})
    try:
        pid = "anan"
        rt.clock.transition(pid, mood="愉快", location="书房")
        rt.horizons.store.save_book(pid, {"book_id": "b1", "title": "银河铁道之夜", "chapter_index": 2, "total_chapters": 9})
        rt.horizons.store.save_note(ReadingNote(
            persona_id=pid, source_kind="rss", title="深海生物图鉴",
            digest="介绍了发光水母", reflection="好想画下来", review_state="approved",
        ))

        # Legacy cabin commands are disabled by default with polite natural-language hint
        assert "自然语言" in rt.commands.cmd_cabin_help()
        assert "自然语言" in rt.commands.cmd_cabin_deliver(text="草莓大福", sender_id="u1", persona_id=pid, now=1000.0)
        assert "自然语言" in rt.commands.cmd_cabin_water(sender_name="小雪", persona_id=pid)
        assert "自然语言" in rt.commands.cmd_cabin_visit(persona_id=pid)

        # Primary commands work by default
        assert "今日世界手账" in rt.commands.cmd_world_journal(persona_id=pid)
        assert "银河铁道之夜" in rt.commands.cmd_cabin_bookshelf(persona_id=pid)
        assert "已推进角色时钟" in rt.commands.cmd_world_admin(text="推进", persona_id=pid)
        snap = asyncio.run(rt.commands.cmd_life_snapshot(persona_id=pid, shot_hint="书桌", umo="g1", now=2000.0))
        assert snap["ok"] is True and "生活随手拍" in snap["text"]

        # Enabling legacy_cabin_commands_enabled + ecology unlocks legacy commands
        rt.config_service.update({"legacy_cabin_commands_enabled": True})
        rt.subsystems.set_ecology_enabled(pid, True)
        assert "群间世界与见闻指令" in rt.commands.cmd_cabin_help()
        assert "浇水完成" in rt.commands.cmd_cabin_water(sender_name="小雪", persona_id=pid)
        assert "群外社交圈" in rt.commands.cmd_cabin_visit(persona_id=pid)

        # Mailbox delivery + cooldown enforcement
        assert "已收下" in rt.commands.cmd_cabin_deliver(text="草莓大福 下午茶点心", sender_id="u1", persona_id=pid, now=1000.0)
        assert "冷却中" in rt.commands.cmd_cabin_deliver(text="抹茶卷", sender_id="u1", persona_id=pid, now=1010.0)

        # Anli command + per-member daily quota
        assert "加入待阅读见闻队列" in rt.commands.cmd_anli(text="https://example.com/a 好文章", sender_id="u1", persona_id=pid, now=3000.0)
        assert "加入待阅读见闻队列" in rt.commands.cmd_anli(text="推荐一本绘本", sender_id="u1", persona_id=pid, now=3001.0)
        assert "已经安利了 2 次" in rt.commands.cmd_anli(text="第三次", sender_id="u1", persona_id=pid, now=3002.0)

        # Co-reading progress query & update
        assert "第 5 章" in rt.commands.cmd_co_reading_progress(text="银河铁道 第5章", persona_id=pid)
        assert rt.horizons.store.list_books(pid)[0]["chapter_index"] == 5

        # Opt-out suppresses horizons block in before_reply_context; opt-in restores it on relevant cues
        rt.commands.cmd_horizons_opt_out(scope_key="qq:group:100")
        ctx_out = asyncio.run(rt.before_reply_context(ReplyContext(umo="qq:group:100", group_id="100", persona_id=pid, trigger_text="深海生物图鉴")))
        assert not any("[world_horizons]" in b for b in ctx_out.system_blocks)
        rt.commands.cmd_horizons_opt_in(scope_key="qq:group:100")
        ctx_irrel = asyncio.run(rt.before_reply_context(ReplyContext(umo="qq:group:100", group_id="100", persona_id=pid, trigger_text="hi")))
        assert not any("[world_horizons]" in b for b in ctx_irrel.system_blocks)
        ctx_in = asyncio.run(rt.before_reply_context(ReplyContext(umo="qq:group:100", group_id="100", persona_id=pid, trigger_text="最近看了什么深海生物")))
        assert any("[world_horizons]" in b for b in ctx_in.system_blocks)

        # All 7 natural LLM tools
        assert "园艺/料理爱好" in rt.commands.tool_get_world_state(persona_id=pid)
        assert "已收下" in rt.commands.tool_receive_gift_or_item(title="保温杯", message="多喝热水", sender_name="小明", persona_id=pid)
        assert "周边地点与路况" in rt.commands.tool_explore_nearby_places(persona_id=pid)
        assert "爱好实况" in rt.commands.tool_manage_home_or_hobby(action="inspect", persona_id=pid)
        assert "深海生物图鉴" in rt.commands.tool_query_horizons_topics(persona_id=pid)
        assert "加入待阅读见闻队列" in rt.commands.tool_recommend_horizon(content="猫咪纪录片", sender_name="助手", persona_id=pid)
        assert "生活随手拍" in asyncio.run(rt.commands.tool_take_life_snapshot(persona_id=pid))
    finally:
        rt.dispose()


def test_runtime_config_keys_actually_take_effect(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path, config={
        "creative_max_active_projects": 1,
        "creative_default_target_parts": 5,
        "narrative_outreach_hourly_budget": 1,
        "scan_history_turns": 2,
        "inject_header": "【自定义世界书头】",
        "weather_climate": "arctic",
    })
    try:
        pid = "anan"
        # 1. Creative project cap & default_target_parts
        p1 = rt.clock.start_project(pid, title="短篇一")
        assert p1.target_parts == 5
        with pytest.raises(ValueError, match="最多同时进行 1 个"):
            rt.clock.start_project(pid, title="短篇二")

        # 2. Outreach hourly budget
        rt.clock.propose_outreach(pid, target_umo="g1", topic="t1", draft_text="hi")
        with pytest.raises(ValueError, match="外联意图已达上限"):
            rt.clock.propose_outreach(pid, target_umo="g1", topic="t2", draft_text="hi2")

        # 3. Worldbook scan_history_turns + custom inject_header + worldbook_enabled toggle
        rt.store.save_worldbook(WorldBook(
            id="wb1", name="设定集",
            entries=[WorldEntry(name="秘境", keys=["星塔"], content="星塔位于北方雪原。")],
        ))
        ctx = asyncio.run(rt.before_reply_context(ReplyContext(
            umo="g1", group_id="1", persona_id=pid, trigger_text="你好",
            history=[{"role": "user", "content": "听说北方有座星塔"}],
        )))
        wb_blocks = [b for b in ctx.system_blocks if "[worldbook]" in b]
        assert wb_blocks and "【自定义世界书头】" in wb_blocks[0] and "星塔位于北方雪原" in wb_blocks[0]

        rt.config_service.update({"worldbook_enabled": False})
        ctx_no_wb = asyncio.run(rt.before_reply_context(ReplyContext(
            umo="g1", group_id="1", persona_id=pid, trigger_text="星塔",
        )))
        assert not any("[worldbook]" in b for b in ctx_no_wb.system_blocks)

        # 4. Global enabled=False short-circuits all context injection
        rt.config_service.update({"enabled": False})
        ctx_off = asyncio.run(rt.before_reply_context(ReplyContext(umo="g1", group_id="1", persona_id=pid, trigger_text="星塔")))
        assert ctx_off.system_blocks == []
    finally:
        rt.dispose()
