"""Tests for Visual Media v2 Part 1 fixes: SDK QQ sticker delegation, SSRF guard, Core turn staging & receipt loop."""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image as PilImage

from chat_dynamics.sdk import ReplySentEvent, TurnEvent, reset_hub
from chat_dynamics.sdk import qq_sticker as sdk_qq_sticker
from visual_media import VisualMediaPlugin, VisualMediaRuntime
from visual_media.services import qq_sticker as vis_qq_sticker
from visual_media.services import url_guard


def _make_png(color: tuple[int, int, int] = (120, 180, 90)) -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeOneBot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_action(self, action: str, **params: Any) -> dict[str, Any]:
        self.calls.append((action, params))
        return {"message_id": 7788}


class _FakeEvent:
    def __init__(self, *, umo: str = "qq:GroupMessage:123456", bot: Any = None) -> None:
        self.unified_msg_origin = umo
        self._group_id = "123456"
        self._sender_id = "u_alice"
        self.bot = bot
        self.message_obj = SimpleNamespace(raw_message={}, self_id=None)
        self.sent_payloads: list[Any] = []
        self._has_send_oper = False

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def image_result(self, path: str) -> dict[str, str]:
        return {"kind": "image_result", "path": path}

    async def send(self, payload: Any) -> None:
        self.sent_payloads.append(payload)


def test_qq_sticker_delegates_to_shared_sdk_module() -> None:
    """visual_media.services.qq_sticker must delegate directly to chat_dynamics.sdk.qq_sticker."""
    assert vis_qq_sticker.try_send_qq_sticker_for_event is sdk_qq_sticker.try_send_qq_sticker_for_event
    assert vis_qq_sticker.try_send_qq_sticker is sdk_qq_sticker.try_send_qq_sticker
    assert vis_qq_sticker.build_qq_sticker_segments is sdk_qq_sticker.build_qq_sticker_segments
    assert vis_qq_sticker.parse_aiocqhttp_umo is sdk_qq_sticker.parse_aiocqhttp_umo


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/a.png",
        "http://127.0.0.1/a.png",
        "http://localhost:8080/a.png",
        "http://sub.localhost/a.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.png",
        "http://192.168.1.10/a.png",
        "http://172.16.0.1/a.png",
        "http://100.64.0.1/a.png",
        "http://198.18.0.1/a.png",
        "http://[::1]/a.png",
        "http://[::ffff:127.0.0.1]/a.png",
        "http://2130706433/a.png",
        "http://user:pass@example.com/a.png",
        "http://metadata.google.internal/computeMetadata/v1/",
    ],
)
def test_ssrf_url_guard_blocks_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(url_guard.UnsafeImageURLError):
        asyncio.run(url_guard.validate_remote_image_url(bad_url, resolve_dns=False))


