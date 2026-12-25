"""Edit commands and chat-image tool boundaries (V01, V10, V15)."""

import asyncio
import base64
import io
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image as PillowImage

from chat_dynamics.sdk import ReplyContext, reset_hub
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.reply_tools import chat_image_edit_guidance
from visual_media.defaults import MAX_IMAGE_BYTES
from visual_media.main import VisualMediaPlugin
from visual_media.models import ImageGenResult, StickerEntry
from visual_media.runtime import VisualMediaRuntime
from visual_media.services import command_images, url_guard

GROUP = "qq:GroupMessage:123"


class Image:
    def __init__(self, file=""):
        self.file = file


class Reply:
    def __init__(self, chain=None):
        self.chain = chain


def event_for(user, chain=(), scope=GROUP):
    return NS(unified_msg_origin=scope, message_obj=NS(message=list(chain)), get_sender_id=lambda: user,
              message_str="/改图 加星星", plain_result=lambda text: text, stop_event=lambda: None,
              image_result=lambda path: path, send=AsyncMock())


def png():
    output = io.BytesIO()
    PillowImage.new("RGB", (8, 6), "blue").save(output, format="PNG")
    return output.getvalue()


@pytest.fixture
def plugin(tmp_path):
    reset_hub()
    plugin = VisualMediaPlugin.__new__(VisualMediaPlugin)
    plugin.context = NS()
    plugin.runtime = VisualMediaRuntime(tmp_path, {"image_provider": "mock", "enable_embedding_search": False})
    plugin.runtime.start()
    try:
        yield plugin
    finally:
        plugin.runtime.stop()
        reset_hub()


@pytest.mark.parametrize("kind", ["missing", "too_large", "empty", "corrupt", "reply", "unresolved",
                                  "bad_first", "bad_inline", "bad_remote", "placeholder"])
def test_bad_attachment_never_uses_history(plugin, tmp_path, monkeypatch, kind):
    async def run():
        rt = plugin.runtime
        # Both a different member's output and the sender's own older output are unsafe fallbacks.
        for user in ("乙", "甲"):
            assert (await rt.commands.cmd_generate(event_for(user), "历史图片"))["ok"]
        target = tmp_path / "unreadable.png"
        if kind == "too_large":
            with target.open("wb") as stream:
                stream.truncate(MAX_IMAGE_BYTES + 1)
        elif kind in {"empty", "corrupt"}:
            target.write_bytes(b"" if kind == "empty" else b"not an image")
        prior = tmp_path / "prior.png"
        prior.write_bytes(png())
        chain = {
            "reply": [Reply([Image(target)])],
            "unresolved": [Reply()],
            "bad_first": [Reply([Image(prior)]), Image(target), Image(prior)],
            "bad_inline": [Image("base64://%%%")],
            "bad_remote": [Image("https://invalid.example/image")],
            "placeholder": [],
        }.get(kind, [Image(target)])
        monkeypatch.setattr(command_images, "fetch_safe_image_bytes", AsyncMock(side_effect=TimeoutError))
        submit = AsyncMock(side_effect=AssertionError("no editing request should be created"))
        monkeypatch.setattr(rt.generation, "submit_job", submit)
        event = event_for("乙", chain)
        if kind == "placeholder":
            event.message_str += "[图片]"
        responses = [text async for text in plugin.cmd_edit(event)]
        assert len(responses) == 1 and str(tmp_path) not in responses[0]
        assert ("超过上限" if kind == "too_large" else "无法读取") in responses[0]
        assert not (await rt.commands.cmd_edit(event, "加星星"))["ok"]
        submit.assert_not_awaited()
        assert rt.gov_store.count_usage() == 2
        assert not list(rt.generation.output_dir.glob(".edit_in_*"))

    asyncio.run(run())


