"""Tests for image generation slot, character refs, LLM hooks, and REST API."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ReplyContext, ReplyDraft, TurnEvent, register_extension, reset_hub
from visual_media import ImageGenRequest, ImageGenResult, VisualMediaRuntime
from visual_media.services.image_backends import parse_character_check_response


def _png_bytes(color: tuple[int, int, int], *, pattern: int = 0) -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (36, 36), color)
    draw = ImageDraw.Draw(im)
    if pattern == 1:
        for i in range(0, 36, 4):
            draw.line([(i, 0), (i, 36)], fill=(255, 255, 255), width=2)
    elif pattern == 2:
        draw.ellipse([4, 4, 32, 32], fill=(20, 20, 20), outline=(250, 220, 80), width=3)
    else:
        draw.rectangle([6, 6, 30, 30], fill=(245, 245, 245))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_slot_explicit_opt_in_and_circuit_breaker_fallback(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock"})
        rt.start()
        ext = None
        try:
            assert rt.generation is not None
            # Builtin is active by default
            assert hub.slots.get_active("visual.image_backend") == "builtin"

            # 3rd-party plugin registers a candidate -> MUST NOT hijack builtin!
            ext = register_extension("ext_flux", "1.0.0", title="Flux Backend")

            async def failing_backend(_req: ImageGenRequest) -> ImageGenResult:
                raise RuntimeError("remote_gpu_oom")

            async def working_backend(req: ImageGenRequest) -> ImageGenResult:
                out = tmp_path / "ext_out.png"
                out.write_bytes(_png_bytes((12, 34, 56)))
                return ImageGenResult(output_paths=[str(out)], provider_id="ext_flux:fast", model="flux-1")

            ext.register_slot("visual.image_backend", "ext_flux:fast", working_backend, label="Flux Fast")
            ext.register_slot("visual.image_backend", "ext_flux:broken", failing_backend, label="Flux Broken")
            assert hub.slots.get_active("visual.image_backend") == "builtin"

            # Explicit opt-in switches to ext_flux:fast
            hub.update_slot("visual.image_backend", "ext_flux:fast")
            job1 = await rt.generation.submit_job(prompt="cyberpunk cat")
            assert job1.status == "completed"
            assert job1.provider_id == "ext_flux:fast"

            # Explicit switch to failing backend -> circuit-breaker fail-open falls back to builtin!
            hub.update_slot("visual.image_backend", "ext_flux:broken")
            job2 = await rt.generation.submit_job(prompt="fallback test")
            assert job2.status == "completed"
            assert job2.provider_id == "builtin"
            assert await asyncio.to_thread(Path(job2.output_paths[0]).is_file)
        finally:
            if ext is not None:
                ext.dispose()
            rt.stop()

    asyncio.run(_run())


def test_character_references_and_vlm_consistency_check(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()

        async def fake_chat(prompt: str, **_kwargs: Any) -> str:
            _ = prompt
            return '{"status":"pass","issues":[],"reason":"hair and outfit match references"}'

        hub.llm.bind_chat(fake_chat)
        rt = VisualMediaRuntime(
            tmp_path,
            config={"image_provider": "mock", "character_check_enabled": True, "enable_embedding_search": False},
        )
        rt.start()
        try:
            assert rt.library is not None and rt.generation is not None
            ref_stk, _ = await rt.library.collect_sticker(
                image_bytes=_png_bytes((240, 120, 180)),
                category="general",
                description="miko reference sheet",
                scope_mode="public",
            )
            profile = await rt.generation.save_character(
                {
                    "key": "miko",
                    "name": "Miko",
                    "appearance": "pink twin-tails, amber eyes",
                    "style": "anime cel shading",
                    "references": [ref_stk.sticker_id],
                    "isolate_references": True,
                }
            )
            assert profile.key == "miko"
            # isolate_references must move the reference sticker out of public meme pool
            reloaded = rt.store.get_sticker(ref_stk.sticker_id)
            assert reloaded is not None and reloaded.scope_mode == "reference"

            job = await rt.generation.submit_job(prompt="drinking tea", character_key="miko")
            assert job.status == "completed"
            assert job.reference_paths and await asyncio.to_thread(Path(job.reference_paths[0]).is_file)
            assert job.check_result is not None and job.check_result["status"] == "pass"

            # Contradictory check response degrades safely to unknown
            contradictory = parse_character_check_response(
                '{"status":"pass","issues":["wrong eye color"],"reason":"ok"}', 1, 1, 1
            )
            assert contradictory["status"] == "unknown"
        finally:
            rt.stop()

    asyncio.run(_run())


def test_sdk_hooks_and_rest_api_contract(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(
            tmp_path,
            config={"image_provider": "mock", "auto_collect_stickers": True, "enable_embedding_search": False},
        )
        rt.start()
        try:
            # Capabilities include official visual tab
            caps = hub.get_capabilities_payload()
            tab_ids = [t["tab_id"] for t in caps["tabs"]]
            assert "visual" in tab_ids

            # Upload sticker via REST API
            b64 = base64.b64encode(_png_bytes((100, 200, 150))).decode("ascii")
            res_up = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/stickers",
                body={
                    "image_base64": b64,
                    "category": "happy",
                    "overlay_text": "好耶冲鸭",
                    "tags": ["好耶", "开心"],
                },
            )
            assert res_up["status"] == "ok" and res_up["created"] is True
            stk_id = res_up["sticker"]["sticker_id"]

            # Pipeline before_reply_context injects candidate block
            ctx = ReplyContext(umo="qq:group:1", group_id="g1", persona_id="p1", trigger_text="好耶今天开心")
            ctx = await hub.bus.run_middleware("before_reply_context", ctx)
            assert any("[visual_stickers]" in b for b in ctx.system_blocks)
            assert stk_id in ctx.extra.get("visual_sticker_candidates", {})

            # Technical turn skips sticker injection
            tech_ctx = ReplyContext(umo="qq:group:1", group_id="g1", persona_id="p1", trigger_text="SyntaxError traceback 报错")
            tech_ctx = await hub.bus.run_middleware("before_reply_context", tech_ctx)
            assert not tech_ctx.system_blocks

            # Pipeline after_reply_draft strips [MEME:id] and attaches sticker
            draft = ReplyDraft(umo="qq:group:1", group_id="g1", persona_id="p1", text=f"太棒啦 [MEME:{stk_id}]")
            draft = await hub.bus.run_middleware("after_reply_draft", draft)
            assert "[MEME:" not in draft.text
            assert len(draft.attachments) == 1 and draft.attachments[0]["sticker_id"] == stk_id

            # Auto-collect on_turn_ingested (async backgrounded)
            await hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo="qq:group:1",
                    group_id="g1",
                    sender_id="u1",
                    sender_name="Alice",
                    text="look",
                    metadata={
                        "image_attachments": [
                            {"bytes": _png_bytes((15, 25, 35), pattern=1), "overlay_text": "收到"}
                        ]
                    },
                ),
            )
            assert rt.tools is not None
            await rt.tools.wait_pending_auto_collect()
            listed = await hub.panel.dispatch("GET", "/api/dynamics/visual/stickers", query={"limit": 10})
            assert listed["total"] == 2

            # Search, preview, update, and split endpoints
            search_res = await hub.panel.dispatch("POST", "/api/dynamics/visual/stickers/search", body={"query": "好耶"})
            assert search_res["count"] >= 1
            preview_res = await hub.panel.dispatch(
                "GET", "/api/dynamics/visual/stickers/preview", query={"sticker_id": stk_id}
            )
            assert preview_res["data_base64"]

            # Character API + Generation + Background job + Tool wrappers
            char_res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/characters",
                body={"key": "sora", "name": "Sora", "appearance": "silver hair", "references": [stk_id]},
            )
            assert char_res["character"]["key"] == "sora"

            gen_res = await hub.panel.dispatch(
                "POST", "/api/dynamics/visual/generate", body={"prompt": "sunset beach", "mode": "generate"}
            )
            assert gen_res["job"]["status"] == "completed"

            # Background queue via Core LLMGateway
            bg_res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/generate",
                body={"prompt": "starry sky", "character_key": "sora", "background": True},
            )
            bg_id = bg_res["job"]["job_id"]
            for _ in range(30):
                await asyncio.sleep(0.02)
                cur = rt.store.get_job(bg_id)
                if cur and cur.status == "completed":
                    break
            final_bg = rt.store.get_job(bg_id)
            assert final_bg is not None and final_bg.status == "completed"

            # LLM tools directly
            assert rt.tools is not None
            t_search = await rt.tools.tool_search_stickers("好耶")
            assert t_search["count"] >= 1
            t_send = await rt.tools.tool_send_sticker(stk_id, scope_key="g1")
            assert t_send["ok"] is True
            t_edit = await rt.tools.tool_edit_image("add sunglasses", reference_ids=[stk_id])
            assert t_edit["ok"] is True and t_edit["job"]["mode"] == "edit"

            jobs_res = await hub.panel.dispatch("GET", "/api/dynamics/visual/jobs")
            assert jobs_res["total"] == 3

            pref_res = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/preferences",
                body={"scope_key": "g1", "frequency": "more", "cooldown_seconds": 60},
            )
            assert pref_res["preference"]["frequency"] == "more"

            overview = await hub.panel.dispatch("GET", "/api/dynamics/visual/overview")
            assert overview["counts"]["stickers"] == 2
            assert overview["counts"]["jobs"] == 3
            assert overview["counts"]["characters"] == 1
        finally:
            rt.stop()

        # Disposal removes visual tab, routes, and hooks cleanly
        caps_after = hub.get_capabilities_payload()
        assert "visual" not in [t["tab_id"] for t in caps_after["tabs"]]
        assert hub.panel.resolve_route("GET", "/api/dynamics/visual/overview") is None

    asyncio.run(_run())


def test_llm_tool_registration_and_execution(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from visual_media import VisualMediaPlugin

    async def _run() -> None:
        reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        await plugin.initialize()
        try:
            expected_tools = {
                "visual_search_stickers",
                "visual_send_sticker",
                "visual_generate_image",
                "visual_edit_image",
            }
            for attr in expected_tools:
                method = getattr(VisualMediaPlugin, attr)
                assert _registered_tool(method, attr)

            event = SimpleNamespace(unified_msg_origin="qq:group:99")
            res = await plugin.visual_generate_image(event, prompt="pixel cat")
            assert res["ok"] is True
            assert res["job"]["requester_scope"] == "qq:group:99"
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_rest_and_service_path_traversal_blocked(tmp_path: Path) -> None:
    import pytest

    async def _run() -> None:
        hub = reset_hub()
        data_dir = tmp_path / "plugin_data"
        secret_file = tmp_path / "secret.png"
        secret_file.write_bytes(_png_bytes((200, 10, 10), pattern=2))

        rt = VisualMediaRuntime(data_dir, config={"image_provider": "mock"})
        rt.start()
        try:
            with pytest.raises(ValueError):
                await hub.panel.dispatch("POST", "/api/dynamics/visual/stickers", body={"file_path": str(secret_file)})
            with pytest.raises(ValueError):
                await hub.panel.dispatch(
                    "POST", "/api/dynamics/visual/stickers/split", body={"file_path": str(secret_file)}
                )
            with pytest.raises(ValueError):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/visual/stickers/split",
                    body={
                        "image_base64": base64.b64encode(_png_bytes((1, 2, 3))).decode("ascii"),
                        "output_dir": str(tmp_path / "escaped"),
                    },
                )
            with pytest.raises(ValueError):
                await hub.panel.dispatch(
                    "POST",
                    "/api/dynamics/visual/generate",
                    body={"prompt": "steal", "reference_paths": [str(secret_file)]},
                )

            assert rt.library is not None and rt.generation is not None
            with pytest.raises(PermissionError):
                await rt.library.collect_sticker(file_path=secret_file)
            with pytest.raises(PermissionError):
                await rt.generation.submit_job(prompt="steal", reference_paths=[str(secret_file)])
        finally:
            rt.stop()

    asyncio.run(_run())


def test_generation_timeout_background_cancellation_and_character_delete_restore(tmp_path: Path) -> None:
    from chat_dynamics.sdk import LLMGateway

    async def _run() -> None:
        hub = reset_hub()
        # Use a short gateway timeout to verify CancelledError transitions job to failed (never stuck running)
        hub.llm = LLMGateway(concurrency_limit=2, bg_queue_maxsize=8, default_timeout=0.05)
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library is not None and rt.generation is not None
            # Verify slots.invoke passes backend timeout (90s default), not SDK's 10s default
            captured_timeouts: list[float] = []
            orig_invoke = hub.slots.invoke

            async def spy_invoke(slot_id: str, *args: Any, timeout: float = 10.0, **kwargs: Any) -> Any:
                captured_timeouts.append(timeout)
                return await orig_invoke(slot_id, *args, timeout=timeout, **kwargs)

            hub.slots.invoke = spy_invoke  # type: ignore[method-assign]
            job_ok = await rt.generation.submit_job(prompt="timeout check")
            assert job_ok.status == "completed"
            assert captured_timeouts and captured_timeouts[0] >= 60.0

            # Simulate slow backend cancelled by LLMGateway._drain
            ext = register_extension("ext_slow", "1.0.0")

            async def slow_backend(_req: ImageGenRequest) -> ImageGenResult:
                await asyncio.sleep(5.0)
                return ImageGenResult(output_paths=[])

            ext.register_slot("visual.image_backend", "ext_slow:hang", slow_backend)
            hub.update_slot("visual.image_backend", "ext_slow:hang")
            # Also make builtin slow so fallback doesn't mask cancellation
            async def slow_builtin(_req: ImageGenRequest) -> ImageGenResult:
                await asyncio.sleep(5.0)
                return ImageGenResult(output_paths=[])

            rt.generation.handle.register_slot("visual.image_backend", "builtin", slow_builtin, is_builtin=True)
            rt.generation.backend.timeout = 0.05
            bg_job = await rt.generation.submit_job(prompt="slow bg", background=True)
            for _ in range(30):
                await asyncio.sleep(0.02)
                cur = rt.store.get_job(bg_job.job_id)
                if cur and cur.status == "failed":
                    break
            final = rt.store.get_job(bg_job.job_id)
            assert final is not None and final.status == "failed" and final.error == "timeout"
            ext.dispose()

            # Deleting character restores isolated reference sticker scope back to 'public'
            stk, _ = await rt.library.collect_sticker(
                image_bytes=_png_bytes((90, 140, 210), pattern=1), scope_mode="public"
            )
            await rt.generation.save_character(
                {"key": "luna", "name": "Luna", "references": [stk.sticker_id], "isolate_references": True}
            )
            isolated = rt.store.get_sticker(stk.sticker_id)
            assert isolated is not None and isolated.scope_mode == "reference"

            assert rt.generation.delete_character("luna") is True
            restored = rt.store.get_sticker(stk.sticker_id)
            assert restored is not None and restored.scope_mode == "public"
        finally:
            await hub.llm.shutdown()
            rt.stop()

    asyncio.run(_run())


def test_load_order_bootstrap_before_core_plugin(tmp_path: Path) -> None:
    """Importing visual_media under data.plugins.* before Core must bootstrap chat_dynamics.sdk."""
    import shutil
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    plugins_dir = tmp_path / "data" / "plugins"
    plugins_dir.mkdir(parents=True)
    (tmp_path / "data" / "__init__.py").write_text("", encoding="utf-8")
    (plugins_dir / "__init__.py").write_text("", encoding="utf-8")

    # Copy only Core's sdk/ under data.plugins.astrbot_plugin_chat_dynamics and full visual_media
    core_dst = plugins_dir / "astrbot_plugin_chat_dynamics"
    core_dst.mkdir()
    (core_dst / "__init__.py").write_text("", encoding="utf-8")
    shutil.copytree(repo_root / "packages" / "chat_dynamics" / "sdk", core_dst / "sdk")
    shutil.copytree(repo_root / "packages" / "visual_media", plugins_dir / "astrbot_plugin_visual_media")

    script = (
        f"import sys; sys.path = [{str(tmp_path)!r}] + [p for p in sys.path if 'packages' not in p]; "
        "assert 'chat_dynamics' not in sys.modules; "
        "from data.plugins.astrbot_plugin_visual_media.main import VisualMediaRuntime; "
        "assert 'chat_dynamics.sdk' in sys.modules; "
        f"rt = VisualMediaRuntime({str(tmp_path / 'vdata')!r}, config={{'image_provider': 'mock'}}); "
        "h = rt.start(); "
        "assert 'visual' in [t['tab_id'] for t in h.hub.get_capabilities_payload()['tabs']]; "
        "rt.stop()"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout

def _registered_tool(method, expected):
    from visual_media.main import MessageChain
    if MessageChain is None:
        return getattr(method, "_astrbot_llm_tool_name", None) == expected
    from astrbot.core.provider.register import llm_tools
    return any(t.name == expected and t.handler is method for t in llm_tools.func_list)
