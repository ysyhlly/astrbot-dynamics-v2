"""Disposable gallery and task lifecycle checks. No real image provider or delivery."""

import asyncio
import io
from types import SimpleNamespace as NS

import pytest
from PIL import Image, ImageDraw

from chat_dynamics.sdk import TurnEvent, reset_hub
from visual_media.models import CharacterProfile, ImageGenResult, ImageJob, StickerEntry
from visual_media.runtime import VisualMediaRuntime

A = "a:GroupMessage:123"
B = "b:GroupMessage:123"
PRIVATE = "a:FriendMessage:123"


def start(path):
    reset_hub()
    rt = VisualMediaRuntime(path, {"image_provider": "mock", "enable_embedding_search": False,
                                  "steal_pool_capacity": 10, "max_disk_mb": 16, "max_reg_num": 20})
    rt.start()
    return rt


@pytest.fixture
def visual(tmp_path):
    rt = start(tmp_path)
    try:
        yield rt
    finally:
        if rt.handle:
            rt.stop()
        reset_hub()


def seed(rt, sid, scope, mb=0):
    path = rt.data_dir / f"{sid}.png"
    path.write_bytes(b"stub")
    return rt.store.upsert_sticker(StickerEntry(sid, f"hash-{sid}", str(path), scope_mode=scope,
                                                tags=["sun"], byte_size=mb * 1024**2))


@pytest.mark.parametrize("original", ["reference", "public"])
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_reference_isolation_uses_one_identity_for_sha_and_id(visual, original, order):
    service, store = visual.generation, visual.store
    item = seed(visual, "test", original)
    for key, ref in (("a", item.sticker_id), ("b", item.sha256)):
        profile = asyncio.run(service.save_character({"key": key, "references": [ref], "isolate_references": True}))
        assert profile.references == [item.sticker_id]
    # Simulate a pre-upgrade association stored under the other representation.
    store.upsert_character(CharacterProfile("b", "b", references=[item.sha256], isolate_references=True))
    assert service.delete_character(order[0])
    assert store.get_sticker("test").scope_mode == "reference"
    assert not asyncio.run(visual.library.search_stickers("sun", scope_key=A))
    assert service.delete_character(order[1])
    assert store.get_sticker("test").scope_mode == original