@pytest.mark.parametrize("source", ["file", "base64", "quote", "dict", "get_messages"])
def test_valid_input_is_the_only_source_and_temporary_file_expires(plugin, tmp_path, source):
    async def run():
        rt = plugin.runtime
        original = tmp_path / "B.png"
        original.write_bytes(png())
        first = await rt.commands.cmd_generate(event_for("甲"), "A")
        assert first["ok"]
        received = []

        async def capture(req):
            received.append([await asyncio.to_thread(Path(p).read_bytes) for p in req.reference_paths])
            return ImageGenResult([first["image_path"]])

        rt.handle.register_slot("visual.image_backend", "builtin", capture, is_builtin=True)
        image = Image(original.as_uri())
        chain = {
            "file": [image],
            "base64": [Image("base64://" + base64.b64encode(png()).decode())],
            "quote": [Reply([image])],
            "dict": [{"type": "image", "data": {"file": str(original)}}],
            "get_messages": [],
        }[source]
        event = event_for("乙", chain)
        if source == "get_messages":
            event.get_messages = lambda: [image]
        responses = [text async for text in plugin.cmd_edit(event)]
        assert len(responses) == 2 and responses[-1] == first["image_path"]
        assert received == [[png()]]
        assert original.exists()
        assert not list(rt.generation.output_dir.glob(".edit_in_*"))
        item = rt.store.list_jobs(requester_user="乙")["items"][0]
        assert not item["retryable"] and "/改图" in item["retry_reason"]
        with pytest.raises(ValueError, match="重新附带原图"):
            await rt.handle.hub.panel.dispatch("POST", "/api/dynamics/visual/jobs/retry", body={"job_id": item["job_id"]})
        assert len(received) == 1 and rt.gov_store.count_usage() == 2

    asyncio.run(run())


def test_mock_output_is_a_valid_explicit_command_attachment(plugin):
    async def run():
        first = await plugin.runtime.commands.cmd_generate(event_for("甲"), "A")
        event = event_for("乙", [Image(first["image_path"])])
        responses = [text async for text in plugin.cmd_edit(event)]
        assert len(responses) == 2 and responses[-1] != first["image_path"]
        assert await asyncio.to_thread(Path(responses[-1]).is_file)

    asyncio.run(run())


def test_blocked_command_does_not_read_any_attachment(plugin, monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("policy must run before download"))
    monkeypatch.setattr(command_images, "fetch_safe_image_bytes", fetch)
    plugin.runtime.library.set_policy(scope_key=GROUP, allow_generation=False)

    async def run():
        event = event_for("乙", [Image("https://invalid.example/image")])
        replies = [text async for text in plugin.cmd_edit(event)]
        assert len(replies) == 1 and "关闭生图权限" in replies[0]
        fetch.assert_not_called()

    asyncio.run(run())


def test_remote_overflow_is_reported_without_history_fallback(plugin, monkeypatch):
    fetch = AsyncMock(side_effect=command_images.ImageTooLargeError)
    monkeypatch.setattr(command_images, "fetch_safe_image_bytes", fetch)
    event = event_for("乙", [Image("https://invalid.example/image")])
    result = asyncio.run(plugin.runtime.commands.cmd_edit(event, "加星星"))
    assert not result["ok"] and "超过上限" in result["text"]
    assert fetch.await_args.kwargs["raise_on_oversize"] is True
    assert plugin.runtime.store.list_jobs()["total"] == 0


def test_download_overflow_is_opt_in_for_the_command_only(monkeypatch):
    class LocalResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def iter_chunked(self, size):
            yield b"12"
            yield b"34"

        @property
        def content(self):
            return self

        def get(self, *args, **kwargs):
            return self

    monkeypatch.setattr(url_guard, "validate_remote_image_url", AsyncMock(return_value="synthetic"))
    monkeypatch.setitem(sys.modules, "aiohttp", NS(ClientSession=lambda **kw: LocalResponse(), ClientTimeout=lambda **kw: None))
    fetch = url_guard.fetch_safe_image_bytes
    assert asyncio.run(fetch("synthetic", max_bytes=3)) is None
    with pytest.raises(url_guard.ImageTooLargeError):
        asyncio.run(fetch("synthetic", max_bytes=3, raise_on_oversize=True))
    assert asyncio.run(fetch("synthetic", max_bytes=4, raise_on_oversize=True)) == b"1234"


