"""V04 and V15. Exercise shared reference budgets and retries with real job persistence."""

import asyncio
import sqlite3
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.sdk import reset_hub
from visual_media.models import ImageGenResult, ImageJob, StickerEntry
from visual_media.runtime import VisualMediaRuntime
from visual_media.services.image_backends import _read_existing_files
from visual_media.services.image_protocols_extra import _read_ref_data_uris
from visual_media.store import VisualStore

ROOM = "qq:GroupMessage:88"
MEMBER = "member-999"


@pytest.fixture
def media(tmp_path):
    reset_hub()
    rt = VisualMediaRuntime(tmp_path, {"image_provider": "mock", "enable_embedding_search": False,
                                     "max_character_refs": 8})
    rt.start()
    try:
        for sid in [*(f"r{i}" for i in range(8)), "target", "second"]:
            file = tmp_path / f"{sid}.png"
            file.write_bytes(sid.encode())
            rt.store.upsert_sticker(StickerEntry(sid, "sha-" + sid, str(file)))
        asyncio.run(rt.generation.save_character({
            "key": "hero", "name": "Hero", "appearance": "blue hair", "references": [f"r{i}" for i in range(8)],
        }))
        yield rt
    finally:
        rt.stop()
        reset_hub()


def capture_requests(media, requests):
    (media.data_dir / "out.png").write_bytes(b"output")

    async def backend(req):
        requests.append(asdict(req))
        return ImageGenResult([str(media.data_dir / "out.png")], provider_id="builtin", model="actual-response-name")

    media.handle.register_slot("visual.image_backend", "builtin", backend, is_builtin=True)


@pytest.mark.parametrize("provider,limit", [
    ("google", 8), ("mock", 8), ("openai", 4), ("xai", 5), ("grok", 5), ("dashscope", 4), ("aliyun", 4),
])
def test_explicit_inputs_come_first_and_fit_actual_provider(media, provider, limit):
    calls = []
    capture_requests(media, calls)
    target, second = (str(media.data_dir / f"{name}.png") for name in ("target", "second"))
    checker = AsyncMock(return_value={"status": "pass", "issues": [], "reason": "match"})
    media.generation.checker.check = checker
    job = asyncio.run(media.generation.submit_job(
        mode="edit", prompt="swap", provider=provider, character_key="hero",
        reference_ids=["target", "sha-target"], reference_paths=[target, second], run_character_check=True,
    ))
    expected = [target, second] + [str(media.data_dir / f"r{i}.png") for i in range(limit - 2)]
    assert job.status == "completed" and job.reference_paths == expected
    assert len(calls) == 1 and calls[0]["reference_paths"] == expected
    assert checker.await_args.args[2] == expected[2:]
    again = asyncio.run(media.generation.retry_job(job.job_id))
    assert again.reference_paths == expected and calls[1] == calls[0]
    assert checker.await_args.args[2] == expected[2:]


@pytest.mark.parametrize("provider,limit", [("openai", 4), ("dashscope", 4), ("xai", 5), ("google", 8)])
def test_excess_explicit_images_rejected_before_job_and_usage(media, provider, limit):
    requests = []
    capture_requests(media, requests)
    with pytest.raises(ValueError, match=f"上限（{limit} 张）"):
        asyncio.run(media.generation.submit_job(
            prompt="swap", mode="edit", provider=provider, reference_ids=["target", *(f"r{i}" for i in range(limit))],
            character_key="hero",
        ))
    assert requests == [] and media.store.list_jobs()["total"] == 0 and media.gov_store.count_usage() == 0


def test_tool_uses_backend_capacity_even_without_provider_override(media):
    calls = []
    capture_requests(media, calls)
    media.generation.backend.provider = "openai"
    edited = asyncio.run(media.tools.tool_edit_image("修改", reference_ids=["target"], character_key="hero"))
    assert edited["ok"] and len(calls[0]["reference_paths"]) == 4
    assert Path(calls[0]["reference_paths"][0]).name == "target.png"


@pytest.mark.parametrize("reader", [_read_existing_files, _read_ref_data_uris])
def test_protocol_cannot_silently_omit_an_input_at_read_time(media, reader):
    paths = [str(media.data_dir / "target.png"), str(media.data_dir / "r1.png")]
    assert len(reader(paths, 2)) == 2
    with pytest.raises(ValueError, match="上限"):
        reader(paths, 1)
    Path(paths[0]).unlink()
    with pytest.raises(ValueError, match="失效"):
        reader(paths, 2)


def test_rendered_template_snapshot_survives_restarts_and_keeps_quotas(media):
    async def run():
        requests = []
        capture_requests(media, requests)
        media.templates.upsert_template({
            "template_id": "water", "prompt": "watercolor({prompt})", "negative_prompt": "neon",
            "aspect_ratio": "3:4", "resolution": "2K",
        })
        job = await media.generation.submit_job(
            prompt="tea", template_id="water", requester_user=MEMBER, requester_scope=ROOM,
            options={"quality": "high", "n": 2, "seed": 52}, run_character_check=False,
        )
        media.templates.upsert_template({"template_id": "water", "prompt": "changed({prompt})"})
        immediate = await media.generation.retry_job(job.job_id)
        assert immediate.prompt == job.prompt == "watercolor(tea)"
        assert requests[0]["options"] == {"negative_prompt": "neon", "quality": "high", "n": 2, "seed": 52}
        assert requests[0]["resolution"] == "2K" and requests[0]["aspect_ratio"] == "3:4"
        assert requests[0] == requests[1]
        assert media.templates.delete_template("water")
        media.stop()
        media.start()
        capture_requests(media, requests)
        retry = await media.handle.hub.panel.dispatch("POST", "/api/dynamics/visual/jobs/retry",
                                                      body={"job_id": job.job_id, "requester_user": "other"})
        assert retry["job"]["status"] == "completed"
        assert "retry_snapshot" not in retry["job"] and MEMBER not in str(retry)
        assert requests[2] == requests[0]
        assert media.gov_store.count_usage() == 3
        assert media.gov_store.count_usage(scope_type="group", scope_id=ROOM) == 3
        assert media.gov_store.count_usage(scope_type="user", scope_id=MEMBER) == 3
        assert media.gov_store.count_usage(scope_type="user", scope_id="other") == 0
        media.limits.upsert_rule({"scope_id": MEMBER, "scope_type": "user", "daily_limit": 3})
        with pytest.raises(ValueError, match="daily_quota_exceeded"):
            await media.handle.hub.panel.dispatch("POST", "/api/dynamics/visual/jobs/retry",
                                                   body={"job_id": retry["job"]["job_id"]})
        assert len(requests) == 3

    asyncio.run(run())