def sheet():
    image = Image.new("RGB", (256, 256), "white")
    draw = ImageDraw.Draw(image)
    for i, colour in enumerate(("red", "blue", "green", "yellow")):
        x, y = (i % 2) * 128 + 24, (i // 2) * 128 + 24
        draw.rectangle((x, y, x + 72, y + 72), fill=colour)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def test_legacy_intake_does_not_collapse_user_and_room_or_other_bot(visual):
    async def run():
        rt = visual
        event = TurnEvent(umo=A, group_id="123", sender_id="u", sender_name="user", text="[图片]",
                          metadata={"image_attachments": [{"bytes": sheet()}]})
        rt.library.set_policy(scope_key=PRIVATE, auto_collect=True)
        await rt.tools.on_turn_ingested(event)
        await rt.tools.wait_pending_auto_collect()
        assert not rt.store.all_stickers()
        rt.config.update(auto_collect_stickers=True, audit_required=False, steal_target_blacklist=[A])
        await rt.tools.on_turn_ingested(event)
        await rt.tools.wait_pending_auto_collect()
        assert not rt.store.all_stickers()
        rt.config.update(steal_target_blacklist=[])
        await rt.tools.on_turn_ingested(event)
        await rt.tools.wait_pending_auto_collect()
        assert rt.store.all_stickers()[0].origin_scope == A
        assert not rt.store.all_stickers(origin_scope=B)
        rt.library.set_policy(scope_key=A, allow_generation=False)
        assert rt.library.get_policy(B).allow_generation
        rt.library.set_policy(scope_key="123", allow_generation=False)
        assert not rt.library.get_policy(B).allow_generation
        assert rt.library.get_policy(PRIVATE).allow_generation
        await rt.handle.hub.llm.shutdown()

    asyncio.run(run())


def test_running_delete_denied_then_terminal_delete_sticks(visual):
    async def run():
        rt = visual
        started, done = asyncio.Event(), asyncio.Event()

        async def slow(_req):
            started.set()
            await done.wait()
            return ImageGenResult(output_paths=["done.png"])

        rt.handle.register_slot("visual.image_backend", "builtin", slow, is_builtin=True)
        task = asyncio.create_task(rt.generation.submit_job(prompt="slow"))
        await asyncio.wait_for(started.wait(), 2)
        jid = rt.store.list_jobs()["items"][0]["job_id"]
        with pytest.raises(ValueError, match="任务仍在执行"):
            rt.generation.delete_job(jid)
        done.set()
        assert (await task).status == "completed"
        assert rt.generation.delete_job(jid)
        assert rt.generation.get_job(jid) is None and rt.store.list_jobs()["total"] == 0

    asyncio.run(run())


def test_shutdown_and_restart_settle_only_unsubmitted_reservations(visual):
    async def run():
        rt = visual
        hub = rt.handle.hub
        started = asyncio.Event()

        async def slow(_req):
            started.set()
            await asyncio.Event().wait()

        rt.handle.register_slot("visual.image_backend", "builtin", slow, is_builtin=True)
        submitted = await rt.generation.submit_job(prompt="slow", background=True)
        await asyncio.wait_for(started.wait(), 2)
        waiting = await rt.generation.submit_job(prompt="waiting", background=True)
        assert rt.gov_store.count_usage() == 2
        rt.stop()
        await hub.llm.shutdown()
        new = start(rt.data_dir)
        try:
            assert new.gov_store.count_usage() == 1
            assert "结果未知" in new.store.get_job(submitted.job_id).error
            assert "释放" in new.store.get_job(waiting.job_id).error
            assert all(j["status"] == "failed" for j in new.store.list_jobs()["items"])
        finally:
            new.stop()

    asyncio.run(run())


def test_old_jobs_recovered_after_abrupt_shutdown(visual):
    rt = visual
    for status in ("queued", "running", "completed"):
        rt.store.upsert_job(ImageJob(status, "generate", status, "test"))
        rt.limits.record_job(job_id=status)
    rt.store.close()
    rt.handle.dispose()
    rt.handle = None
    new = start(rt.data_dir)
    try:
        assert new.store.get_job("completed").status == "completed"
        assert new.store.get_job("queued").status == new.store.get_job("running").status == "failed"
        assert new.gov_store.count_usage() == 2
    finally:
        new.stop()


def test_single_batch_and_concurrent_capacity_are_net_and_atomic(visual):
    rt = visual
    seed(rt, "public", "public", 10)
    seed(rt, "a", "pending", 5)
    seed(rt, "b", "pending", 5)
    patch = {"scope_mode": "public"}
    with pytest.raises(ValueError, match="容量"):
        asyncio.run(rt.library.batch_operate(["a", "b"], action="update", changes=patch))
    assert len(rt.store.all_stickers(scope_modes=("pending",))) == 2

    async def race():
        return await asyncio.gather(*(rt.library.update_sticker(sid, patch) for sid in ("a", "b")), return_exceptions=True)

    results = asyncio.run(race())
    assert sum(isinstance(r, ValueError) for r in results) == 1
    entry = next(r for r in results if isinstance(r, StickerEntry))
    assert asyncio.run(rt.library.update_sticker(entry.sticker_id, patch)).scope_mode == "public"
    assert sum(s.byte_size for s in rt.store.all_stickers(scope_modes=("public",))) == 15 * 1024**2


@pytest.mark.parametrize("scope,used,added", [("pending", 10, 0), ("pending", 9, 1), ("group", 19, 1), ("group", 0, 4)])
def test_split_reports_new_duplicate_and_failed_and_charges_once(visual, scope, used, added):
    rt = visual
    rt.config.update(audit_required=scope == "pending", split_transparent_default=False)
    for i in range(used):
        seed(rt, str(i), scope)
    event = NS(unified_msg_origin=A, get_sender_id=lambda: "user")
    for attempt in range(2):
        result = asyncio.run(rt.commands.cmd_split(event, "2x2", image_bytes=sheet()))
        assert result["created_count"] == (0 if attempt else added)
        assert result["duplicate_count"] == (added if attempt else 0)
        assert result["failed_count"] == 4 - added
        assert rt.gov_store.count_usage() == int(added > 0)
        assert len(rt.store.all_stickers()) == used + added
