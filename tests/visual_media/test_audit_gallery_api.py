"""Local regression cases P04–P06. Only synthetic PNGs and a temporary visual store."""

from __future__ import annotations

import asyncio
import base64
import io
import threading
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from chat_dynamics.sdk import ReplyContext, ReplyDraft, reset_hub
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime
from visual_media.services import sticker_library
from visual_media.services.sticker_choices import valid_candidate


def sheet(side=1, seed=0):
    image = Image.new("RGB", (side * 40, side * 40), "white")
    draw = ImageDraw.Draw(image)
    for index in range(side**2):
        row, col = divmod(index, side)
        x, y = col * 40, row * 40
        draw.rectangle((x + 10, y + 10, x + 30, y + 30), fill=(index, seed, 40))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.fixture
def gallery(tmp_path):
    hub = reset_hub()
    runtime = VisualMediaRuntime(tmp_path, config={"image_provider": "mock", "enable_embedding_search": False})
    runtime.start()

    async def post(path="", **body):
        return await hub.panel.dispatch("POST", f"/api/dynamics/visual/stickers{path}", body=body)

    try:
        yield runtime, post
    finally:
        runtime.stop()
        reset_hub()


def test_p04_grid_commit_has_one_receipt_per_input_and_retry_is_idempotent(gallery):
    rt, post = gallery

    async def run():
        preview = await post("/split", image_base64=sheet(9), mode="grid", rows=9, cols=9, transparent=False)
        pieces = preview["items"]
        assert len(pieces) == 81 and not rt.store.all_stickers()
        with pytest.raises(ValueError, match="64"):
            await post("/split/commit", items=pieces)
        assert not rt.store.all_stickers()

        receipts = []
        for batch in (pieces[:64], pieces[64:]):
            result = await post("/split/commit", items=batch, tags=["网格"])
            assert result["saved_count"] == len(result["items"]) == len(batch)
            assert [r["index"] for r in result["receipts"]] == list(range(len(batch)))
            assert [r["sticker_id"] for r in result["receipts"]] == [s["sticker_id"] for s in result["items"]]
            receipts.extend(result["receipts"])
        assert len(receipts) == len(rt.store.all_stickers()) == 81
        assert all(r["ok"] and r["created"] for r in receipts)

        retry = await post("/split/commit", items=pieces[64:])
        assert all(r["ok"] and not r["created"] for r in retry["receipts"])
        assert [r["sticker_id"] for r in retry["receipts"]] == [r["sticker_id"] for r in receipts[64:]]
        assert len(rt.store.all_stickers()) == len(list(rt.library.stickers_dir.iterdir())) == 81

    asyncio.run(run())


def test_p04_bad_piece_does_not_shift_receipts_or_abort_later_saves(gallery):
    rt, post = gallery

    async def run():
        items = [{"preview_base64": sheet()}, None, {}, {"image_base64": "YWJj"}, {"image_base64": sheet(seed=2)}]
        result = await post("/split/commit", items=items)
        assert result["saved_count"] == len(result["items"]) == 2
        assert result["failed_count"] == 3
        assert [(r["index"], r["ok"]) for r in result["receipts"]] == list(enumerate([True, False, False, False, True]))
        assert all(r.get("error") and "sticker_id" not in r for r in result["receipts"][1:4])
        assert len(rt.store.all_stickers()) == 2
        retry = await post("/split/commit", items=[{"image_base64": sheet(seed=1)}])
        assert retry["receipts"][0]["created"] and len(rt.store.all_stickers()) == 3

    asyncio.run(run())


def test_p04_storage_failure_does_not_leave_a_file_or_expose_internals(gallery, monkeypatch):
    rt, post = gallery
    insert = rt.store.upsert_sticker
    first = True

    def fail_once(entry):
        nonlocal first
        if first:
            first = False
            raise OSError("internal path")
        return insert(entry)

    monkeypatch.setattr(rt.store, "upsert_sticker", fail_once)

    async def run():
        items = [{"preview_base64": sheet()}, {"preview_base64": sheet(seed=1)}]
        result = await post("/split/commit", items=items)
        failed, saved = result["receipts"]
        assert not failed["ok"] and "internal path" not in failed["error"]
        assert saved["ok"] and saved["index"] == 1
        assert len(rt.store.all_stickers()) == len(list(rt.library.stickers_dir.iterdir())) == 1
        retry = await post("/split/commit", items=items[:1])
        assert retry["receipts"][0]["ok"]
        assert len(rt.store.all_stickers()) == len(list(rt.library.stickers_dir.iterdir())) == 2

    asyncio.run(run())


