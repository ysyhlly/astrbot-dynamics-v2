"""R2 regression tests for visual_media (XMOD-01/02, PLUG-04/09/13)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image as PilImage

from chat_dynamics.sdk import ReplyDraft, reset_hub
from visual_media.main import VisualMediaPlugin
from visual_media.models import ImageGenRequest, ImageGenResult
from visual_media.runtime import VisualMediaRuntime
from visual_media.services.commands import extract_first_image_bytes


class _FakeVisualEvent:
    def __init__(self, msg: str, *, umo: str = "qq:GroupMessage:888", sender: str = "u1", chain: list[Any] | None = None) -> None:
        self.message_str = msg
        self.unified_msg_origin = umo
        self._sender = sender
        self.message_obj = SimpleNamespace(message=list(chain or []))
        self.llm_suppressed = False
        self.stopped = False

    def get_sender_id(self) -> str:
        return self._sender

    def should_call_llm(self, val: bool) -> None:
        self.llm_suppressed = bool(val)

    def stop_event(self) -> None:
        self.stopped = True

    def plain_result(self, text: str) -> str:
        return text


def test_r2_xmod01_xmod02_visual_base_diff_secret_clear_and_migration(tmp_path: Path) -> None:
    base = {"image_provider": "xai", "image_api_key": "sk-native-xai"}
    rt = VisualMediaRuntime(tmp_path, config=base)
    try:
        assert rt.config["image_provider"] == "xai"
        assert rt.config["image_api_key"] == "sk-native-xai"

        # Reverting xai -> google (schema default) persists diff against base_config
        rt.update_config({"image_provider": "google"})
        # Clearing native secret persists "" with _diff_version: 2
        rt.update_config({"image_api_key__clear": True})
        assert rt.config["image_api_key"] == ""
        saved = json.loads((tmp_path / "visual_config.json").read_text(encoding="utf-8"))
        assert saved["_diff_version"] == 2
        assert saved["image_provider"] == "google"
        assert saved["image_api_key"] == ""
    finally:
        rt.stop()

    # Reload with same native base -> stays google & empty secret
    rt2 = VisualMediaRuntime(tmp_path, config=base)
    try:
        assert rt2.config["image_provider"] == "google"
        assert rt2.config["image_api_key"] == ""

        # Full reset persists diff against base_config
        rt2.update_config({"reset": True})
        assert rt2.config["image_provider"] == "google"
        assert rt2.config["image_api_key"] == ""
    finally:
        rt2.stop()

    rt3 = VisualMediaRuntime(tmp_path, config=base)
    try:
        assert rt3.config["image_provider"] == "google"
        assert rt3.config["image_api_key"] == ""
    finally:
        rt3.stop()

    # Legacy unversioned full dump migrates cleanly preserving base secret
    (tmp_path / "visual_config.json").write_text(
        json.dumps({"image_provider": "xai", "image_api_key": "", "total_timeout": 120}, ensure_ascii=False),
        encoding="utf-8",
    )
    rt4 = VisualMediaRuntime(tmp_path, config=base)
    try:
        assert rt4.config["image_api_key"] == "sk-native-xai"
        assert rt4.config["total_timeout"] == 120
        migrated = json.loads((tmp_path / "visual_config.json").read_text(encoding="utf-8"))
        assert migrated["_diff_version"] == 2
        assert "image_provider" not in migrated
        assert "image_api_key" not in migrated
    finally:
        rt4.stop()


def _make_png(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGB", (16, 16), color).save(buf, format="PNG")
    return buf.getvalue()


def test_r2_plug04_group_sticker_scope_matching_and_visibility(tmp_path: Path) -> None:
    reset_hub()
    rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock"})
    rt.start()
    try:
        assert rt.library is not None and rt.tools is not None
        stk_g1, _ = asyncio.run(
            rt.library.collect_sticker(
                image_bytes=_make_png((255, 0, 0)), description="群一开心", scope_mode="group", origin_scope="123456"
            )
        )
        stk_pending, _ = asyncio.run(
            rt.library.collect_sticker(
                image_bytes=_make_png((0, 255, 0)),
                description="待审核",
                scope_mode="pending",
                origin_scope="123456",
                allow_visual_dup=True,
            )
        )

        # Bare origin_scope "123456" matches UMO "aiocqhttp:GroupMessage:123456" and "group:123456"
        hits_umo = rt.store.all_stickers(scope_modes=("public", "group"), origin_scope="aiocqhttp:GroupMessage:123456")
        assert any(s.sticker_id == stk_g1.sticker_id for s in hits_umo)
        hits_grp = rt.store.all_stickers(scope_modes=("public", "group"), origin_scope="group:123456")
        assert any(s.sticker_id == stk_g1.sticker_id for s in hits_grp)
        # Other group cannot see stk_g1
        hits_other = rt.store.all_stickers(scope_modes=("public", "group"), origin_scope="aiocqhttp:GroupMessage:999999")
        assert not any(s.sticker_id == stk_g1.sticker_id for s in hits_other)

        # after_reply_draft & tool_send_sticker block foreign-group and pending stickers
        draft_other = ReplyDraft(
            umo="aiocqhttp:GroupMessage:999999", persona_id="p1", group_id="999999", text=f"hi [MEME:{stk_g1.sticker_id}]"
        )
        out_other = asyncio.run(rt.tools.after_reply_draft(draft_other))
        assert not out_other.attachments

        res_pending = asyncio.run(
            rt.tools.tool_send_sticker(stk_pending.sticker_id, scope_key="aiocqhttp:GroupMessage:123456")
        )
        assert res_pending["ok"] is False and res_pending["error"].startswith("sticker_not_accessible:")

        # Missing file on disk rejected by tool_send_sticker
        Path(stk_g1.file_path).unlink()
        res_missing = asyncio.run(
            rt.tools.tool_send_sticker(stk_g1.sticker_id, scope_key="aiocqhttp:GroupMessage:123456")
        )
        assert res_missing["ok"] is False and res_missing["error"].startswith("sticker_file_missing:")
    finally:
        rt.stop()


def test_r2_plug09_and_plug13_reply_image_quota_race_precheck_and_stop(tmp_path: Path) -> None:
    reset_hub()
    rt = VisualMediaRuntime(
        tmp_path,
        config={"image_provider": "mock", "global_rate_limit_enabled": True, "global_rate_limit_max_requests": 1},
    )
    rt.start()
    try:
        assert rt.generation is not None and rt.commands is not None and rt.limits is not None
        # 1. Nested Reply.chain image extraction
        img_file = tmp_path / "quoted.png"
        img_file.write_bytes(b"FAKEPNG")
        ImageSeg = type("Image", (), {"file": str(img_file)})
        ReplySeg = type("Reply", (), {"chain": [ImageSeg()]})
        ev_reply = _FakeVisualEvent("/改图 变亮", chain=[ReplySeg()])
        extracted = asyncio.run(extract_first_image_bytes(ev_reply))
        assert extracted == b"FAKEPNG"

        # 2. Concurrent quota reservation prevents TOCTOU bypass + rolls back on failure
        started = asyncio.Event()
        release = asyncio.Event()
        should_fail = {"flag": False}

        async def _slow_backend(req: ImageGenRequest) -> ImageGenResult:
            started.set()
            await release.wait()
            if should_fail["flag"]:
                raise RuntimeError("backend_down")
            out = tmp_path / "generated" / "ok.png"
            out.write_bytes(b"PNG")
            return ImageGenResult(output_paths=[str(out)], provider_id="mock", model="mock-image")

        rt.handle.register_slot("visual.image_backend", "builtin", _slow_backend, label="slow", is_builtin=True)
        rt.handle.slots.set_active("visual.image_backend", "builtin")

        async def _run_race() -> None:
            t1 = asyncio.create_task(rt.generation.submit_job(prompt="first", requester_scope="g1", requester_user="u1"))
            await started.wait()
            try:
                await rt.generation.submit_job(prompt="second", requester_scope="g1", requester_user="u2")
                raise AssertionError("Second concurrent call should have been rejected by quota")
            except PermissionError as exc:
                assert "global_rate_limit_exceeded" in str(exc)
            should_fail["flag"] = True
            release.set()
            job1 = await t1
            assert job1.status == "failed"
            # Failed job rolled back its quota reservation
            allowed, _ = rt.limits.check_allowed(group_id="g1", user_id="u1")
            assert allowed is True

        asyncio.run(_run_race())

        # 3. Precheck avoids false "正在绘制" on rejected call & exception still calls stop_event()
        rt.library.set_policy(scope_key="qq:GroupMessage:888", allow_generation=False)
        plugin = VisualMediaPlugin.__new__(VisualMediaPlugin)
        plugin.runtime = rt
        ev_denied = _FakeVisualEvent("/生图 猫咪", umo="qq:GroupMessage:888")

        async def _collect_gen() -> list[Any]:
            return [x async for x in plugin.cmd_generate(ev_denied, "猫咪")]

        outputs = asyncio.run(_collect_gen())
        assert len(outputs) == 1  # No "正在绘制" message before denial
        assert ev_denied.llm_suppressed is True and ev_denied.stopped is True

        async def _boom(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("visual_boom")

        rt.commands.cmd_list_characters = _boom  # type: ignore[method-assign]
        ev_err = _FakeVisualEvent("/视觉角色")

        async def _consume_err() -> None:
            try:
                async for _ in plugin.cmd_list_chars(ev_err):
                    pass
            except RuntimeError:
                pass

        asyncio.run(_consume_err())
        assert ev_err.llm_suppressed is True and ev_err.stopped is True
    finally:
        rt.stop()