def test_ssrf_url_guard_blocks_dns_private_resolution_and_unsafe_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        # 1. Hostname resolving to private IP must be rejected
        async def _priv_dns(_host: str, _port: int) -> list[str]:
            return ["127.0.0.1"]

        monkeypatch.setattr(url_guard, "_resolve_host_ips", _priv_dns)
        with pytest.raises(url_guard.UnsafeImageURLError, match="blocked_resolved_ip"):
            await url_guard.validate_remote_image_url("https://rebind.example.com/img.png", resolve_dns=True)

        # 2. Public hostname resolving to Clash fake-IP (198.18.x.x) is allowed (while literal 198.18.x.x is blocked)
        async def _fake_ip_dns(_host: str, _port: int) -> list[str]:
            return ["198.18.12.34"]

        monkeypatch.setattr(url_guard, "_resolve_host_ips", _fake_ip_dns)
        assert await url_guard.validate_remote_image_url("https://cdn.example.com/img.png", resolve_dns=True) == "https://cdn.example.com/img.png"

        # 3. Redirect from public URL -> 127.0.0.1 must be blocked!
        async def _pub_dns(_host: str, _port: int) -> list[str]:
            return ["93.184.216.34"]

        monkeypatch.setattr(url_guard, "_resolve_host_ips", _pub_dns)

        class _RedirectResp:
            status = 302
            headers = {"Location": "http://127.0.0.1/secret.png"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        class _FakeSess:
            def __init__(self, **_kw: Any) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            def get(self, _url: str, **_kw: Any) -> _RedirectResp:
                return _RedirectResp()

        monkeypatch.setitem(sys.modules, "aiohttp", SimpleNamespace(ClientSession=_FakeSess, ClientTimeout=lambda total=15.0: total))
        with pytest.raises(url_guard.UnsafeImageURLError, match="blocked_ip"):
            await url_guard.fetch_safe_image_bytes("https://cdn.example.com/redirect.png")

    asyncio.run(_run())


def test_core_turn_staging_for_tools_and_receipt_feedback_loop(tmp_path: Path) -> None:
    """Inside a Core reply turn, visual tools stage attachments to Core Pacer and track receipt/reaction feedback."""

    async def _run() -> None:
        hub = reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        await plugin.initialize()
        try:
            assert plugin.runtime.library is not None
            assert plugin.runtime.feedback_store is not None
            stk, _ = await plugin.runtime.library.collect_sticker(
                image_bytes=_make_png(), overlay_text="耶", tags=["开心"]
            )
            umo = "qq:GroupMessage:123456"
            bot = _FakeOneBot()
            ev = _FakeEvent(umo=umo, bot=bot)

            # 1. Inside active Core turn -> tools MUST stage into Core Pacer, NEVER call direct send!
            ctx_extra: dict[str, Any] = {}
            with hub.open_turn_staging(umo, ctx_extra) as staged:
                res_stk = await plugin.visual_send_sticker(ev, stk.sticker_id)
                assert res_stk["ok"] is True
                assert res_stk["delivered"] is True
                assert res_stk["delivery_mode"] == "staged_core_pacer"
                assert bot.calls == []
                assert ev.sent_payloads == []

                res_gen = await plugin.visual_generate_image(ev, prompt="sunny meadow")
                assert res_gen["ok"] is True
                assert res_gen["delivered"] is True
                assert res_gen["delivery_mode"] == "staged_core_pacer"
                assert ev.sent_payloads == []

                res_edit = await plugin.visual_edit_image(ev, prompt="add hat", reference_ids=[stk.sticker_id])
                assert res_edit["ok"] is True
                assert res_edit["delivery_mode"] == "staged_core_pacer"
                assert ev.sent_payloads == []

                assert len(staged.attachments) == 3
                assert staged.attachments[0]["type"] == "sticker"
                assert staged.attachments[0]["sticker_id"] == stk.sticker_id
                assert staged.attachments[1]["type"] == "image"
                assert staged.attachments[2]["type"] == "image"
                assert ctx_extra["staged_sticker_ids"] == [stk.sticker_id]

            # 2. Outside Core turn -> direct send fallback still works cleanly!
            res_direct = await plugin.visual_send_sticker(ev, stk.sticker_id)
            assert res_direct["ok"] is True and res_direct["delivered"] is True
            assert "delivery_mode" not in res_direct
            assert len(bot.calls) == 1

            # 3. Receipt feedback loop: after_reply_sent captures platform_msg_ids & staged_sticker_ids
            await hub.bus.emit(
                "after_reply_sent",
                ReplySentEvent(
                    umo=umo,
                    group_id="123456",
                    reply_text="给你一张图！",
                    persona_id="anan",
                    metadata={
                        "platform_msg_ids": ["msg_9001", "msg_9002"],
                        "attachments": [{"sticker_id": stk.sticker_id, "platform_msg_ids": ["msg_9002"]}],
                        "staged_sticker_ids": [stk.sticker_id],
                    },
                ),
            )
            eff = plugin.runtime.feedback_store.get_sticker_effectiveness(stk.sticker_id)
            assert eff["sent_count"] == 1
            assert eff["confirmed_count"] == 1
            assert eff["last_platform_msg_ids"] == ["msg_9002"]

            # 4. Human positive reaction replying to platform_msg_id updates sticker effectiveness!
            await hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo=umo,
                    group_id="123456",
                    sender_id="u_bob",
                    sender_name="Bob",
                    text="哈哈哈这张太可爱了偷了",
                    metadata={"reply_to_id": "msg_9002"},
                ),
            )
            eff2 = plugin.runtime.feedback_store.get_sticker_effectiveness(stk.sticker_id)
            assert eff2["positive_count"] == 1
            assert eff2["avg_score"] > 0.0
            assert eff2["last_outcome"] == "positive_reaction"

            # 5. Barge-in cancellation outcome is tracked separately!
            await hub.bus.emit(
                "after_reply_sent",
                ReplySentEvent(
                    umo=umo,
                    group_id="123456",
                    reply_text="",
                    persona_id="anan",
                    metadata={
                        "staged_sticker_ids": [stk.sticker_id],
                        "barge_in_cancelled": True,
                    },
                ),
            )
            eff3 = plugin.runtime.feedback_store.get_sticker_effectiveness(stk.sticker_id)
            assert eff3["sent_count"] == 2
            assert eff3["cancelled_count"] == 1
            assert eff3["last_outcome"] == "barge_in_cancelled"
        finally:
            await plugin.terminate()
            reset_hub()

    asyncio.run(_run())
