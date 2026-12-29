"""A01. Character comparison must never acquire the Core reply's vision authority."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import model_profiles, register_extension, reset_hub
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime

ASTRA = "openai-responses/gpt-6.3-astra"
LOCAL = model_profiles.DEFAULT_ID
PREFIX = "/api/dynamics/visual"


@pytest.fixture
def visual(tmp_path):
    hub = reset_hub()
    runtime = VisualMediaRuntime(tmp_path, {"image_provider": "mock", "enable_embedding_search": False,
                                           "character_check_provider": ASTRA, "character_check_enabled": True,
                                           "vision_provider_id": ASTRA})
    runtime.start()
    try:
        for sid, scope in (("ref", "reference"), ("base", "public"), ("restricted", "group")):
            path = tmp_path / f"{sid}.png"
            path.write_bytes(b"synthetic")
            runtime.store.upsert_sticker(StickerEntry(sid, sid, str(path), scope_mode=scope))
        asyncio.run(runtime.generation.save_character({"key": "hero", "references": ["ref"]}))
        yield runtime, hub
    finally:
        runtime.stop()
        reset_hub()


def test_reject_config_before_mutation_allow_disabling_and_unrelated_saves(visual):
    rt, hub = visual
    state = asyncio.run(hub.panel.dispatch("GET", PREFIX + "/config"))
    assert state["character_check"]["state"] == "unsupported" and "Astra" in state["character_check"]["message"]
    assert state["config"]["character_check_provider"] == ASTRA
    rt.update_config({"default_aspect_ratio": "3:4"})
    rt.update_config({"character_check_enabled": False})
    saved = rt._config_path.read_bytes()
    with pytest.raises(ValueError, match="Astra"):
        asyncio.run(hub.panel.dispatch("POST", PREFIX + "/config",
                                       body={"character_check_enabled": True, "default_aspect_ratio": "1:1"}))
    assert saved == rt._config_path.read_bytes()
    assert not rt.generation.checker.enabled and rt.config["default_aspect_ratio"] == "3:4"
    assert rt.generation.checker.provider_id == rt.config["vision_provider_id"] == ASTRA
    supported = rt.update_config({"character_check_enabled": True, "character_check_provider": LOCAL})
    assert supported["character_check"]["state"] == "local"
    with pytest.raises(ValueError, match="Astra"):
        rt.update_config({"character_check_provider": ASTRA})
    with pytest.raises(ValueError, match="本地"):
        rt.update_config({"character_check_provider": "non-registered"})
    assert rt.generation.checker.provider_id == LOCAL
    assert rt.config["vision_provider_id"] == ASTRA


def test_model_binding_rejects_new_invalid_override_and_can_restore_legacy_setting(visual):
    rt, hub = visual
    core = register_extension("chat_dynamics", "2", title="Core", official=True)
    try:
        hub.model_routes.publish(core, {"visual_media": {"character_check_provider": LOCAL}})
        assert rt.generation.checker.provider_id == LOCAL
        hub.model_routes.publish(core, {})
        assert rt.generation.checker.provider_id == ASTRA
        assert rt.get_config_payload()["character_check"]["state"] == "unsupported"
        rt.update_config({"character_check_provider": LOCAL})
        with pytest.raises(ValueError, match="Astra"):
            hub.model_routes.publish(core, {"visual_media": {"character_check_provider": ASTRA}})
        assert rt.generation.checker.provider_id == LOCAL
        assert rt.config["vision_provider_id"] == ASTRA
    finally:
        core.dispose()


@pytest.mark.parametrize("force", [None, True])
def test_unsuitable_legacy_config_no_downstream_images_or_redraw(visual, force):
    rt, hub = visual
    no_call = AsyncMock(side_effect=AssertionError("must not call a gateway"))
    hub.llm.bind_chat(no_call)

    async def run():
        job = await rt.generation.submit_job(prompt="portrait", character_key="hero", run_character_check=force)
        assert job.status == "completed" and len(job.output_paths) == 1
        assert job.check_result["status"] == "unknown" and job.check_result["checked_images"] == 0
        assert job.check_result["reason"] == "unsupported_check_provider"
        assert "角色未核对" in job.check_result["message"] and "Astra" in job.check_result["message"]
        assert not job.check_result.get("auto_redrawn")
        jobs = await hub.panel.dispatch("GET", PREFIX + "/jobs")
        assert jobs["items"][0]["check_result"] == job.check_result
        manual = await hub.panel.dispatch("POST", PREFIX + "/characters/check", body={"key": "hero", "job_id": job.job_id})
        assert manual["check_result"] == job.check_result
        no_call.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("provider_id", [ASTRA, "custom-image-id"])
def test_host_default_denied_by_host_keeps_output_and_reports_unknown(visual, provider_id):
    rt, hub = visual
    rt.update_config({"character_check_provider": ""})
    host = SimpleNamespace(llm_generate=AsyncMock(side_effect=AssertionError("must not fall back")))
    bind_host_llm_gateway(host, hub.llm, lambda: SimpleNamespace(reply_provider=provider_id),
                          get_tuning=lambda: {"vision_provider": provider_id})
    job = asyncio.run(rt.generation.submit_job(prompt="portrait", character_key="hero"))
    assert job.status == "completed" and job.output_paths
    assert job.check_result["status"] == "unknown"
    assert "角色未核对" in job.check_result["message"] and "授权" in job.check_result["message"]
    assert job.check_result["reason"] == "check_failed:ValueError"
    assert not job.check_result.get("auto_redrawn")
    host.llm_generate.assert_not_called()


def test_checker_exception_preserves_output_without_leaking_error(visual):
    rt, hub = visual
    rt.update_config({"character_check_provider": LOCAL})
    rt.generation.checker.check = AsyncMock(side_effect=ValueError("sensitive detail"))
    job = asyncio.run(rt.generation.submit_job(prompt="portrait", character_key="hero"))
    assert job.status == "completed" and job.output_paths
    assert job.check_result["status"] == "unknown" and "角色未核对" in job.check_result["message"]
    assert "sensitive detail" not in str(job.to_dict())
    assert rt.generation.checker.check.await_count == 1


def test_local_check_sees_character_only_and_can_redraw_once(visual):
    rt, hub = visual
    rt.update_config({"character_check_provider": LOCAL})
    chat = AsyncMock(side_effect=[
        '{"status":"mismatch","issues":["eyes"],"reason":"eye color"}',
        '{"status":"pass","issues":[],"reason":"match"}',
    ])
    hub.llm.bind_chat(chat)
    job = asyncio.run(rt.generation.submit_job(prompt="portrait", mode="edit", reference_ids=["base"], character_key="hero"))
    assert job.status == "completed"
    assert job.check_result["status"] == "pass" and job.check_result["auto_redrawn"]
    assert chat.await_count == 2
    for call in chat.await_args_list:
        kwargs = call.kwargs
        assert kwargs["provider_id"] == LOCAL and kwargs["local_only"] and kwargs["require_vision"]
        assert "vision_task" not in kwargs
        assert len(kwargs["image_urls"]) == 2
        assert kwargs["image_urls"][0] == str(rt.data_dir / "ref.png")
        assert str(rt.data_dir / "base.png") not in kwargs["image_urls"]
    with pytest.raises(ValueError, match="scope_mode"):
        asyncio.run(rt.generation.test_character_check("hero", sticker_id="restricted"))
    assert chat.await_count == 2


def test_missing_profile_reference_does_not_promote_the_edit_input(visual):
    rt, hub = visual
    rt.update_config({"character_check_provider": LOCAL})
    chat = AsyncMock()
    hub.llm.bind_chat(chat)
    asyncio.run(rt.generation.save_character({"key": "hero", "references": []}))
    job = asyncio.run(rt.generation.submit_job(prompt="portrait", mode="edit", reference_ids=["base"], character_key="hero"))
    assert job.status == "completed"
    assert job.check_result["status"] == "unknown" and job.check_result["reason"] == "missing_output_or_reference"
    chat.assert_not_called()


@pytest.mark.parametrize("change", ["echo", "unlink", "scope"])
def test_changed_check_sources_never_reach_the_model(visual, change):
    rt, hub = visual
    rt.update_config({"character_check_provider": LOCAL})
    chat = AsyncMock()
    hub.llm.bind_chat(chat)
    output = rt.data_dir / "out.png"
    output.write_bytes(b"synthetic")

    async def backend(req):
        if change == "echo":
            return {"output_paths": [req.reference_paths[0]]}
        if change == "unlink":
            await rt.generation.save_character({"key": "hero", "references": []})
        else:
            ref = rt.store.get_sticker("ref")
            ref.scope_mode = "group"
            rt.store.upsert_sticker(ref)
        return {"output_paths": [str(output)]}

    rt.handle.register_slot("visual.image_backend", "builtin", backend, is_builtin=True)
    job = asyncio.run(rt.generation.submit_job(prompt="portrait", mode="edit", reference_ids=["base"], character_key="hero"))
    assert job.status == "completed" and job.check_result["status"] == "unknown"
    assert job.check_result["reason"] == "check_inputs_changed"
    chat.assert_not_called()


def test_retry_of_unchecked_job_does_not_add_a_new_check(visual):
    rt, hub = visual
    rt.update_config({"character_check_enabled": False, "character_check_provider": LOCAL})
    chat = AsyncMock()
    hub.llm.bind_chat(chat)
    job = asyncio.run(rt.generation.submit_job(prompt="portrait", character_key="hero"))
    rt.update_config({"character_check_enabled": True})
    retry = asyncio.run(rt.generation.retry_job(job.job_id))
    assert retry.status == "completed" and retry.check_result is None
    chat.assert_not_called()
