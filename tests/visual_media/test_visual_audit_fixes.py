"""Regression tests for Visual Media audit fixes (VIS-01..VIS-12, XMOD-01, XMOD-02)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from chat_dynamics.sdk import SECRET_MASK, ReplyContext, ReplyDraft, reset_hub
from visual_media import ImageGenRequest, VisualMediaPlugin, VisualMediaRuntime
from visual_media.services import BuiltinImageBackend, DashScopeImageBackend, StickerSplitter, XAIImageBackend
from visual_media.services.image_protocols_extra import _normalize_xai_base, _resolve_dashscope_size

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)


def _make_png(w: int = 48, h: int = 48, color: tuple[int, int, int] = (200, 120, 60), *, border_bg: bool = False) -> bytes:
    from PIL import Image, ImageDraw

    bg = (255, 255, 255) if border_bg else color
    im = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(im)
    draw.rectangle([w // 4, h // 4, w * 3 // 4, h * 3 // 4], fill=color, outline=(20, 20, 20), width=2)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeResp:
    def __init__(self, *, status: int = 200, json_data: Any = None, raw_text: str = "", raw_bytes: bytes = b"") -> None:
        self.status = status
        self._json_data = json_data
        self._raw_text = raw_text
        self._raw_bytes = raw_bytes
        self.headers = {"Content-Type": "image/png"}

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        _ = content_type
        if self._raw_text:
            raise ValueError("not json")
        return self._json_data

    async def text(self) -> str:
        return self._raw_text

    async def read(self) -> bytes:
        return self._raw_bytes


class _FakeSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def post(self, url: str, **kwargs: Any) -> _FakeResp:
        return self._handler("POST", url, kwargs)

    def get(self, url: str, **kwargs: Any) -> _FakeResp:
        return self._handler("GET", url, kwargs)


def test_vis01_multiword_commands_and_split_registration(tmp_path: Path) -> None:
    """VIS-01 & VIS-07: multi-word prompts preserved, /切图 registered, progress yield emitted."""
    async def _run() -> None:
        reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        await plugin.initialize()
        try:
            assert _registered_command(VisualMediaPlugin.cmd_split, "切图")

            class _CmdEvent:
                def __init__(self, msg: str) -> None:
                    self.unified_msg_origin = "aiocqhttp:GroupMessage:1001"
                    self.message_str = msg
                    self.message_obj = SimpleNamespace(message=[])

                def get_sender_id(self) -> str:
                    return "u1"

                def plain_result(self, text: str) -> dict[str, Any]:
                    return {"kind": "plain", "text": text}

                def image_result(self, path: str) -> dict[str, Any]:
                    return {"kind": "image", "path": path}

            ev = _CmdEvent("/生图 cyberpunk cat drinking coffee in rain")
            outs = [item async for item in plugin.cmd_generate(ev, "cyberpunk")]
            assert len(outs) == 2
            assert outs[0]["kind"] == "plain" and "正在绘制" in outs[0]["text"]
            assert outs[1]["kind"] == "image"
            jobs = plugin.runtime.store.list_jobs()["items"]
            assert jobs[0]["prompt"] == "cyberpunk cat drinking coffee in rain"

            # /切图 without image returns friendly guidance
            ev_split = _CmdEvent("/切图 2x2")
            split_outs = [item async for item in plugin.cmd_split(ev_split, "2x2")]
            assert split_outs and "附带待切分" in split_outs[0]["text"]
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_vis02_vis03_vis06_proxy_openai_xai_dashscope_and_model_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """VIS-02, VIS-03, VIS-06: proxy forwarded, gpt-image-1 omits response_format, URL download, safe HTML errors."""
    calls: list[tuple[str, str, dict[str, Any]]] = []
    poll_n = {"n": 0}

    def _handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResp:
        calls.append((method, url, kwargs))
        if method == "POST" and "generateContent" in url:
            if kwargs["json"]["contents"][0]["parts"][0]["text"] == "blocked":
                return _FakeResp(json_data={"promptFeedback": {"blockReason": "SAFETY"}})
            if kwargs["json"]["contents"][0]["parts"][0]["text"] == "html502":
                return _FakeResp(status=502, raw_text="<html>502 Bad Gateway</html>")
            return _FakeResp(
                json_data={
                    "candidates": [
                        {"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(_TINY_PNG).decode()}}]}}
                    ]
                }
            )
        if method == "POST" and url.endswith("/v1/images/generations") and "api.openai.com" in url:
            # Verify gpt-image-1 does NOT send response_format, and returns URL
            assert "response_format" not in kwargs["json"]
            assert kwargs["json"]["size"] == "1536x1024"
            return _FakeResp(json_data={"data": [{"url": "https://cdn.openai.test/gen.png"}]})
        if method == "GET" and url == "https://cdn.openai.test/gen.png":
            return _FakeResp(raw_bytes=_TINY_PNG)
        if method == "POST" and url.endswith("/api/v1/services/aigc/text2image/image-synthesis"):
            return _FakeResp(json_data={"output": {"task_id": "t_retry"}})
        if method == "GET" and url.endswith("/api/v1/tasks/t_retry"):
            poll_n["n"] += 1
            if poll_n["n"] == 1:
                return _FakeResp(status=502, raw_text="<html>gateway blip</html>")
            return _FakeResp(
                json_data={"output": {"task_status": "SUCCEEDED", "results": [{"url": "https://cdn.openai.test/gen.png"}]}}
            )
        return _FakeResp(status=404, json_data={"error": {"message": "not found"}})

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _FakeSession(_handler))

    # URL normalization & DashScope qwen-image size checks
    assert _normalize_xai_base("https://relay.example.com/xai") == "https://relay.example.com/xai/v1"
    assert _normalize_xai_base("https://relay.example.com/v1/xai") == "https://relay.example.com/v1/xai"
    assert _resolve_dashscope_size("1:1", "1K", "qwen-image", has_ref=False) == "1328*1328"
    assert _resolve_dashscope_size("16:9", "2K", "qwen-image-2.0", has_ref=False) == "2688*1536"

    async def _run() -> None:
        # Google proxy forwarding + safety block message + non-JSON HTML error handling
        g_backend = BuiltinImageBackend(
            provider="google", api_key="g-key", proxy="http://127.0.0.1:7890", output_dir=tmp_path, max_attempts=1
        )
        res_g = await g_backend(ImageGenRequest(prompt="cat"))
        assert len(res_g.output_paths) == 1
        assert calls[0][2]["proxy"] == "http://127.0.0.1:7890"

        with pytest.raises(RuntimeError, match="安全策略审核拦截"):
            await g_backend(ImageGenRequest(prompt="blocked"))

        with pytest.raises(RuntimeError, match="502 Bad Gateway"):
            await g_backend(ImageGenRequest(prompt="html502"))

        # OpenAI proxy forwarding + gpt-image-1 + aspect_ratio -> 1536x1024 + URL response download
        oa_backend = BuiltinImageBackend(
            provider="openai",
            api_key="sk-oa",
            model="gemini-2.5-flash-image-preview",  # VIS-03: stale Gemini default auto-switches to gpt-image-1!
            proxy="http://127.0.0.1:7890",
            output_dir=tmp_path,
            max_attempts=1,
        )
        res_oa = await oa_backend(ImageGenRequest(prompt="sunset", aspect_ratio="16:9", resolution="1K"))
        assert res_oa.model == "gpt-image-1"
        oa_calls = [c for c in calls if "openai" in c[1]]
        assert all(c[2]["proxy"] == "http://127.0.0.1:7890" for c in oa_calls)

        # DashScope async poll retries transient 502 instead of aborting
        ds = DashScopeImageBackend(api_key="sk-ds", model="wanx2.1-t2i-turbo", output_dir=tmp_path, poll_interval=0.01)
        res_ds = await ds.generate(ImageGenRequest(prompt="forest"))
        assert len(res_ds.output_paths) == 1 and poll_n["n"] == 2

        # DashScope edit without refs raises clean ValueError
        with pytest.raises(ValueError, match="reference image"):
            await ds.generate(ImageGenRequest(prompt="edit", mode="edit"))

        # XAI backend accepts valid base and handles xAI aspect ratio
        xai = XAIImageBackend(api_base="https://relay.example.com/xai", api_key="xai-key", output_dir=tmp_path)
        assert xai.api_base == "https://relay.example.com/xai/v1"

    asyncio.run(_run())


def test_vis03_xmod02_provider_model_auto_switch_diff_persist_and_secret_clear(tmp_path: Path) -> None:
    """VIS-03 & XMOD-02: switching provider updates default model; diff-only persistence; secret clear."""
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_api_key": "BASE_SECRET_1234", "image_provider": "google"})
        rt.start()
        try:
            # Switch to xai without specifying image_model -> auto-switches to grok-imagine-image
            res = await hub.panel.dispatch("POST", "/api/dynamics/visual/config", body={"image_provider": "xai"})
            assert res["config"]["image_provider"] == "xai"
            assert res["config"]["image_model"] == "grok-imagine-image"
            assert rt.config["image_api_key"] == "BASE_SECRET_1234"

            # Persisted override file stores diff only (not all 112 keys)
            saved = json.loads((tmp_path / "visual_config.json").read_text(encoding="utf-8"))
            assert len(saved) < 10
            assert "image_api_key" not in saved

            # Empty/masked key does NOT overwrite existing secret
            await hub.panel.dispatch(
                "POST", "/api/dynamics/visual/config", body={"image_api_key": "", "default_resolution": "2K"}
            )
            assert rt.config["image_api_key"] == "BASE_SECRET_1234"
            await hub.panel.dispatch("POST", "/api/dynamics/visual/config", body={"image_api_key": SECRET_MASK})
            assert rt.config["image_api_key"] == "BASE_SECRET_1234"

            # Explicit __clear clears secret and strips __clear from persisted JSON
            cleared = await hub.panel.dispatch(
                "POST", "/api/dynamics/visual/config", body={"image_api_key__clear": True}
            )
            assert cleared["config"]["image_api_key_set"] is False
            assert rt.config["image_api_key"] == ""
            saved2 = json.loads((tmp_path / "visual_config.json").read_text(encoding="utf-8"))
            assert "image_api_key__clear" not in saved2
        finally:
            rt.stop()

    asyncio.run(_run())


def test_vis04_vis05_vis08_vis10_vis11_quotas_isolation_and_splitter(tmp_path: Path) -> None:
    """VIS-04, VIS-05, VIS-08, VIS-10, VIS-11, VIS-12: group user quota, group sticker isolation, splitter guards."""
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library is not None and rt.generation is not None and rt.limits is not None and rt.commands is not None

            # VIS-04: Per-user daily limit enforced even inside group chats + bare group ID matches UMO
            rt.limits.upsert_rule({"rule_id": "u_limit", "scope_type": "user", "scope_id": "user_42", "daily_limit": 1})
            j1 = await rt.generation.submit_job(
                prompt="ok", requester_scope="aiocqhttp:GroupMessage:999", requester_user="user_42"
            )
            assert j1.status == "completed"
            with pytest.raises(PermissionError, match="daily_quota_exceeded"):
                await rt.generation.submit_job(
                    prompt="second", requester_scope="aiocqhttp:GroupMessage:999", requester_user="user_42"
                )
            # Bare group ID blacklist matches full UMO
            rt.update_config({"group_limit_mode": "blacklist", "group_limit_list": ["999"]})
            with pytest.raises(PermissionError, match="group_blacklisted"):
                await rt.generation.submit_job(
                    prompt="blocked", requester_scope="aiocqhttp:GroupMessage:999", requester_user="user_other"
                )
            rt.update_config({"group_limit_mode": "none", "group_limit_list": []})

            # VIS-04: commands enforce allow_generation policy
            rt.library.set_policy(scope_key="aiocqhttp:GroupMessage:555", allow_generation=False)
            ev_deny = SimpleNamespace(unified_msg_origin="aiocqhttp:GroupMessage:555", get_sender_id=lambda: "u9")
            res_deny = await rt.commands.cmd_generate(ev_deny, "test")
            assert res_deny["ok"] is False and "已关闭生图权限" in res_deny["text"]

            # VIS-05: group-scoped stickers MUST NOT leak across groups
            s_grp, _ = await rt.library.collect_sticker(
                image_bytes=_make_png(color=(10, 180, 90)),
                overlay_text="A群秘密梗",
                scope_mode="group",
                origin_scope="group_A",
            )
            hits_a = await rt.library.search_stickers("A群秘密梗", scope_key="group_A")
            hits_b = await rt.library.search_stickers("A群秘密梗", scope_key="group_B")
            assert any(h.sticker.sticker_id == s_grp.sticker_id for h in hits_a)
            assert not any(h.sticker.sticker_id == s_grp.sticker_id for h in hits_b)

            # VIS-09: joint_reply_max_preview_images = 0 disables candidate injection
            rt.update_config({"joint_reply_max_preview_images": 0})
            ctx0 = await hub.bus.run_middleware(
                "before_reply_context",
                ReplyContext(umo="qq:group:A", group_id="group_A", persona_id="", trigger_text="A群秘密梗"),
            )
            assert not ctx0.system_blocks

            # VIS-5: after_reply_draft strips invalid tag-only [MEME:missing_id] and suppresses empty reply
            draft = await hub.bus.run_middleware(
                "after_reply_draft", ReplyDraft(umo="qq:group:A", group_id="group_A", persona_id="", text="[MEME:missing_id]")
            )
            assert draft.text == "" and not draft.attachments and draft.suppress is True

            # VIS-11: deleting sticker cleans dangling character references
            s_pub, _ = await rt.library.collect_sticker(
                image_bytes=_make_png(color=(90, 90, 210), border_bg=True),
                overlay_text="参考图",
                scope_mode="public",
                allow_visual_dup=True,
            )
            await rt.generation.save_character({"key": "hero", "name": "Hero", "references": [s_pub.sticker_id]})
            assert rt.library.delete_sticker(s_pub.sticker_id, remove_file=True) is True
            prof = rt.generation.get_character("hero")
            assert prof is not None and prof.references == []

            # VIS-10: single centered sticker in auto mode is NOT forcefully sliced in half; full-bleed not erased
            splitter = StickerSplitter()
            single_bytes = _make_png(120, 120, color=(200, 50, 50), border_bg=True)
            pieces = splitter.split(image_bytes=single_bytes, mode="auto", transparent=True)
            assert len(pieces) == 1

            from PIL import Image

            solid_buf = io.BytesIO()
            Image.new("RGB", (64, 64), (200, 50, 50)).save(solid_buf, format="PNG")
            fb_pieces = splitter.split(image_bytes=solid_buf.getvalue(), mode="contour", transparent=True)
            assert len(fb_pieces) == 1 and fb_pieces[0].width == 64 and fb_pieces[0].height == 64

            # VIS-08: xAI extended aspect ratios preserved
            rt.update_config({"image_provider": "xai"})
            rt.generation.backend.provider = "mock"
            # Explicitly check ratio whitelist via provider="xai" override (mocked via slot)
            rt.handle.register_slot("visual.image_backend", "builtin", rt.generation.backend._generate_mock, is_builtin=True)
            # Test directly with mock slot capturing req
            captured: list[ImageGenRequest] = []

            async def _spy(req: ImageGenRequest):
                captured.append(req)
                return await rt.generation.backend._generate_mock(req, model="grok-imagine-image", output_dir=tmp_path)

            rt.handle.register_slot("visual.image_backend", "builtin", _spy, is_builtin=True)
            j_ar = await rt.generation.submit_job(prompt="wide", provider="xai", aspect_ratio="21:9")
            assert j_ar.aspect_ratio == "21:9" and captured[-1].aspect_ratio == "21:9"
        finally:
            rt.stop()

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
