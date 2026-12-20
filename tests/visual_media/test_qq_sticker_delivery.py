"""Unit & E2E tests for QQ OneBot v11 sticker delivery in packages/visual_media."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image as PilImage

from chat_dynamics.sdk import reset_hub
from visual_media import VisualMediaPlugin, VisualMediaRuntime
from visual_media.services.qq_sticker import STICKER_SUMMARY, try_send_qq_sticker_for_event


def _make_png(color: tuple[int, int, int] = (90, 170, 220)) -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeOneBot:
    def __init__(self, *, fail_exc: BaseException | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_exc = fail_exc

    async def call_action(self, action: str, **params: Any) -> dict[str, Any]:
        if self.fail_exc is not None:
            raise self.fail_exc
        self.calls.append((action, params))
        return {"message_id": 9001}


class _FakeEvent:
    def __init__(
        self,
        *,
        umo: str = "夏目安安:GroupMessage:123456",
        platform_name: str = "aiocqhttp",
        group_id: str = "123456",
        sender_id: str = "777888",
        message_str: str = "/找表情 开心",
        bot: Any = None,
        self_id: Any = 33445566,
    ) -> None:
        self.unified_msg_origin = umo
        self._platform_name = platform_name
        self._group_id = group_id
        self._sender_id = sender_id
        self.message_str = message_str
        self.bot = bot
        self.message_obj = SimpleNamespace(raw_message={"self_id": self_id} if self_id else {}, self_id=self_id)
        self.sent_payloads: list[Any] = []
        self.stopped = False
        self.call_llm_flags: list[bool] = []
        self._has_send_oper = False

    def get_platform_name(self) -> str:
        return self._platform_name

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def should_call_llm(self, flag: bool) -> None:
        self.call_llm_flags.append(flag)

    def stop_event(self) -> None:
        self.stopped = True

    def image_result(self, path: str) -> dict[str, str]:
        return {"kind": "image_result", "path": path}

    def plain_result(self, text: str) -> dict[str, str]:
        return {"kind": "plain_result", "text": text}

    async def send(self, payload: Any) -> None:
        self.sent_payloads.append(payload)


def test_cmd_find_sticker_sends_qq_sticker_for_group_and_private_and_falls_back(tmp_path: Path) -> None:
    async def run() -> None:
        reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        await plugin.initialize()
        try:
            assert plugin.runtime.library is not None
            stk, _ = await plugin.runtime.library.collect_sticker(
                image_bytes=_make_png(), overlay_text="开心猫猫", tags=["开心"]
            )
            raw_bytes = await asyncio.to_thread(Path(stk.file_path).read_bytes)
            expected_b64 = f"base64://{base64.b64encode(raw_bytes).decode('ascii')}"

            # 1. Group /找表情 -> sends QQ sticker via event.bot.call_action("send_group_msg"), yields NOTHING!
            bot_grp = _FakeOneBot()
            ev_grp = _FakeEvent(
                umo="夏目安安:GroupMessage:111_556677",
                group_id="111_556677",
                bot=bot_grp,
                self_id=990011,
            )
            yielded_grp = [item async for item in plugin.cmd_find_sticker(ev_grp, "开心")]
            assert yielded_grp == []
            assert ev_grp._has_send_oper is True
            assert ev_grp.stopped is True
            assert len(bot_grp.calls) == 1
            action, params = bot_grp.calls[0]
            assert action == "send_group_msg"
            assert params["group_id"] == 556677
            assert params["self_id"] == 990011
            assert params["message"] == [
                {
                    "type": "image",
                    "data": {"file": expected_b64, "sub_type": 1, "summary": STICKER_SUMMARY},
                }
            ]

            # 2. Private /找表情 -> sends QQ sticker via send_private_msg!
            bot_priv = _FakeOneBot()
            ev_priv = _FakeEvent(
                umo="夏目安安:FriendMessage:889900",
                group_id="",
                sender_id="889900",
                bot=bot_priv,
                self_id=None,
            )
            yielded_priv = [item async for item in plugin.cmd_find_sticker(ev_priv, "开心")]
            assert yielded_priv == []
            assert ev_priv._has_send_oper is True
            assert len(bot_priv.calls) == 1
            action_p, params_p = bot_priv.calls[0]
            assert action_p == "send_private_msg"
            assert params_p["user_id"] == 889900
            assert "self_id" not in params_p
            assert params_p["message"][0]["data"]["sub_type"] == 1
            assert params_p["message"][0]["data"]["summary"] == "[动画表情]"

            # 3. Non-QQ platform (telegram) -> falls back to yielding standard image_result (bot never called).
            bot_tg = _FakeOneBot()
            ev_tg = _FakeEvent(umo="tg:GroupMessage:123456", platform_name="telegram", bot=bot_tg)
            yielded_tg = [item async for item in plugin.cmd_find_sticker(ev_tg, "开心")]
            assert bot_tg.calls == []
            assert yielded_tg == [{"kind": "image_result", "path": stk.file_path}]
            assert ev_tg._has_send_oper is False

            # 4. OneBot failure -> falls back cleanly to standard image_result without crashing.
            bot_err = _FakeOneBot(fail_exc=RuntimeError("napcat disconnected"))
            ev_err = _FakeEvent(bot=bot_err)
            yielded_err = [item async for item in plugin.cmd_find_sticker(ev_err, "开心")]
            assert yielded_err == [{"kind": "image_result", "path": stk.file_path}]
            assert ev_err._has_send_oper is False

            # 5. Detached event (event.bot is None) resolves aiocqhttp client via plugin.context!
            bot_ctx = _FakeOneBot()
            plat_ctx = SimpleNamespace(
                meta=lambda: SimpleNamespace(id="夏目安安", name="aiocqhttp"),
                get_client=lambda: bot_ctx,
            )
            plugin.context = SimpleNamespace(get_platform_inst=lambda pid: plat_ctx if pid == "夏目安安" else None)
            ev_detached = _FakeEvent(umo="夏目安安:GroupMessage:445566", group_id="445566", bot=None, self_id=None)
            yielded_det = [item async for item in plugin.cmd_find_sticker(ev_detached, "开心")]
            assert yielded_det == []
            assert len(bot_ctx.calls) == 1
            assert bot_ctx.calls[0][0] == "send_group_msg"
            assert bot_ctx.calls[0][1]["group_id"] == 445566
            assert ev_detached._has_send_oper is True
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_visual_send_sticker_uses_qq_sticker_while_generate_and_edit_stay_normal_images(tmp_path: Path) -> None:
    async def run() -> None:
        reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        await plugin.initialize()
        try:
            assert plugin.runtime.library is not None
            stk, _ = await plugin.runtime.library.collect_sticker(
                image_bytes=_make_png((200, 80, 80)), overlay_text="点赞"
            )
            raw_bytes = await asyncio.to_thread(Path(stk.file_path).read_bytes)
            expected_b64 = f"base64://{base64.b64encode(raw_bytes).decode('ascii')}"

            bot = _FakeOneBot()
            ev = _FakeEvent(umo="夏目安安:GroupMessage:321654", group_id="321654", bot=bot, self_id=10001)

            # 1. visual_send_sticker -> OneBot QQ sticker (sub_type=1), NOT event.send normal image!
            r_stk = await plugin.visual_send_sticker(ev, stk.sticker_id)
            assert r_stk["ok"] is True and r_stk["delivered"] is True and "file_path" not in r_stk
            assert ev._has_send_oper is True
            assert ev.sent_payloads == []
            assert len(bot.calls) == 1
            assert bot.calls[0][0] == "send_group_msg"
            assert bot.calls[0][1]["group_id"] == 321654
            assert bot.calls[0][1]["message"][0]["data"] == {
                "file": expected_b64,
                "sub_type": 1,
                "summary": "[动画表情]",
            }

            # 2. visual_generate_image -> MUST stay regular image via event.send, NEVER OneBot sticker!
            r_gen = await plugin.visual_generate_image(ev, prompt="sunny beach")
            assert r_gen["ok"] is True and r_gen["delivered"] is True
            assert len(bot.calls) == 1  # unchanged!
            assert len(ev.sent_payloads) == 1 and _is_normal_image(ev.sent_payloads[0])

            # 3. visual_edit_image -> MUST stay regular image via event.send, NEVER OneBot sticker!
            r_edit = await plugin.visual_edit_image(ev, prompt="add sunglasses", reference_ids=[stk.sticker_id])
            assert r_edit["ok"] is True and r_edit["delivered"] is True
            assert len(bot.calls) == 1  # still unchanged!
            assert len(ev.sent_payloads) == 2 and _is_normal_image(ev.sent_payloads[1])

            # 4. visual_send_sticker falls back to normal image when OneBot fails.
            ev_fb = _FakeEvent(
                umo="夏目安安:GroupMessage:321654",
                group_id="321654",
                bot=_FakeOneBot(fail_exc=RuntimeError("ws closed")),
            )
            r_fb = await plugin.visual_send_sticker(ev_fb, stk.sticker_id)
            assert r_fb["ok"] is True and r_fb["delivered"] is True
            assert len(ev_fb.sent_payloads) == 1 and _is_normal_image(ev_fb.sent_payloads[0], stk.file_path)

            # 5. CancelledError propagates cleanly through try_send_qq_sticker_for_event.
            ev_cancel = _FakeEvent(bot=_FakeOneBot(fail_exc=asyncio.CancelledError()))
            with pytest.raises(asyncio.CancelledError):
                await try_send_qq_sticker_for_event(ev_cancel, stk.file_path)
        finally:
            await plugin.terminate()

    asyncio.run(run())

def _is_normal_image(payload, expected_path=None):
    from visual_media.main import Image, MessageChain
    if MessageChain is None:
        if expected_path is None:
            return payload["kind"] == "image_result"
        return payload == {"kind": "image_result", "path": expected_path}
    assert isinstance(payload, MessageChain) and len(payload.chain) == 1
    img = payload.chain[0]
    assert isinstance(img, Image) and Path(img.path).is_file()
    return expected_path is None or Path(img.path).resolve() == Path(expected_path).resolve()
