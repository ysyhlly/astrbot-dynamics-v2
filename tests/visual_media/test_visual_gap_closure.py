"""Tests for v1-vs-v2 gap closure: templates, quota limits, chat commands, and config wiring."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import ReplyContext, reset_hub
from visual_media import VisualMediaPlugin, VisualMediaRuntime


def _png(color: tuple[int, int, int]) -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (48, 48), color)
    draw = ImageDraw.Draw(im)
    draw.ellipse([6, 6, 42, 42], fill=(250, 250, 250), outline=(20, 20, 20), width=2)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_prompt_templates_crud_render_and_generate(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            listed = await hub.panel.dispatch("GET", "/api/dynamics/visual/templates")
            assert listed["status"] == "ok" and listed["count"] >= 4

            created = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/templates",
                body={
                    "template_id": "tpl_tea",
                    "name": "午后茶会插画",
                    "category": "scene",
                    "prompt": "cozy botanical tearoom, warm light, {prompt}",
                    "aspect_ratio": "16:9",
                    "resolution": "2K",
                    "tags": ["茶会", "手账"],
                },
            )
            assert created["template"]["template_id"] == "tpl_tea"

            rendered = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/templates",
                body={"action": "render", "template_id": "tpl_tea", "user_prompt": "black cat sleeping"},
            )
            assert "black cat sleeping" in rendered["rendered"]["prompt"]

            gen = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/generate",
                body={"prompt": "smiling girl", "template_id": "tpl_tea"},
            )
            assert gen["job"]["status"] == "completed"
            assert gen["job"]["aspect_ratio"] == "16:9"
            assert gen["job"]["resolution"] == "2K"
            assert "cozy botanical tearoom" in gen["job"]["prompt"]

            deleted = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/templates",
                body={"action": "delete", "template_id": "tpl_tea"},
            )
            assert deleted["deleted"] is True
        finally:
            rt.stop()

    asyncio.run(_run())


def test_quota_limits_enforcement_and_governance_api(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            # Add per-group daily limit of 1 request
            r = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/limits",
                body={
                    "action": "upsert_rule",
                    "rule_id": "grp_daily_1",
                    "scope_type": "group",
                    "scope_id": "qq:group:777",
                    "daily_limit": 1,
                    "enabled": True,
                    "note": "每日限 1 张",
                },
            )
            assert r["rule"]["rule_id"] == "grp_daily_1"

            # First generation in group 777 succeeds and records usage
            j1 = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/generate",
                body={"prompt": "sunflower", "requester_scope": "qq:group:777"},
            )
            assert j1["job"]["status"] == "completed"

            # Second generation in group 777 is blocked by daily_quota_exceeded
            with pytest.raises(PermissionError, match="daily_quota_exceeded"):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/visual/generate",
                    body={"prompt": "second try", "requester_scope": "qq:group:777"},
                )

            state = await hub.panel.dispatch("GET", "/api/dynamics/visual/limits")
            assert state["usage"]["today_total"] >= 1
            assert any(u["scope_id"] == "qq:group:777" for u in state["usage"]["today_by_scope"])

            # Blacklist group via update_policy
            pol = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/limits",
                body={"action": "update_policy", "group_limit_mode": "blacklist", "group_limit_list": ["qq:group:888"]},
            )
            assert pol["group_limit_mode"] == "blacklist"
            with pytest.raises(PermissionError, match="group_blacklisted"):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/visual/generate",
                    body={"prompt": "blocked", "requester_scope": "qq:group:888"},
                )

            # Reset usage restores quota cleanly
            rst = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/limits",
                body={"action": "reset_usage", "scope_id": "qq:group:777"},
            )
            assert rst["cleared"] >= 1
        finally:
            rt.stop()

    asyncio.run(_run())


def test_chat_commands_extra_tools_and_runtime_config_wiring(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(
            tmp_path,
            config={
                "image_provider": "mock",
                "enable_embedding_search": False,
                "default_aspect_ratio": "4:3",
                "default_resolution": "2K",
            },
        )
        await plugin.initialize()
        try:
            # Verify all 6 chat commands and 6 LLM tools are decorated
            for cmd_attr, cmd_name in (
                ("cmd_visual_help", "视觉帮助"),
                ("cmd_find_sticker", "找表情"),
                ("cmd_generate", "生图"),
                ("cmd_edit", "改图"),
                ("cmd_char_gen", "角色生图"),
                ("cmd_list_chars", "视觉角色"),
            ):
                assert _registered_command(getattr(VisualMediaPlugin, cmd_attr), cmd_name)

            for tool_attr in (
                "visual_search_stickers",
                "visual_send_sticker",
                "visual_generate_image",
                "visual_edit_image",
                "visual_list_characters",
                "visual_list_templates",
            ):
                assert _registered_tool(getattr(VisualMediaPlugin, tool_attr), tool_attr)

            # Commands catalog REST API
            cmds_api = await hub.panel.dispatch("GET", "/api/dynamics/visual/commands")
            assert len(cmds_api["commands"]) >= 6 and len(cmds_api["llm_tools"]) == 6

            # Execute chat commands
            assert plugin.runtime.library is not None and plugin.runtime.commands is not None
            await plugin.runtime.library.collect_sticker(
                image_bytes=_png((200, 80, 80)), category="happy", overlay_text="早安猫猫", tags=["早安"]
            )
            ev = SimpleNamespace(unified_msg_origin="qq:group:55", get_sender_id=lambda: "u55")
            assert "群间视觉" in plugin.runtime.commands.help_text()
            found = await plugin.runtime.commands.cmd_search_sticker(ev, "早安")
            assert found["ok"] is True

            gen_cmd = await plugin.runtime.commands.cmd_generate(ev, "botanical sunset")
            assert gen_cmd["ok"] is True
            edit_cmd = await plugin.runtime.commands.cmd_edit(ev, "add soft clouds")
            assert edit_cmd["ok"] is True

            # Extra LLM tools
            tpl_res = await plugin.visual_list_templates(ev)
            assert tpl_res["count"] >= 4
            char_res = await plugin.visual_list_characters(ev)
            assert char_res["count"] == 0

            # Config runtime wiring: default_aspect_ratio & default_resolution apply when omitted
            gen_default = await hub.panel.dispatch("POST", "/api/dynamics/visual/generate", body={"prompt": "defaults"})
            assert gen_default["job"]["aspect_ratio"] == "4:3"
            assert gen_default["job"]["resolution"] == "2K"

            # Config runtime wiring: send_target_blacklist and llm_joint_reply=False gate before_reply_context
            plugin.runtime.update_config({"send_target_blacklist": ["g_blocked"]})
            ctx_blocked = ReplyContext(umo="qq:group:b", group_id="g_blocked", persona_id="p1", trigger_text="早安")
            ctx_blocked = await hub.bus.run_middleware("before_reply_context", ctx_blocked)
            assert not ctx_blocked.system_blocks

            plugin.runtime.update_config({"send_target_blacklist": [], "llm_joint_reply": False})
            ctx_off = ReplyContext(umo="qq:group:ok", group_id="g_ok", persona_id="p1", trigger_text="早安")
            ctx_off = await hub.bus.run_middleware("before_reply_context", ctx_off)
            assert not ctx_off.system_blocks
        finally:
            await plugin.terminate()

    asyncio.run(_run())

def _registered_command(method, expected):
    from visual_media.main import MessageChain
    if MessageChain is None:
        return getattr(method, "_astrbot_command_name", None) == expected
    from astrbot.core.star.star_handler import star_handlers_registry
    return any(
        md.handler is method and any(getattr(f, "command_name", "") == expected for f in md.event_filters)
        for md in star_handlers_registry
    )

def _registered_tool(method, expected):
    from visual_media.main import MessageChain
    if MessageChain is None:
        return getattr(method, "_astrbot_llm_tool_name", None) == expected
    from astrbot.core.provider.register import llm_tools
    return any(t.name == expected and t.handler is method for t in llm_tools.func_list)
