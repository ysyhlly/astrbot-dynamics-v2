"""Regression tests for VIS-1..VIS-15 audit fixes in packages/visual_media."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image as PilImage

from chat_dynamics.sdk import ReplyDraft, TurnEvent, reset_hub
from visual_media import VisualMediaPlugin, VisualMediaRuntime
from visual_media.models import ImageGenRequest, ImageGenResult
from visual_media.services.image_backends import BuiltinImageBackend
from visual_media.services.image_protocols_extra import DashScopeImageBackend
from visual_media.services.templates_limits import format_deny_reason


def _make_png(w: int = 48, h: int = 48, color: tuple[int, int, int] = (200, 60, 60), *, fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    im = PilImage.new("RGB", (w, h), color)
    im.save(buf, format=fmt)
    return buf.getvalue()


def _make_grid_sheet(rows: int = 2, cols: int = 2) -> bytes:
    im = PilImage.new("RGB", (cols * 40, rows * 40), (255, 255, 255))
    for r in range(rows):
        for c in range(cols):
            box = PilImage.new("RGB", (24, 24), (40 + r * 50, 60 + c * 50, 180))
            im.paste(box, (c * 40 + 8, r * 40 + 8))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_vis1_cmd_split_enforces_policy_max_grid_and_pending_scope(tmp_path: Path) -> None:
    async def _run() -> None:
        reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False, "split_max_grid": 2, "audit_required": True})
        rt.start()
        try:
            assert rt.library and rt.commands
            pub, _ = await rt.library.collect_sticker(image_bytes=_make_png(color=(10, 180, 90)), scope_mode="public", overlay_text="keepme")
            ev = SimpleNamespace(unified_msg_origin="aiocqhttp:GroupMessage:555", get_sender_id=lambda: "u1")

            # Respects split_max_grid=2 even if caller requests 12x12, saves as pending (not public)
            res = await rt.commands.cmd_split(ev, "12x12", image_bytes=_make_grid_sheet(2, 2))
            assert res["ok"] is True
            assert res["count"] <= 4
            assert rt.store.get_sticker(pub.sticker_id) is not None
            split_stks = [s for s in rt.store.all_stickers() if s.sticker_id != pub.sticker_id]
            assert split_stks and all(s.scope_mode == "pending" and s.origin_scope == "aiocqhttp:GroupMessage:555" for s in split_stks)

            # Group policy disabling stickers blocks /切图
            rt.library.set_policy(scope_key="555", allow_stickers=False, frequency="off")
            denied = await rt.commands.cmd_split(ev, "2x2", image_bytes=_make_grid_sheet(2, 2))
            assert denied["ok"] is False and "关闭表情包权限" in denied["text"]
        finally:
            rt.stop()

    asyncio.run(_run())


def test_vis2_on_turn_ingested_collects_external_path_and_http_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ext_dir = tmp_path / "astrbot_cache"
    ext_dir.mkdir()
    ext_file = ext_dir / "chat_img.png"
    ext_file.write_bytes(_make_grid_sheet(2, 2))
    remote_bytes = _make_png(color=(220, 120, 12))

    class _FakeContent:
        async def iter_chunked(self, _n: int):
            yield remote_bytes

    class _FakeResp:
        status = 200
        content = _FakeContent()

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

        def get(self, _url: str, **_kw: Any) -> _FakeResp:
            return _FakeResp()

    fake_aiohttp = SimpleNamespace(ClientSession=_FakeSess, ClientTimeout=lambda total=15.0: total)
    monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)
    from visual_media.services import url_guard

    async def _fake_resolve(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(url_guard, "_resolve_host_ips", _fake_resolve)

    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path / "vis_data", config={"auto_collect_stickers": True, "enable_embedding_search": False})
        rt.start()
        try:
            await hub.bus.emit(
                "on_turn_ingested",
                TurnEvent(
                    umo="aiocqhttp:GroupMessage:777",
                    group_id="777",
                    sender_id="u1",
                    sender_name="Bob",
                    text="",
                    metadata={
                        "image_attachments": [
                            {"file_path": ext_file.as_uri(), "overlay_text": "本地缓存图"},
                            {"url": "https://cdn.example.test/remote.png", "overlay_text": "远程图"},
                        ]
                    },
                ),
            )
            assert rt.tools is not None
            await rt.tools.wait_pending_auto_collect()
            stks = rt.store.all_stickers()
            assert len(stks) == 2
            assert all(s.scope_mode == "pending" for s in stks)
        finally:
            rt.stop()

    asyncio.run(_run())


def test_vis3_llm_tools_deliver_images_redact_paths_and_have_args_docstrings(tmp_path: Path) -> None:
    async def _run() -> None:
        reset_hub()
        plugin = VisualMediaPlugin(context=SimpleNamespace(), config={"image_provider": "mock"})
        plugin.runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        await plugin.initialize()
        try:
            for tool_name in ("visual_search_stickers", "visual_send_sticker", "visual_generate_image", "visual_edit_image", "visual_list_templates"):
                doc = getattr(VisualMediaPlugin, tool_name).__doc__ or ""
                assert "Args:" in doc, f"{tool_name} missing Args docstring"

            assert plugin.runtime.library is not None
            stk, _ = await plugin.runtime.library.collect_sticker(image_bytes=_make_png(), overlay_text="开心")

            sent_payloads: list[Any] = []

            class _Ev:
                unified_msg_origin = "aiocqhttp:GroupMessage:888"

                def get_sender_id(self) -> str:
                    return "u88"

                def image_result(self, path: str) -> dict[str, str]:
                    return {"image": path}

                async def send(self, payload: Any) -> None:
                    sent_payloads.append(payload)

            ev = _Ev()
            r_stk = await plugin.visual_send_sticker(ev, stk.sticker_id)
            assert r_stk["ok"] is True and r_stk["delivered"] is True and "file_path" not in r_stk

            r_gen = await plugin.visual_generate_image(ev, prompt="cute cat")
            assert r_gen["ok"] is True and r_gen["delivered"] is True
            assert "output_paths" not in r_gen["job"] and r_gen["job"]["output_count"] == 1

            r_edit = await plugin.visual_edit_image(ev, prompt="add hat", reference_ids=[stk.sticker_id])
            assert r_edit["ok"] is True and r_edit["delivered"] is True
            assert "output_paths" not in r_edit["job"] and "reference_paths" not in r_edit["job"]
            assert len(sent_payloads) == 3
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_vis4_vis5_vis6_scope_matching_meme_strip_and_favorite_search(tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library and rt.commands and rt.tools
            stk, _ = await rt.library.collect_sticker(image_bytes=_make_png(), overlay_text="早安猫猫", tags=["早安"])
            await rt.library.update_sticker(stk.sticker_id, {"is_favorite": True})

            # VIS-6: unrelated query must NOT return favorite sticker
            assert await rt.library.search_stickers("完全不存在的关键词xyz") == []
            assert len(await rt.library.search_stickers("早安")) == 1

            # VIS-4: policy set on bare group_id "123456" blocks full UMO command & tool
            rt.library.set_policy(scope_key="123456", allow_generation=False, allow_stickers=True)
            ev = SimpleNamespace(unified_msg_origin="aiocqhttp:GroupMessage:123456", get_sender_id=lambda: "u1")
            res_gen = await rt.commands.cmd_generate(ev, "sunset")
            assert res_gen["ok"] is False and "关闭生图权限" in res_gen["text"]
            res_tool = await rt.tools.tool_generate_image("sunset", scope_key="aiocqhttp:GroupMessage:123456")
            assert res_tool["ok"] is False and res_tool["error"] == "generation_disabled_by_policy"

            # VIS-4: receipt recorded on bare "123456" is visible to full UMO
            rt.library.record_sent(stk.sticker_id, scope_key="123456")
            assert rt.store.recent_receipts("aiocqhttp:GroupMessage:123456", since_ts=time.time() - 60)

            # VIS-5: send_target_blacklist blocks both after_reply_draft and tool_send_sticker, stripping tag without leaking
            rt.update_config({"send_target_blacklist": ["123456"]})
            draft = await hub.bus.run_middleware(
                "after_reply_draft", ReplyDraft(umo="aiocqhttp:GroupMessage:123456", group_id="123456", persona_id="", text=f"[MEME:{stk.sticker_id}]")
            )
            assert draft.text == "" and not draft.attachments and draft.suppress is True
            t_send = await rt.tools.tool_send_sticker(stk.sticker_id, scope_key="aiocqhttp:GroupMessage:123456")
            assert t_send["ok"] is False and t_send["error"] == "stickers_blocked_by_target_filter"
        finally:
            rt.stop()

    asyncio.run(_run())


def test_vis7_jpeg_mime_sniffing_and_openai_edit_requires_ref(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured_mime: list[str] = []

    class _FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def json(self, **_kw: Any):
            return {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(_make_png()).decode()}}]}}]}

    class _FakeSess:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def post(self, _url: str, **kw: Any):
            for part in kw["json"]["contents"][0]["parts"]:
                if "inlineData" in part:
                    captured_mime.append(part["inlineData"]["mimeType"])
            return _FakeResp()

    monkeypatch.setitem(sys.modules, "aiohttp", SimpleNamespace(ClientSession=_FakeSess, ClientTimeout=lambda total=10.0: total, ClientError=RuntimeError))

    async def _run() -> None:
        jpg_path = tmp_path / "wrong_ext.png"
        jpg_path.write_bytes(_make_png(fmt="JPEG"))

        backend = BuiltinImageBackend(provider="google", api_key="k", output_dir=tmp_path)
        await backend(ImageGenRequest(prompt="edit", mode="edit", reference_paths=[str(jpg_path)]))
        assert captured_mime == ["image/jpeg"]

        oa_backend = BuiltinImageBackend(provider="openai", api_key="k", output_dir=tmp_path)
        with pytest.raises(ValueError, match="requires at least one reference image"):
            await oa_backend(ImageGenRequest(prompt="edit", mode="edit", reference_paths=[]))

    asyncio.run(_run())


def test_vis8_vis9_vis10_vis11_vis12_vis13_vis14_vis15(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _run() -> None:
        hub = reset_hub()
        rt = VisualMediaRuntime(
            tmp_path,
            config={
                "image_provider": "mock",
                "enable_embedding_search": False,
                "default_rate_limit_enabled": True,
                "default_rate_limit_max_requests": 1,
                "phash_hamming_threshold": 5,
            },
        )
        rt.start()
        try:
            assert rt.library and rt.generation and rt.limits and rt.commands

            # VIS-8: reject non-bytes image_bytes on REST routes (no 2GB allocation / no TypeError 500)
            with pytest.raises(ValueError, match="image_bytes"):
                await hub.panel.dispatch("POST", "/api/dynamics/visual/stickers", body={"image_bytes": 2000000000})
            with pytest.raises(ValueError, match="image_bytes"):
                await hub.panel.dispatch("POST", "/api/dynamics/visual/stickers/split", body={"image_bytes": "not_bytes"})

            # VIS-11: /stickers/duplicates defaults to configured phash_hamming_threshold=5 and runs cleanly
            dup_res = await hub.panel.dispatch("GET", "/api/dynamics/visual/stickers/duplicates")
            assert dup_res["threshold"] == 5

            # VIS-11: /preferences with cooldown_seconds=None does not raise TypeError
            pref_res = await hub.panel.dispatch("POST", "/api/dynamics/visual/preferences", body={"scope_key": "g_null", "cooldown_seconds": None})
            assert pref_res["preference"]["cooldown_seconds"] == 120.0

            # VIS-11: quota/policy denial in /generate and /jobs/retry raises ValueError (HTTP 400 in dispatch_http)
            j_ok = await hub.panel.dispatch("POST", "/api/dynamics/visual/generate", body={"prompt": "first", "requester_scope": "g_lim"})
            with pytest.raises(ValueError, match="session_rate_limit_exceeded"):
                await hub.panel.dispatch("POST", "/api/dynamics/visual/generate", body={"prompt": "second", "requester_scope": "g_lim"})
            with pytest.raises(ValueError, match="session_rate_limit_exceeded"):
                await hub.panel.dispatch("POST", "/api/dynamics/visual/jobs/retry", body={"job_id": j_ok["job"]["job_id"]})

            # VIS-10: private chat (group_id == user_id) does not double-count, and reset_usage matches bare group_id
            rt.limits.record_job(group_id="u_priv", user_id="u_priv", job_id="j_priv_1")
            assert rt.gov_store.count_usage(scope_id="u_priv") == 1
            rt.limits.record_job(group_id="aiocqhttp:GroupMessage:4242", user_id="u2", job_id="j_grp_1")
            assert rt.limits.reset_usage(scope_id="4242") >= 1

            # VIS-12: history_enabled=False still supports /jobs/preview
            rt.update_config({"history_enabled": False, "default_rate_limit_enabled": False})
            j_nohist = await rt.generation.submit_job(prompt="ephemeral cat")
            assert rt.store.get_job(j_nohist.job_id) is None
            prev = await hub.panel.dispatch("GET", "/api/dynamics/visual/jobs/preview", query={"job_id": j_nohist.job_id})
            assert prev["data_base64"]

            # VIS-15: /视觉模板 lists builtin templates, /找表情 omits stk_* IDs, error formatting hides paths/quotes
            tpl_cmd = await rt.commands.cmd_list_templates()
            assert tpl_cmd["ok"] is True and tpl_cmd["count"] >= 4
            assert "/视觉模板" in rt.commands.help_text()
            assert "未找到角色参考档案「alice」" in format_deny_reason(str(KeyError("Character profile not found: alice")))
            assert "C:\\secret" not in format_deny_reason("Reference file missing on disk: C:\\secret\\a.png")

            # VIS-15: precheck_generate rejects empty template_id "/生图 模板:" and missing api_key
            ev = SimpleNamespace(unified_msg_origin="qq:group:99", get_sender_id=lambda: "u9")
            assert rt.commands.precheck_generate(ev, "模板:") == "empty"
            rt.generation.backend.provider = "google"
            rt.generation.backend.api_key = ""
            assert rt.commands.precheck_generate(ev, "a cat") == "missing_api_key"
            rt.generation.backend.provider = "mock"

            # VIS-9: cross-scope dedup upgrades pending sticker to public on explicit public upload
            img_b = _make_png(color=(77, 133, 211))
            s_pend, created1 = await rt.library.collect_sticker(image_bytes=img_b, scope_mode="pending", origin_scope="g1")
            assert created1 is True and s_pend.scope_mode == "pending"
            s_pub, created2 = await rt.library.collect_sticker(image_bytes=img_b, scope_mode="public")
            assert created2 is False and s_pub.scope_mode == "public"
        finally:
            rt.stop()

        # VIS-12: after runtime.stop(), store connection stays closed
        assert rt.store._conn is None

    asyncio.run(_run())
    # VIS-14: recent_receipts marked planned in config_schema.json
    schema = json.loads((Path(__file__).resolve().parents[2] / "packages/visual_media/config_schema.json").read_text(encoding="utf-8"))
    items = {i["key"]: i for g in schema["groups"] for i in g["items"]}
    assert items["recent_receipts"].get("planned") is True


def test_vis13_dashscope_async_shared_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    poll_timeouts: list[float] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status = 200
            self._p = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def json(self, **_kw: Any):
            return self._p

    class _FakeSess:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def post(self, _url: str, **_kw: Any):
            return _FakeResp({"output": {"task_id": "t_deadline"}})

        def get(self, _url: str, **kw: Any):
            poll_timeouts.append(kw["timeout"].total)
            return _FakeResp({"output": {"task_status": "RUNNING"}})

    class _FakeTimeout:
        def __init__(self, total: float = 0.0) -> None:
            self.total = total

    monkeypatch.setitem(sys.modules, "aiohttp", SimpleNamespace(ClientSession=_FakeSess, ClientTimeout=_FakeTimeout))

    async def _run() -> None:
        backend = DashScopeImageBackend(api_key="k", model="wanx2.1-t2i-turbo", timeout=5.0, poll_interval=0.01, output_dir=tmp_path)
        backend.timeout = 0.05
        with pytest.raises(TimeoutError):
            await backend.generate(ImageGenRequest(prompt="test", model="wanx2.1-t2i-turbo"))
        assert poll_timeouts and all(t <= 5.0 for t in poll_timeouts)

    asyncio.run(_run())


def test_vis12_auto_redraw_cancel_preserves_pass1_output(tmp_path: Path) -> None:
    async def _run() -> None:
        reset_hub()
        rt = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
        rt.start()
        try:
            assert rt.library and rt.generation
            ref, _ = await rt.library.collect_sticker(image_bytes=_make_png(), scope_mode="reference")
            await rt.generation.save_character({"key": "mika", "name": "Mika", "references": [ref.sticker_id]})

            call_n = {"n": 0}
            pass1_file = rt.generation.output_dir / "pass1.png"
            pass1_file.write_bytes(_make_png())

            async def _slot(req: ImageGenRequest) -> ImageGenResult:
                call_n["n"] += 1
                if call_n["n"] == 1:
                    return ImageGenResult(output_paths=[str(pass1_file)], provider_id="builtin", model="mock")
                raise asyncio.CancelledError()

            async def _fake_check(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {"status": "mismatch", "issues": ["hair color"]}

            rt.handle.register_slot("visual.image_backend", "builtin", _slot, is_builtin=True)
            rt.generation.checker.enabled = True
            rt.generation.checker.check = _fake_check  # type: ignore[method-assign]

            with pytest.raises(asyncio.CancelledError):
                await rt.generation.submit_job(prompt="smile", character_key="mika")

            jobs = rt.store.list_jobs()["items"]
            assert jobs and jobs[0]["status"] == "completed" and jobs[0]["output_paths"] == [str(pass1_file)]
        finally:
            rt.stop()

    asyncio.run(_run())
