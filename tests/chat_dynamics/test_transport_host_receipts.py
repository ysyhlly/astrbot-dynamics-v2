"""Exercise the installed AstrBot serializer with only the OneBot client replaced."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from chat_dynamics.services.host_adapter import send_segment_with_attachments


@pytest.mark.skipif(importlib.util.find_spec("astrbot") is None, reason="requires AstrBot OneBot adapter")
def test_host_onebot_receipts(tmp_path: Path, monkeypatch) -> None:
    from astrbot.api.event import MessageChain
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

    # Delegate to the real serializer. Only network operations are mocked.
    original = AiocqhttpMessageEvent.send_message
    chains = []

    async def serialize(**kwargs):
        chain = kwargs["message_chain"]
        assert isinstance(chain, MessageChain)
        chains.append(chain)
        return await original(**kwargs)

    monkeypatch.setattr(AiocqhttpMessageEvent, "send_message", staticmethod(serialize))
    client = SimpleNamespace(
        send_group_msg=AsyncMock(side_effect=[{"message_id": i} for i in (101, 102, 104)]),
        send_private_msg=AsyncMock(return_value={"message_id": 103}),
        call_action=AsyncMock(return_value={"data": {"message_id": 105}}),
    )
    platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="qq", name="aiocqhttp"), get_client=lambda: client)
    ctx = SimpleNamespace(get_platform_inst=lambda pid: platform if pid == "qq" else None)
    path = tmp_path / "local.png"
    Image.new("RGB", (16, 16), "green").save(path)
    group = "qq:GroupMessage:9988_123456"
    private = "qq:FriendMessage:9988"

    async def run() -> None:
        send = send_segment_with_attachments
        assert await send(ctx, group, "群消息") == ["101"]
        assert await send(ctx, group, "引用回复", reply_to_msg_id="777") == ["102"]
        assert await send(ctx, private, "私信") == ["103"]
        assert await send(ctx, group, "", [{"type": "image", "file_path": str(path)}]) == ["104"]
        assert await send(ctx, group, "", [{"type": "sticker", "file_path": str(path)}]) == ["105"]

    asyncio.run(run())
    assert len(chains) == 4
    plain, quoted, photo = [call.kwargs for call in client.send_group_msg.await_args_list]
    assert all(str(call["group_id"]) == "123456" for call in (plain, quoted, photo))
    assert [seg["type"] for seg in plain["message"]] == ["text"]
    assert plain["message"][0]["data"]["text"] == "群消息"
    assert [seg["type"] for seg in quoted["message"]] == ["reply", "text"]
    assert str(quoted["message"][0]["data"]["id"]) == "777"
    assert quoted["message"][1]["data"]["text"] == "引用回复"
    client.send_private_msg.assert_awaited_once()
    direct = client.send_private_msg.await_args.kwargs
    assert str(direct["user_id"]) == "9988"
    assert direct["message"][0]["data"]["text"] == "私信"
    assert [seg["type"] for seg in photo["message"]] == ["image"]
    assert photo["message"][0]["data"]["file"]
    assert str(photo["message"][0]["data"].get("sub_type")) != "1"
    client.call_action.assert_awaited_once()
    sticker = client.call_action.await_args
    assert sticker.args == ("send_group_msg",)
    assert sticker.kwargs["group_id"] == 123456
    assert [seg["type"] for seg in sticker.kwargs["message"]] == ["image"]
    assert sticker.kwargs["message"][0]["data"]["sub_type"] == 1
