"""V12 and V14. No host transports, only the real Core turn registry and a recording sender."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_rhythm_pacing_and_batch import _make_scheduler

from chat_dynamics.sdk import reset_hub
from chat_dynamics.services.tuning_sync import unique_attachments
from visual_media.main import VisualMediaPlugin
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime

ROOM = "qq:FriendMessage:123"


def plugin_for(directory):
    plugin = VisualMediaPlugin.__new__(VisualMediaPlugin)
    plugin.context = SimpleNamespace(send_message=AsyncMock())
    plugin.runtime = VisualMediaRuntime(directory, {"image_provider": "mock", "enable_embedding_search": False,
                                                    "auto_collect_stickers": False})
    plugin.runtime.start()
    return plugin


def event_for(umo=ROOM):
    return SimpleNamespace(unified_msg_origin=umo, get_sender_id=lambda: "123",
                           image_result=lambda path: ("image", path), send=AsyncMock())


@pytest.mark.parametrize("occupied,expected", [
    (5, ["staged", "stage_rejected"]), (6, ["stage_rejected"]), (4, ["staged", "staged"]),
])
def test_partial_or_full_capacity_never_grants_direct_delivery(tmp_path, occupied, expected):
    hub = reset_hub()
    event = event_for()
    plugin = plugin_for(tmp_path)
    try:
        paths = []
        for index in range(len(expected)):
            file = tmp_path / f"out-{index}.png"
            file.write_bytes(b"test")
            paths.append(str(file))
        job = {"ok": True, "job": {"job_id": "job", "status": "completed", "output_paths": paths}}
        with hub.open_turn_staging(ROOM, {}) as staging:
            for i in range(occupied):
                assert staging.add_attachment({"type": "image", "file_path": f"prior-{i}"})
            result = asyncio.run(plugin._deliver_tool_job(event, job))
            assert [att["file_path"] for att in staging.attachments[occupied:]] == paths[:expected.count("staged")]
            assert len(staging.attachments) == 6
            assert result["delivery_results"] == [{"index": i, "status": s} for i, s in enumerate(expected)]
            assert result["staged_count"] == expected.count("staged")
            assert result["ok"] and result["delivered"] is (occupied == 4)
            assert ("delivery_error" in result) is (occupied != 4)
            assert (result.get("delivery_mode") == "staged_core_pacer") is (occupied == 4)
            assert str(tmp_path) not in str(result)
            assert result["job"]["status"] == "completed"
            assert result["job"]["output_count"] == len(paths)
            plugin.runtime.store.upsert_sticker(StickerEntry("cat", "cat", paths[0]))
            rejected = asyncio.run(plugin.visual_send_sticker(event, "cat"))
            assert not rejected["delivered"] and rejected["delivery_error"] == "delivery_failed"
            assert rejected["delivery_results"][0]["status"] == "stage_rejected"
            event.send.assert_not_called()
            plugin.context.send_message.assert_not_called()
        direct = asyncio.run(plugin._deliver_tool_job(event, job))
        assert direct["ok"] and direct["delivered"] and "delivery_mode" not in direct
        assert [r["status"] for r in direct["delivery_results"]] == ["sent"] * len(paths)
        assert event.send.await_count == len(paths)
    finally:
        plugin.runtime.stop()
        reset_hub()


def test_explicit_direct_rejection_is_not_reported_as_delivered(tmp_path):
    reset_hub()
    event = event_for()
    event.send.return_value = False
    plugin = plugin_for(tmp_path)
    try:
        result = asyncio.run(plugin.visual_generate_image(event, "test"))
        assert result["ok"] and not result["delivered"]
        assert result["delivery_results"] == [{"index": 0, "status": "send_failed"}]
        assert result["delivery_error"] == "delivery_failed"
        plugin.context.send_message.assert_not_called()
    finally:
        plugin.runtime.stop()
        reset_hub()


def test_each_path_reported_even_if_missing_or_over_tool_limit(tmp_path):
    hub = reset_hub()
    event = event_for()
    plugin = plugin_for(tmp_path)
    try:
        paths = []
        for i in range(6):
            file = tmp_path / f"out-{i}.png"
            if i != 1:
                file.write_bytes(b"placeholder")
            paths.append(str(file))
        with hub.open_turn_staging(ROOM, {}) as staging:
            result = asyncio.run(plugin._deliver_tool_job(event, {"ok": True, "job": {"output_paths": paths}}))
            assert [r["status"] for r in result["delivery_results"]] == [
                "staged", "missing_file", "staged", "staged", "staged", "tool_limit",
            ]
            assert len(staging.attachments) == 4 and not result["delivered"]
            event.send.assert_not_called()
    finally:
        plugin.runtime.stop()
        reset_hub()


@pytest.mark.parametrize("repeat_in_late_hook", [False, True])
def test_private_tool_and_draft_send_once(tmp_path, repeat_in_late_hook):
    async def run():
        sent, observed, in_hook = [], [], []
        event = event_for()

        async def generate(ctx, decision):
            result = await plugin.visual_send_sticker(event, "cat")
            assert result["delivery_mode"] == "staged_core_pacer"
            return "哈哈 [MEME:cat]"

        def observe(draft):
            in_hook.append([a["sticker_id"] for a in draft.attachments])
            if repeat_in_late_hook:
                draft.attachments.append({**draft.attachments[0], "description": "different metadata"})
            return draft

        async def committed(draft):
            # Synchronous hooks receive a private draft which is frozen on
            # success. Capture the actual committed draft after that boundary.
            assert len(draft.attachments) == (2 if repeat_in_late_hook else 1)
            observed.append(draft)
            return draft

        async def record(umo, group_id, text, metadata):
            sent.append((text, metadata.get("attachments", [])))
            return {"message_id": str(len(sent))}

        _, scheduler, store = _make_scheduler(tmp_path, reply_generator=generate)
        plugin = plugin_for(tmp_path / "visual")
        try:
            file = tmp_path / "cat.png"
            file.write_bytes(b"test")
            plugin.runtime.store.upsert_sticker(StickerEntry("cat", "cat", str(file), description="开心"))
            scheduler.handle.use("after_reply_draft", observe, priority=90)
            scheduler.handle.use("after_reply_draft", committed, priority=91)
            scheduler._segment_sender = record
            await scheduler.ingest_message(
                umo=ROOM, group_id="", user_id="123", sender_name="乙", is_private=True,
                text="给我发个开心的表情，哈哈", msg_id="m1", bot_id="bot", persona_id="anan", immediate=True,
            )
            assert in_hook == [["cat"]]
            assert len(observed) == 1 and "visual_sticker_ids" not in observed[0].metadata
            assert observed[0].text == "哈哈"
            assert [a["sticker_id"] for a in observed[0].attachments] == ["cat"]
            assert [a["sticker_id"] for _, items in sent for a in items] == ["cat"]
            event.send.assert_not_called()
        finally:
            await scheduler.close()
            store.close()
            plugin.runtime.stop()
            reset_hub()

    asyncio.run(run())


def test_distinct_payloads_in_one_turn_are_not_lost():
    one = {"type": "image", "file_path": "a.png", "job_id": "same"}
    others = [{"type": "image", "file_path": "b.png", "job_id": "same"},
              {"type": "sticker", "file_path": "a.png", "sticker_id": "cat"},
              {"type": "image", "base64": "X"}, {"type": "image", "base64": "Y"}]
    assert unique_attachments([one, *others, {**one, "url": "redundant", "description": "again"}]) == [one, *others]