def test_no_attachment_requires_exact_sender_and_session_even_after_restart(plugin):
    async def run():
        rt = plugin.runtime
        first = await rt.commands.cmd_generate(event_for("甲"), "A")
        assert first["ok"]
        for user, scope in (("乙", GROUP), ("", GROUP), ("甲", ""), ("甲", "qq:FriendMessage:123")):
            assert not (await rt.commands.cmd_edit(event_for(user, scope=scope), "试试"))["ok"]
        await rt.commands.cmd_generate(event_for("乙"), "B")
        rt.stop()
        rt.start()
        edited = await rt.commands.cmd_edit(event_for("甲"), "加星星")
        assert edited["ok"]
        assert rt.generation.get_job(edited["job_id"]).reference_paths == [first["image_path"]]

    asyncio.run(run())


@pytest.mark.parametrize("private", [False, True])
def test_new_chat_image_is_guided_before_vision_or_tool_invocation(plugin, private):
    async def run():
        scope = "qq:FriendMessage:321" if private else GROUP
        ctx = ReplyContext(scope, "" if private else "123", "anan", "帮我把这张图换成水彩风",
                           history=[{"text": "hello"}],
                           extra={"_cached_persona_prompt": "persona", "_vision_direct": True,
                                  "is_private": private, "image_attachments": [{"file_path": "chat-only"}]})
        host = NS(tool_loop_agent=AsyncMock(), llm_generate=AsyncMock())
        gateway = NS(chat=AsyncMock())
        text = await generate_host_reply(host, gateway, ctx)
        assert "/改图" in text and "原图" in text
        assert ctx.extra["_tool_count"] == 0
        host.tool_loop_agent.assert_not_called()
        host.llm_generate.assert_not_called()
        gateway.chat.assert_not_called()
        event = event_for("乙", [Image("unopened-chat-image")], scope)
        for references in (None, ["chat-only"]):
            result = await plugin.visual_edit_image(event, "水彩风", reference_ids=references)
            assert not result["ok"] and "/改图" in result["message"]
            tool = await plugin.runtime.tools.tool_edit_image("水彩风", reference_ids=references)
            assert not tool["ok"] and "/改图" in tool["message"]
        event.send.assert_not_called()
        assert plugin.runtime.store.list_jobs()["total"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("text,extra", [
    ("图上写着帮我把这张图换成水彩风，是什么意思", {}),
    ("不要改图", {}), ("改图，算了", {}), ("这是什么东西", {}),
    ("改图", {"_vision_ambient": True}), ("改图", {"stop_requested": True}),
    ("改图", {"_image_context": {"blocked": True}}), ("改图", {"_group_video": True}),
    ("改图", {"multi_speaker_ambient": True}), ("改图", {"_vision_direct": False}),
])
def test_command_guidance_ignores_non_requests_and_restricted_turns(text, extra):
    ctx = ReplyContext(GROUP, "123", "anan", text, extra={"image_attachments": [{}], **extra})
    assert not chat_image_edit_guidance(ctx)


def test_library_tools_remain_available_without_chat_image(plugin, tmp_path):
    path = tmp_path / "library.png"
    path.write_bytes(png())
    plugin.runtime.store.upsert_sticker(StickerEntry("gallery", "sha", str(path)))
    ctx = ReplyContext(GROUP, "123", "anan", "改图")
    assert not chat_image_edit_guidance(ctx)
    result = asyncio.run(plugin.visual_edit_image(event_for("乙", [Reply(["text"])]), "加星星", reference_ids=["gallery"]))
    assert result["ok"] and result["delivered"]
