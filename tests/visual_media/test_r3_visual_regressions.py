"""R3 regression tests for visual_media: file:/// URI path parsing on POSIX/Windows and zero split config values."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from visual_media.services.commands import VisualCommandService, _file_uri_to_path_str, _read_local_image


def test_r3_plug04_file_uri_to_path_preserves_posix_leading_slash(tmp_path: Path) -> None:
    # POSIX absolute URI must keep leading '/'
    assert _file_uri_to_path_str("file:///AstrBot/data/temp/sample.png") == "/AstrBot/data/temp/sample.png"
    assert _file_uri_to_path_str("file://localhost/AstrBot/data/a%20b.png") == "/AstrBot/data/a b.png"
    # Windows drive-letter URI strips the leading '/' before 'C:/'
    assert _file_uri_to_path_str("file:///C:/astrbot/test.png") == "C:/astrbot/test.png"
    # Plain filesystem path stays intact
    assert _file_uri_to_path_str("/AstrBot/data/raw.png") == "/AstrBot/data/raw.png"

    # End-to-end read using real Path.as_uri() on the current OS
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n1234")
    assert _read_local_image(img.as_uri()) == b"\x89PNG\r\n\x1a\n1234"


def test_r3_plug05_cmd_split_zero_tolerance_and_padding_respected() -> None:
    captured: dict[str, object] = {}

    class _FakeSplitter:
        def split(self, **kwargs):
            captured.update(kwargs)
            return []

    class _FakeLib:
        def _cfg(self):
            return {
                "enable_sticker_split": True,
                "split_bg_tolerance": 0,
                "split_padding_px": 0,
            }

        async def collect_sticker(self, **kwargs):
            return SimpleNamespace(sticker_id="stk_1"), True

    svc = VisualCommandService(_FakeLib(), _FakeSplitter(), SimpleNamespace())
    res = asyncio.run(svc.cmd_split(SimpleNamespace(), "2x2", image_bytes=b"\x89PNG\r\n\x1a\n"))
    assert res["ok"] is True
    assert captured["tolerance"] == 0
    assert captured["padding"] == 0


def test_r3_after_reply_draft_strips_malformed_meme_tags_and_prompt_warns_literal_image(tmp_path: Path) -> None:
    from chat_dynamics.sdk import ReplyContext, ReplyDraft, register_extension, reset_hub
    from visual_media.runtime import VisualMediaRuntime

    reset_hub()
    try:
        register_extension("chat_dynamics", "2.0.0", official=True)
        rt = VisualMediaRuntime(tmp_path / "vm", {"auto_send_meme": True, "llm_joint_reply": True})
        rt.start()
        assert rt.tools is not None
        assert rt.library is not None

        # Seed a valid 1x1 PNG sticker so before_reply_context injects candidates
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGBA", (2, 2), (255, 0, 0, 255)).save(buf, format="PNG")
        img_bytes = buf.getvalue()
        asyncio.run(
            rt.library.collect_sticker(
                image_bytes=img_bytes,
                category="troll",
                description="猫耳挑衅",
                scope_mode="public",
            )
        )
        ctx = asyncio.run(
            rt.tools.before_reply_context(
                ReplyContext(umo="qq:g1", group_id="g1", persona_id="", trigger_text="猫耳挑衅")
            )
        )
        assert any("never write literal [图片]/[表情]" in b for b in ctx.system_blocks)

        # Malformed Chinese/freeform [MEME: ...] tags are stripped instead of leaking
        d1 = asyncio.run(
            rt.tools.after_reply_draft(ReplyDraft(umo="qq:g1", group_id="g1", persona_id="", text="笑死 [MEME: 愤怒猫猫]"))
        )
        assert d1.text == "笑死"
        assert d1.suppress is False

        d2 = asyncio.run(
            rt.tools.after_reply_draft(ReplyDraft(umo="qq:g1", group_id="g1", persona_id="", text="[MEME: 愤怒猫猫]"))
        )
        assert d2.text == ""
        assert d2.suppress is True

        d3 = asyncio.run(rt.tools.after_reply_draft(ReplyDraft(umo="qq:g1", group_id="g1", persona_id="", text="[MEME]")))
        assert d3.text == ""
        assert d3.suppress is True

        rt.stop()
    finally:
        reset_hub()
