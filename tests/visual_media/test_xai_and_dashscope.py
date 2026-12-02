"""Mocked HTTP tests for xAI (Grok Imagine) and Alibaba Cloud DashScope image protocols."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from chat_dynamics.sdk import reset_hub
from visual_media import ImageGenRequest, VisualMediaRuntime
from visual_media.defaults import normalize_image_provider
from visual_media.services import BuiltinImageBackend, DashScopeImageBackend, XAIImageBackend

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)


class _FakeResp:
    def __init__(self, *, status: int = 200, json_data: Any = None, raw_bytes: bytes = b"") -> None:
        self.status = status
        self._json_data = json_data
        self._raw_bytes = raw_bytes

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        _ = content_type
        return self._json_data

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


def test_xai_text2img_b64_and_url_and_edit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    b64_png = base64.b64encode(_TINY_PNG).decode("ascii")

    def _handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResp:
        calls.append((method, url, kwargs))
        if method == "POST" and url.endswith("/v1/images/generations"):
            body = kwargs["json"]
            if body.get("response_format") == "b64_json":
                return _FakeResp(json_data={"data": [{"b64_json": b64_png, "revised_prompt": "bright cat"}]})
            return _FakeResp(json_data={"data": [{"url": "https://cdn.x.ai/out.png"}]})
        if method == "POST" and url.endswith("/v1/images/edits"):
            return _FakeResp(json_data={"data": [{"b64_json": b64_png}]})
        if method == "GET" and url == "https://cdn.x.ai/out.png":
            return _FakeResp(raw_bytes=_TINY_PNG)
        return _FakeResp(status=404, json_data={"error": {"message": "not found"}})

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _FakeSession(_handler))

    async def _run() -> None:
        # 1. Text-to-image b64_json + 4K -> 2k resolution clamping
        backend = XAIImageBackend(api_key="xai-test-key", output_dir=tmp_path)
        res_b64 = await backend.generate(
            ImageGenRequest(
                prompt="botanical garden cat",
                aspect_ratio="16:9",
                resolution="4K",
                options={"response_format": "b64_json", "quality": "medium"},
            )
        )
        assert len(res_b64.output_paths) == 1
        assert await asyncio.to_thread(Path(res_b64.output_paths[0]).is_file)
        assert res_b64.text_response == "bright cat"
        assert calls[0][1] == "https://api.x.ai/v1/images/generations"
        assert calls[0][2]["json"]["resolution"] == "2k"
        assert calls[0][2]["json"]["aspect_ratio"] == "16:9"

        # 2. Text-to-image URL download
        res_url = await backend.generate(ImageGenRequest(prompt="sunset tea", resolution="1K"))
        assert len(res_url.output_paths) == 1
        assert await asyncio.to_thread(Path(res_url.output_paths[0]).read_bytes) == _TINY_PNG

        # 3. Single-image edit uses JSON `image` field with data URI (not multipart)
        ref1 = tmp_path / "ref1.png"
        await asyncio.to_thread(ref1.write_bytes, _TINY_PNG)
        res_edit = await backend.generate(
            ImageGenRequest(prompt="add glasses", mode="edit", reference_paths=[str(ref1)], aspect_ratio="16:9")
        )
        assert len(res_edit.output_paths) == 1
        edit_call = [c for c in calls if c[1].endswith("/v1/images/edits")][-1]
        assert edit_call[2]["json"]["image"]["type"] == "image_url"
        assert edit_call[2]["json"]["image"]["url"].startswith("data:image/png;base64,")
        assert "aspect_ratio" not in edit_call[2]["json"]

        # 4. Multi-image edit uses `images` list and keeps aspect_ratio
        ref2 = tmp_path / "ref2.png"
        await asyncio.to_thread(ref2.write_bytes, _TINY_PNG)
        await backend.generate(
            ImageGenRequest(
                prompt="combine characters",
                mode="edit",
                reference_paths=[str(ref1), str(ref2)],
                aspect_ratio="4:3",
            )
        )
        multi_call = [c for c in calls if c[1].endswith("/v1/images/edits")][-1]
        assert len(multi_call[2]["json"]["images"]) == 2
        assert multi_call[2]["json"]["aspect_ratio"] == "4:3"

    asyncio.run(_run())


def test_dashscope_sync_and_async_protocols(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    poll_counter = {"n": 0}

    def _handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResp:
        calls.append((method, url, kwargs))
        if method == "POST" and url.endswith("/api/v1/services/aigc/multimodal-generation/generation"):
            return _FakeResp(
                json_data={
                    "output": {
                        "choices": [
                            {
                                "message": {
                                    "content": [
                                        {"image": "https://oss.aliyuncs.com/sync_img.png"},
                                        {"text": "生成完成"},
                                    ]
                                }
                            }
                        ]
                    }
                }
            )
        if method == "POST" and (
            url.endswith("/api/v1/services/aigc/text2image/image-synthesis")
            or url.endswith("/api/v1/services/aigc/image2image/image-synthesis")
        ):
            assert kwargs["headers"].get("X-DashScope-Async") == "enable"
            if kwargs["json"]["input"].get("prompt") == "trigger_fail":
                return _FakeResp(json_data={"output": {"task_id": "task_fail_1"}})
            return _FakeResp(json_data={"output": {"task_id": "task_ok_1"}})
        if method == "GET" and url.endswith("/api/v1/tasks/task_ok_1"):
            poll_counter["n"] += 1
            if poll_counter["n"] == 1:
                return _FakeResp(json_data={"output": {"task_status": "PENDING"}})
            return _FakeResp(
                json_data={
                    "output": {
                        "task_status": "SUCCEEDED",
                        "results": [{"url": "https://oss.aliyuncs.com/async_img.png"}],
                    }
                }
            )
        if method == "GET" and url.endswith("/api/v1/tasks/task_fail_1"):
            return _FakeResp(json_data={"output": {"task_status": "FAILED", "message": "content blocked"}})
        if method == "GET" and url.startswith("https://oss.aliyuncs.com/"):
            return _FakeResp(raw_bytes=_TINY_PNG)
        return _FakeResp(status=404, json_data={"code": "NotFound", "message": "not found"})

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _FakeSession(_handler))

    async def _run() -> None:
        # 1. Sync multimodal-generation (with trailing /api/v1 stripped cleanly) + img2img edit
        ref = tmp_path / "ref.png"
        await asyncio.to_thread(ref.write_bytes, _TINY_PNG)
        ds = DashScopeImageBackend(
            api_base="https://dashscope.aliyuncs.com/api/v1",
            api_key="sk-ds-test",
            model="qwen-image-2.0",
            output_dir=tmp_path,
            poll_interval=0.01,
        )
        res_sync = await ds.generate(
            ImageGenRequest(prompt="watercolor tea house", aspect_ratio="16:9", resolution="2K", reference_paths=[str(ref)])
        )
        assert len(res_sync.output_paths) == 1
        assert res_sync.metadata["mode"] == "sync"
        assert res_sync.text_response == "生成完成"
        sync_post = calls[0]
        assert sync_post[1] == "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
        msg_content = sync_post[2]["json"]["input"]["messages"][0]["content"]
        assert msg_content[0] == {"text": "watercolor tea house"}
        assert msg_content[1]["image"].startswith("data:image/png;base64,")
        assert sync_post[2]["json"]["parameters"]["size"] == "2688*1536"

        # 2. Async text2image synthesis + PENDING -> SUCCEEDED polling
        res_async = await ds.generate(
            ImageGenRequest(prompt="cyberpunk courtyard", model="wanx2.1-t2i-turbo", aspect_ratio="1:1", resolution="1K")
        )
        assert len(res_async.output_paths) == 1
        assert res_async.metadata["mode"] == "async"
        assert res_async.metadata["task_id"] == "task_ok_1"
        assert poll_counter["n"] == 2

        # 3. Async image2image synthesis when reference provided
        poll_counter["n"] = 1  # immediate SUCCEEDED on next poll
        res_async_i2i = await ds.generate(
            ImageGenRequest(
                prompt="make it snowy",
                mode="edit",
                model="wanx2.1-imageedit",
                reference_paths=[str(ref)],
                options={"function": "stylization_all"},
            )
        )
        assert len(res_async_i2i.output_paths) == 1
        i2i_posts = [c for c in calls if c[1].endswith("/image2image/image-synthesis")]
        assert len(i2i_posts) == 1
        assert i2i_posts[0][2]["json"]["input"]["function"] == "stylization_all"

        # 4. Async FAILED task raises clean RuntimeError
        with pytest.raises(RuntimeError, match="content blocked"):
            await ds.generate(ImageGenRequest(prompt="trigger_fail", model="wanx2.1-t2i-turbo"))

    asyncio.run(_run())


def test_provider_aliases_and_config_api_accept_xai_and_dashscope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert normalize_image_provider("aliyun") == "dashscope"
    assert normalize_image_provider("Alibaba") == "dashscope"
    assert normalize_image_provider("grok") == "xai"

    b64_png = base64.b64encode(_TINY_PNG).decode("ascii")

    def _handler(method: str, url: str, _kwargs: dict[str, Any]) -> _FakeResp:
        if method == "POST" and url.endswith("/multimodal-generation/generation"):
            return _FakeResp(
                json_data={"output": {"choices": [{"message": {"content": [{"image": "https://oss.aliyuncs.com/a.png"}]}}]}}
            )
        if method == "POST" and url.endswith("/v1/images/generations"):
            return _FakeResp(json_data={"data": [{"b64_json": b64_png}]})
        return _FakeResp(raw_bytes=_TINY_PNG)

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _FakeSession(_handler))

    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "aliyun", "image_api_key": "sk-test"})
        rt.start()
        try:
            cfg = await hub.panel.dispatch("GET", "/api/dynamics/visual/config")
            assert cfg["config"]["image_provider"] == "dashscope"
            assert cfg["options"]["providers"] == ["google", "openai", "xai", "dashscope", "mock"]
            assert "xAI (Grok Imagine)" in cfg["options"]["provider_labels"]["xai"]
            assert "DashScope" in cfg["options"]["provider_labels"]["dashscope"]

            # Switch via POST /config to xai and back to aliyun (normalized -> dashscope)
            upd_xai = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={"image_provider": "xai", "image_model": "grok-imagine-image"},
            )
            assert upd_xai["config"]["image_provider"] == "xai"
            j_xai = await hub.panel.dispatch("POST", "/api/dynamics/visual/generate", body={"prompt": "xai cat"})
            assert j_xai["job"]["status"] == "completed"

            # Per-job provider override using alias "aliyun" routes cleanly through BuiltinImageBackend -> DashScope
            backend = BuiltinImageBackend(provider="google", api_key="sk-test", output_dir=tmp_path)
            r_ds = await backend(ImageGenRequest(prompt="aliyun test", provider="aliyun", model="qwen-image-2.0"))
            assert r_ds.metadata["protocol"] == "dashscope"

            upd_ds = await hub.panel.dispatch(
                "POST",
                "/api/dynamics/visual/config",
                body={"image_provider": "aliyun", "image_model": "wan2.7-image-pro"},
            )
            assert upd_ds["config"]["image_provider"] == "dashscope"
        finally:
            rt.stop()

    asyncio.run(_run())