def test_p04_retry_overlaps_first_commit_and_leaves_one_file(gallery, monkeypatch):
    rt, post = gallery
    ready = threading.Barrier(2, timeout=5)
    inspect = sticker_library.inspect_image_bytes

    def paired_inspect(data):
        # Both attempts are past the initial SHA lookup before either can write.
        ready.wait()
        return inspect(data)

    monkeypatch.setattr(sticker_library, "inspect_image_bytes", paired_inspect)

    async def run():
        items = [{"preview_base64": sheet()}]
        first, retry = await asyncio.gather(*(post("/split/commit", items=items) for _ in range(2)))
        assert len(rt.store.all_stickers()) == len(list(rt.library.stickers_dir.iterdir())) == 1
        receipts = [first["receipts"][0], retry["receipts"][0]]
        assert all(r["ok"] for r in receipts)
        assert {r["created"] for r in receipts} == {True, False}
        assert receipts[0]["sticker_id"] == receipts[1]["sticker_id"]

    asyncio.run(run())


GROUP_A = "bot:GroupMessage:101"
GROUP_B = "bot:GroupMessage:202"


def test_p05_batch_inherits_target_and_edit_reassigns_without_broadening_visibility(gallery):
    rt, post = gallery

    async def run():
        result = await post(
            "/batch_upload", scope_mode="group", origin_scope=f" {GROUP_A} ", allow_visual_dup=True,
            items=[
                {"image_base64": sheet(), "description": "出发"},
                {"image_base64": sheet(seed=1), "origin_scope": GROUP_B},
                {"image_base64": sheet(seed=2), "origin_scope": ""},
            ],
        )
        assert (result["created_count"], result["failed_count"]) == (2, 1)
        first, second, failed = result["items"]
        assert first["sticker"]["origin_scope"] == GROUP_A
        assert second["sticker"]["origin_scope"] == GROUP_B
        assert "目标群" in failed["error"]
        sid = first["sticker"]["sticker_id"]
        entry = rt.store.get_sticker(sid)
        assert valid_candidate(entry, "101", "") and valid_candidate(entry, "bot:GroupMessage:777_101", "")
        for other in (GROUP_B, "bot:FriendMessage:101", "else:GroupMessage:101", ""):
            assert not valid_candidate(entry, other, "")
            assert not rt.tools._sticker_visible_in_scope(entry, other)
        assert (await post("/search", query="出发", scope_key=GROUP_A))["count"] == 1
        assert (await post("/search", query="出发", scope_key=GROUP_B))["count"] == 0
        await post("/update", sticker_id=sid, scope_mode="group", origin_scope=GROUP_B)
        assert (await post("/search", query="出发", scope_key=GROUP_A))["count"] == 0
        assert (await post("/search", query="出发", scope_key=GROUP_B))["count"] == 1
        updated = await post("/update", sticker_id=sid, is_favorite=True)
        assert updated["sticker"]["origin_scope"] == GROUP_B
        public = await post("/update", sticker_id=sid, scope_mode="public")
        assert public["sticker"]["origin_scope"] == ""
        updated = await post("/update", sticker_id=sid, scope_mode="group", origin_scope="group:101")
        assert updated["sticker"]["origin_scope"] == "group:101"
        assert valid_candidate(rt.store.get_sticker(sid), GROUP_A, "")
        assert not valid_candidate(rt.store.get_sticker(sid), GROUP_B, "")

    asyncio.run(run())


def test_p05_gallery_to_candidate_and_draft_rechecks_current_assignment(gallery):
    rt, post = gallery

    async def offer(umo, group):
        ctx = ReplyContext(
            umo, group, "anan", "奶茶买到了", "speaker",
            extra={"context_tier": "minimal", "decision": {"action": "reply", "state": "casual"}},
        )
        await rt.tools.before_reply_context(ctx)
        return list(ctx.extra.get("visual_sticker_candidates", {}))

    async def run():
        result = await post(
            "/batch_upload", scope_mode="group", origin_scope=GROUP_A, tags=["奶茶"],
            items=[{"image_base64": sheet(), "description": "举杯喝奶茶"}],
        )
        sid = result["items"][0]["sticker"]["sticker_id"]
        assert await offer(GROUP_A, "101") == [sid]
        assert not await offer(GROUP_B, "202")
        assert not await offer("other:GroupMessage:101", "101")
        await post("/update", sticker_id=sid, origin_scope=GROUP_B)
        assert not await offer(GROUP_A, "101")
        assert await offer(GROUP_B, "202") == [sid]
        for scope, group in ((GROUP_A, "101"), (GROUP_B, "202")):
            draft = ReplyDraft(scope, group, "anan", f"[MEME:{sid}]", metadata={"visual_sticker_ids": (sid,)})
            result = await rt.tools.after_reply_draft(draft)
            assert [a["sticker_id"] for a in result.attachments] == ([sid] if scope == GROUP_B else [])
            assert not rt.store.recent_receipts(group, since_ts=0)

    asyncio.run(run())


