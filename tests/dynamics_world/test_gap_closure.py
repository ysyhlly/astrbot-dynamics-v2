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
        # 1. Residents, Invitations, Visitor Policy (with omitted persona_id auto-resolving to real persona!)
        r1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/residents", body={
            "action": "upsert_resident",
            "resident": {"id": "res_ema", "name": "樱羽艾玛", "description": "明亮亲近人的少女"},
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

        r5 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/residents", body={
            "action": "set_visitor_policy", "mode": "pixel_avatar",
        }))["data"]
        assert r5["visitor_policy"]["mode"] == "pixel_avatar"

        # 2. Ecology: water -> progress increases (and eventually blooms/harvests) + cook consumes pantry
        eco0 = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/ecology", query={}))["data"]
        assert eco0["persona_id"] == pid
        p0 = eco0["flowerbed"]["progress"]
        eco1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/ecology", body={"action": "water", "actor": "安安"}))["data"]
        assert eco1["flowerbed"]["progress"] > p0
        eco2 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/ecology", body={"action": "cook", "kind": "tea"}))["data"]
        assert len(eco2["recent_meals"]) == 1 and eco2["recent_meals"][0]["kind"] == "tea"

        # 3. Keepsakes slots + archive lifecycle
        ks1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "place", "title": "晨露花束", "slot": "windowsill_vase", "kind": "bouquet",
        }))["data"]
        assert ks1["slots"]["windowsill_vase"]["title"] == "晨露花束"
        ks2 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "place", "title": "晚安薄荷束", "slot": "windowsill_vase", "kind": "bouquet",
        }))["data"]
        assert ks2["slots"]["windowsill_vase"]["title"] == "晚安薄荷束"
        assert len(ks2["archive"]) == 1 and ks2["archive"][0]["title"] == "晨露花束"
        archived_id = ks2["archive"][0]["id"]
        ks3 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/keepsakes", body={
            "action": "restore", "item_id": archived_id,
        }))["data"]
        assert ks3["slots"]["windowsill_vase"]["title"] == "晨露花束"

        # 4. Avatars catalog + selection
        av0 = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/avatars", query={}))["data"]
        assert av0["selection"]["model_id"] == "builtin"
        av1 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/avatars", body={
            "action": "register", "model_id": "anan_pixel", "name": "夏目安安·像素版", "format": "ysm",
        }))["data"]
        assert any(m["model_id"] == "anan_pixel" for m in av1["models"])
        av2 = asyncio.run(hub.panel.dispatch("POST", "/api/dynamics/world/avatars", body={
            "action": "select", "model_id": "anan_pixel", "texture_index": 2,
        }))["data"]
        assert av2["selection"]["model_id"] == "anan_pixel" and av2["selection"]["texture_index"] == 2

        # 5. Paginated Activity Feed with categories & search
        rt.subsystems.record_activity(pid, kind="movement.arrived", summary="抵达海湾码头", source="map")
        rt.subsystems.record_activity(pid, kind="project.write", summary="续写手稿第3章", source="receipt")
        act_all = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/activity", query={"category": "all", "limit": 5, "offset": 0}))["data"]
        assert act_all["total"] >= 6 and len(act_all["items"]) == 5
        assert act_all["counts"]["residents"] >= 3 and act_all["counts"]["room"] >= 3
        assert act_all["counts"]["movement"] >= 1 and act_all["counts"]["projects"] >= 1
        act_mov = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/activity", query={"category": "movement"}))["data"]
        assert act_mov["total"] == 1 and "海湾码头" in act_mov["items"][0]["summary"]

        # 6. Overview exposes new summary counts & /commands returns catalog
        ov = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/overview", query={}))["data"]
        assert ov["residents_count"] == 1 and ov["invitations_count"] == 1
        assert ov["visitor_policy"] == "pixel_avatar"
        assert ov["keepsakes_count"] >= 2 and ov["activity_count"] >= 6
        assert ov["commands_count"] == 12 and ov["tools_count"] == 6
        cmds = asyncio.run(hub.panel.dispatch("GET", "/api/dynamics/world/commands", query={}))["data"]
        assert len(cmds["commands"]) == 12 and len(cmds["tools"]) == 6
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

        assert "小屋与见闻指令" in rt.commands.cmd_cabin_help()
        assert "今日世界手账" in rt.commands.cmd_world_journal(persona_id=pid)
        assert "浇水完成" in rt.commands.cmd_cabin_water(sender_name="小雪", persona_id=pid)
        assert "银河铁道之夜" in rt.commands.cmd_cabin_bookshelf(persona_id=pid)
        assert "小屋探访" in rt.commands.cmd_cabin_visit(persona_id=pid)
        assert "已推进角色时钟" in rt.commands.cmd_world_admin(text="推进", persona_id=pid)

        # Mailbox delivery + cooldown enforcement
        assert "已将「草莓大福」" in rt.commands.cmd_cabin_deliver(text="草莓大福 下午茶点心", sender_id="u1", persona_id=pid, now=1000.0)
        assert "冷却中" in rt.commands.cmd_cabin_deliver(text="抹茶卷", sender_id="u1", persona_id=pid, now=1010.0)

        # Postcard command
        pc = asyncio.run(rt.commands.cmd_cabin_postcard(persona_id=pid, shot_hint="书桌", umo="g1", now=2000.0))
        assert pc["ok"] is True and "小屋实况明信片" in pc["text"]

        # Anli command + per-member daily quota
        assert "加入待阅读见闻队列" in rt.commands.cmd_anli(text="https://example.com/a 好文章", sender_id="u1", persona_id=pid, now=3000.0)
        assert "加入待阅读见闻队列" in rt.commands.cmd_anli(text="推荐一本绘本", sender_id="u1", persona_id=pid, now=3001.0)
        assert "已经安利了 2 次" in rt.commands.cmd_anli(text="第三次", sender_id="u1", persona_id=pid, now=3002.0)

        # Co-reading progress query & update
        assert "第 5 章" in rt.commands.cmd_co_reading_progress(text="银河铁道 第5章", persona_id=pid)
        assert rt.horizons.store.list_books(pid)[0]["chapter_index"] == 5

        # Opt-out suppresses horizons block in before_reply_context; opt-in restores it
        rt.commands.cmd_horizons_opt_out(scope_key="qq:group:100")
        ctx_out = asyncio.run(rt.before_reply_context(ReplyContext(umo="qq:group:100", group_id="100", persona_id=pid, trigger_text="hi")))
        assert not any("[world_horizons]" in b for b in ctx_out.system_blocks)
        rt.commands.cmd_horizons_opt_in(scope_key="qq:group:100")
        ctx_in = asyncio.run(rt.before_reply_context(ReplyContext(umo="qq:group:100", group_id="100", persona_id=pid, trigger_text="hi")))
        assert any("[world_horizons]" in b for b in ctx_in.system_blocks)

        # All 6 LLM tools
        assert "花园：" in rt.commands.tool_get_world_state(persona_id=pid)
        assert "花园实况" in rt.commands.tool_visit_garden(action="inspect", persona_id=pid)
        assert "深海生物图鉴" in rt.commands.tool_query_horizons_topics(persona_id=pid)
        assert "加入待阅读见闻队列" in rt.commands.tool_recommend_horizon(content="猫咪纪录片", sender_name="助手", persona_id=pid)
        assert "小屋实况明信片" in asyncio.run(rt.commands.tool_capture_postcard(persona_id=pid))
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