@pytest.mark.parametrize("change", ["file", "scope", "profile", "policy"])
def test_retry_cannot_reuse_removed_or_restricted_inputs(media, change):
    async def run():
        calls = []
        capture_requests(media, calls)
        job = await media.generation.submit_job(
            mode="edit", prompt="edit", reference_ids=["target"], character_key="hero",
            requester_scope=ROOM, requester_user=MEMBER,
        )
        if change == "file":
            await asyncio.to_thread(Path(job.reference_paths[0]).unlink)
        elif change == "scope":
            item = media.store.get_sticker("target")
            item.scope_mode = "pending"
            media.store.upsert_sticker(item)
        elif change == "profile":
            await media.generation.save_character({"key": "hero", "references": ["r2"]})
        else:
            media.library.set_policy(scope_key=ROOM, allow_generation=False)
        with pytest.raises((ValueError, PermissionError), match="重新提供原图|generation_disabled_by_policy") as exc:
            await media.generation.retry_job(job.job_id)
        assert str(media.data_dir) not in str(exc.value)
        assert media.gov_store.count_usage() == len(calls) == 1

    asyncio.run(run())


def test_extension_private_options_are_not_written_to_history_or_tool_result(media):
    job = asyncio.run(media.generation.submit_job(
        prompt="tea", requester_user=MEMBER, options={"extension_private": "synthetic-sensitive-option"},
    ))
    row = media.store.fetchone("SELECT retry_json FROM generation_jobs WHERE job_id = ?", (job.job_id,))
    assert "synthetic-sensitive-option" not in row["retry_json"]
    assert "synthetic-sensitive-option" not in str(job.to_dict()) and MEMBER not in str(job.to_dict())
    assert not job.to_dict()["retryable"]
    with pytest.raises(ValueError, match="扩展参数"):
        asyncio.run(media.generation.retry_job(job.job_id))


@pytest.mark.parametrize("changed", ["provider", "api_base"])
def test_retry_cannot_send_original_input_to_a_new_destination(media, changed):
    calls = []
    capture_requests(media, calls)
    job = asyncio.run(media.generation.submit_job(prompt="tea", reference_ids=["target"]))
    setattr(media.generation.backend, changed, "changed")
    with pytest.raises(ValueError, match="后端已切换"):
        asyncio.run(media.generation.retry_job(job.job_id))
    assert len(calls) == media.gov_store.count_usage() == 1


@pytest.mark.parametrize("history", [True, False])
def test_deleted_jobs_are_not_recoverable_from_the_preview_cache(media, history):
    media.config["history_enabled"] = history
    job = asyncio.run(media.generation.submit_job(prompt="private", requester_scope=ROOM, requester_user=MEMBER))
    assert (media.store.get_job(job.job_id) is not None) is history
    assert media.generation.get_job(job.job_id).prompt == "private"
    assert media.generation.delete_job(job.job_id)
    assert media.generation.get_job(job.job_id) is None
    with pytest.raises(KeyError):
        asyncio.run(media.generation.retry_job(job.job_id))


def test_retry_preserves_persona_policy_and_honors_revocation(media):
    async def run():
        result = await media.tools.tool_generate_image("tea", scope_key=ROOM, persona_id="anan", requester_user=MEMBER)
        assert result["ok"] and "persona_id" not in result["job"]
        media.library.set_policy(scope_key=ROOM, persona_id="anan", allow_generation=False)
        assert media.library.get_policy(ROOM).allow_generation
        with pytest.raises(PermissionError, match="generation_disabled_by_policy"):
            await media.generation.retry_job(result["job"]["job_id"])
        assert media.gov_store.count_usage() == 1

    asyncio.run(run())


def test_schema_upgrade_preserves_legacy_history_without_guessing_sender(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    store = VisualStore(path)
    store.init()
    store.upsert_job(ImageJob("old", "generate", "completed", "old prompt", requester_scope=ROOM))
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE generation_jobs DROP COLUMN requester_user")
        db.execute("ALTER TABLE generation_jobs DROP COLUMN retry_json")
        db.execute("UPDATE _sdk_schema_meta SET value='1' WHERE key='schema_version'")
    db.close()
    upgraded = VisualStore(path)
    upgraded.init()
    try:
        legacy = upgraded.get_job("old")
        assert legacy.prompt == "old prompt" and not legacy.to_dict()["retryable"]
        assert "请求人" in legacy.retry_reason
        assert upgraded.list_jobs(requester_scope=ROOM, requester_user=MEMBER)["total"] == 0
    finally:
        upgraded.close()