@pytest.mark.parametrize("origin", ["", "  ", "*", "global", "group:", "bot:FriendMessage:101",
                                    "bot:GroupMessage:*", "bot:GroupMessage:", ":GroupMessage:101",
                                    "a:b:c:d", "x" * 129, ["101"]])
def test_p05_missing_or_non_group_target_fails_before_writing(gallery, origin):
    rt, post = gallery

    async def run():
        fields = {"scope_mode": "group", "origin_scope": origin}
        with pytest.raises(ValueError, match="目标群"):
            await post(image_base64=sheet(), **fields)
        failed = await post("/batch_upload", items=[{"image_base64": sheet()}], **fields)
        assert failed["failed_count"] == 1 and "目标群" in failed["items"][0]["error"]
        assert not rt.store.all_stickers() and not list(rt.library.stickers_dir.iterdir())

        old = (await post(image_base64=sheet(), description="保留"))["sticker"]
        with pytest.raises(ValueError, match="目标群"):
            await post("/update", sticker_id=old["sticker_id"], description="不生效", **fields)
        assert rt.store.get_sticker(old["sticker_id"]).to_dict() == old

    asyncio.run(run())


def test_p05_repairs_legacy_unbound_rows_only_with_a_valid_target(gallery):
    rt, post = gallery
    rt.store.upsert_sticker(StickerEntry("legacy", "old", "", scope_mode="group"))
    rt.store.upsert_sticker(StickerEntry("pending", "pending", "", scope_mode="pending"))

    async def run():
        for sid in ("legacy", "pending"):
            with pytest.raises(ValueError, match="目标群"):
                await post("/update", sticker_id=sid, scope_mode="group")
        assert rt.store.get_sticker("pending").scope_mode == "pending"
        updated = await post("/update", sticker_id="legacy", scope_mode="group", origin_scope=101)
        assert updated["sticker"]["origin_scope"] == "101"
        with pytest.raises(ValueError, match="目标群"):
            await post(
                "/batch", action="update", sticker_ids=["legacy", "pending"], scope_mode="group", category="happy",
            )
        assert rt.store.get_sticker("legacy").category == "general"
        with pytest.raises(ValueError, match="可见范围"):
            await post("/update", sticker_id="legacy", scope_mode="invalid")
        assert rt.store.get_sticker("legacy").scope_mode == "group"

    asyncio.run(run())


def test_panel_upload_defaults_and_retries_do_not_approve_pending_images(gallery):
    rt, post = gallery

    async def run():
        image = sheet()
        original = (await post(image_base64=image, scope_mode="pending", origin_scope=GROUP_A))["sticker"]
        with pytest.raises(ValueError, match="可见范围"):
            await post(image_base64=image)
        batch = await post("/batch_upload", items=[{"image_base64": image}], scope_mode="public")
        assert batch["failed_count"] == 1
        assert rt.store.get_sticker(original["sticker_id"]).to_dict() == original
        reviewed = await post("/update", sticker_id=original["sticker_id"], scope_mode="public")
        assert reviewed["sticker"]["scope_mode"] == "public"

    asyncio.run(run())


def test_p05_other_panel_paths_and_pending_review(gallery):
    rt, post = gallery

    async def run():
        with pytest.raises(ValueError, match="目标群"):
            await post(image_base64=sheet(), scope_mode="group")
        with pytest.raises(ValueError, match="目标群"):
            await post("/split", image_base64=sheet(), rows=1, cols=1, save_to_library=True, scope_mode="group")
        pending = (await post(image_base64=sheet(), scope_mode="pending", origin_scope=GROUP_A))["sticker"]
        sid = pending["sticker_id"]
        assert not valid_candidate(rt.store.get_sticker(sid), GROUP_A, "")
        approved = await post("/update", sticker_id=sid, scope_mode="group")
        assert approved["sticker"]["origin_scope"] == GROUP_A
        assert valid_candidate(rt.store.get_sticker(sid), GROUP_A, "")
        public = (await post(image_base64=sheet(seed=5), allow_visual_dup=True))["sticker"]
        with pytest.raises(ValueError, match="目标群"):
            await post("/update", sticker_id=public["sticker_id"], scope_mode="group")
        await post("/batch", action="update", sticker_ids=[public["sticker_id"]], scope_mode="group", origin_scope=GROUP_B)
        assert valid_candidate(rt.store.get_sticker(public["sticker_id"]), GROUP_B, "")
        result = await post("/split/commit", items=[{"preview_base64": sheet(seed=7)}], scope_mode="group", origin_scope=GROUP_A)
        assert result["items"][0]["origin_scope"] == GROUP_A
        saved = await post(
            "/split", image_base64=sheet(seed=8), rows=1, cols=1, save_to_library=True,
            scope_mode="group", origin_scope=GROUP_B,
        )
        assert rt.store.get_sticker(saved["items"][0]["sticker_id"]).origin_scope == GROUP_B

    asyncio.run(run())


@pytest.mark.parametrize("initial", [
    {"scope_mode": "public"},
    {"scope_mode": "pending", "origin_scope": GROUP_A},
    {"scope_mode": "group", "origin_scope": GROUP_B},
    {"scope_mode": "group", "origin_scope": "101"},
    {"scope_mode": "group", "origin_scope": "other:GroupMessage:101"},
])
def test_p05_duplicate_is_not_success_for_a_different_target_or_reassigned(gallery, initial):
    rt, post = gallery

    async def run():
        image = sheet()
        original = (await post(image_base64=image, **initial))["sticker"]
        target = {"scope_mode": "group", "origin_scope": GROUP_A}
        result = await post("/batch_upload", items=[{"image_base64": image}], **target)
        assert result["failed_count"] == 1 and result["uploaded_count"] == 0
        assert "目标群" in result["items"][0]["error"]
        assert rt.store.get_sticker(original["sticker_id"]).to_dict() == original
        success = await post(image_base64=sheet(seed=9), allow_visual_dup=True, **target)
        retry = await post(image_base64=sheet(seed=9), **target)
        assert not retry["created"] and retry["sticker"] == success["sticker"]
        assert len(rt.store.all_stickers()) == 2

    asyncio.run(run())


def test_p06_filter_before_cap_and_page_all_hits_without_leaking_other_scopes(gallery):
    rt, post = gallery
    for i in range(51):
        rt.store.upsert_sticker(StickerEntry(
            str(i), str(i), "", description="signal", category="other" if i == 50 else "happy" if i < 30 else "sad",
            updated_at=100 - i,
        ))
    for mode in ("reference", "pending", "group"):
        rt.store.upsert_sticker(StickerEntry(
            mode, mode, "", category="other", description="signal", scope_mode=mode, origin_scope=GROUP_B,
        ))

    async def search(**kwargs):
        return await post("/search", query="signal", **kwargs)

    async def run():
        capped = await search(limit=72)
        assert capped["total"] == 51 and capped["limit"] == capped["count"] == 50
        assert "50" not in {item["sticker_id"] for item in capped["items"]}
        target = await search(category="other", scope_key=GROUP_A)
        assert target["count"] == target["total"] == 1 and target["items"][0]["sticker_id"] == "50"
        assert (await search(category="other", scope_key=GROUP_B))["total"] == 2
        first = await search(category="happy", limit=24, offset=0)
        last = await search(category="happy", limit=24, offset=24)
        assert first["total"] == last["total"] == 30 and (first["count"], last["count"]) == (24, 6)
        assert last["offset"] == 24
        assert [s["sticker_id"] for s in first["items"] + last["items"]] == list(map(str, range(30)))
        empty = await search(category="happy", limit=24, offset=48)
        assert empty["total"] == 30 and empty["items"] == []
        assert (await search(favorite=True))["total"] == 0
        await post("/update", sticker_id="50", is_favorite=True)
        assert (await search(category="other", favorite=True))["total"] == 1
        assert (await search(category="happy", favorite=True))["total"] == 0
        assert (await search(category="happy", favorite="false", offset=-4))["offset"] == 0
        assert len(await rt.library.search_stickers("signal", limit=72)) == 50

    asyncio.run(run())


def test_p06_semantic_only_favorite_below_first_fifty_still_matches(gallery):
    rt, post = gallery
    for i in range(51):
        rt.store.upsert_sticker(StickerEntry(str(i), str(i), "", category="happy", is_favorite=i == 50))
        rt.store.save_embedding(str(i), [0.1, 1.0] if i == 50 else [1.0, 0.0])
    rt.library.enable_embeddings = True
    rt.library.llm.embed = AsyncMock(return_value=[[1.0, 0.0]])

    async def run():
        query = {"query": "absent", "category": "happy"}
        capped = await post("/search", limit=50, **query)
        assert all(item["sticker_id"] != "50" for item in capped["items"])
        filtered = await post("/search", favorite=True, **query)
        assert filtered["total"] == 1 and filtered["items"][0]["sticker_id"] == "50"
        assert filtered["items"][0]["embedding_score"] > 0
        assert (await post("/search", favorite=True, use_embeddings=False, **query))["total"] == 0
        assert rt.library.llm.embed.await_count == 2

    asyncio.run(run())
