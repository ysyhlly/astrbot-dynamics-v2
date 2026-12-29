"""Only synthetic media and disposable stores. No external calls."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from chat_dynamics.sdk import TurnEvent, reset_hub
from visual_media.models import StickerEntry
from visual_media.runtime import VisualMediaRuntime
from visual_media.services import pending_pool
from visual_media.services.pending_pool import PendingLimitReached
from visual_media.services.sticker_library import StickerLibraryService
from visual_media.store import VisualStore

MB = 1024**2


def png(i=0):
    buf = io.BytesIO()
    im = Image.new("RGB", (16, 16), (i, i, i))
    im.save(buf, format="PNG")
    return buf.getvalue()


def event(*images, group="one", bot=False):
    return TurnEvent(
        umo=f"unit:GroupMessage:{group}",
        group_id=group,
        sender_id="tester",
        sender_name="test",
        persona_id="p",
        is_bot=bot,
        text="",
        metadata={"image_attachments": [{"bytes": data} for data in images]},
    )


def seed(store, n, size, scope="pending"):
    for i in range(n):
        k = f"fake_{scope}_{i}"
        store.upsert_sticker(StickerEntry(k, k, "", scope_mode=scope, byte_size=size if i == 0 else 0))


@asynccontextmanager
async def runtime(path, **config):
    hub = reset_hub()
    opts = dict(
        auto_collect_stickers=True, enable_embedding_search=True, steal_pool_capacity=10, max_pending_disk_mb=16
    )
    rt = VisualMediaRuntime(path, {**opts, **config})
    rt.start()
    hub.llm.embed = AsyncMock(return_value=[[0.1, 0.9]])
    try:
        yield rt, hub
    finally:
        rt.stop()
        await hub.io.shutdown()
        await hub.llm.shutdown()
        reset_hub()


@pytest.mark.parametrize("count,size", [(10, 1), (11, 1), (1, 16 * MB), (1, 17 * MB), (3553, 1761310144)])
def test_automatic_refusal_precedes_load_queue_and_embedding(tmp_path, count, size):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            rows = [(str(i), str(i), "", size if not i else 0) for i in range(count)]
            rt.store.executemany(
                "INSERT INTO stickers(sticker_id,sha256,file_path,scope_mode,byte_size,created_at,updated_at) "
                "VALUES (?,?,?,'pending',?,1,1)",
                rows,
            )
            seed(rt.store, 1, 1, "group")
            load = rt.tools._load_attachment_bytes = AsyncMock()
            calls = hub.llm.submit_background = Mock()
            rt.store.all_stickers = Mock(side_effect=AssertionError("bulk load"))
            incoming = event(png(), png(1))
            before = json.dumps(incoming.metadata, default=str)
            await asyncio.gather(*(rt.tools.on_turn_ingested(incoming) for _ in range(20)))
            await rt.tools.wait_pending_auto_collect()
            assert before == json.dumps(incoming.metadata, default=str)
            assert rt.store.fetchone("SELECT count(*) AS n FROM stickers")["n"] == count + 1
            assert rt.store.get_sticker("fake_group_0")
            assert not hub.io.stats()["queued"] and not rt.tools._bg_collect_events
            calls.assert_not_called()
            load.assert_not_awaited()
            hub.llm.embed.assert_not_awaited()
            rt.store.all_stickers.assert_not_called()
            assert not list(rt.library.stickers_dir.iterdir())

    asyncio.run(run())


def test_open_pool_uses_real_io_and_only_indexes_after_review(tmp_path):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            forbidden = hub.llm.submit_background = Mock(side_effect=AssertionError("model queue"))
            await hub.bus.emit("on_turn_ingested", event(png(8)))
            await rt.tools.wait_pending_auto_collect()
            (row,) = rt.store.all_stickers()
            assert hub.io.stats()["queued"] == 1
            assert row.scope_mode == "pending" and row.origin_scope == "unit:GroupMessage:one"
            assert await asyncio.to_thread(Path(row.file_path).read_bytes) == png(8)
            assert not rt.tools._sticker_visible_in_scope(row, "one")
            assert not await rt.library.search_stickers("general", use_embeddings=False, scope_key="one")
            assert (await rt.library.reindex_embeddings(force=True))["targeted"] == 0
            assert not rt.store.get_embeddings()
            hub.llm.embed.assert_not_awaited()
            forbidden.assert_not_called()
            updated = await rt.library.update_sticker(
                row.sticker_id, {"scope_mode": "group", "description": "accepted"}
            )
            assert rt.tools._sticker_visible_in_scope(updated, "one")
            assert not rt.tools._sticker_visible_in_scope(updated, "two")
            assert row.sticker_id in rt.store.get_embeddings()
            hub.llm.embed.assert_awaited_once()

    asyncio.run(run())


def test_unrelated_review_pool_cannot_evict_official_entries_or_block_manual_use(tmp_path):
    async def run():
        async with runtime(tmp_path, max_disk_mb=16) as (rt, hub):
            seed(rt.store, 1, 300 * MB)
            seed(rt.store, 1, 300 * MB, "reference")
            seed(rt.store, 1, 20000, "public")
            seed(rt.store, 1, 30000, "group")
            rt.store.execute("UPDATE stickers SET is_favorite=1 WHERE scope_mode='public'")
            lib = rt.library
            assert not await lib.pending.available()
            for i, mode in enumerate(("group", "reference", "public", "pending")):
                result, created = await lib.collect_sticker(
                    image_bytes=png(32 + i), scope_mode=mode, allow_visual_dup=True
                )
                assert result.scope_mode == mode and created
            assert len(rt.store.all_stickers()) == 8
            assert rt.store.get_sticker("fake_public_0").is_favorite
            assert rt.store.get_sticker("fake_group_0")
            assert hub.llm.embed.await_count == 3
            promoted, created = await lib.collect_sticker(image_bytes=png(35), scope_mode="public")
            assert not created and promoted.scope_mode == "public"
            assert promoted.sticker_id in rt.store.get_embeddings()
            assert len(rt.store.all_stickers()) == 8

    asyncio.run(run())


def test_explicit_public_retry_promotes_once_and_preserves_bindings(tmp_path):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            lib = rt.library
            seed(rt.store, 9, 1)
            original, _ = await lib.collect_sticker(
                image_bytes=png(42), scope_mode="public", character="alice", tags=["wave"]
            )
            sid = original.sticker_id
            await rt.generation.save_character({"key": "alice", "references": [sid]})
            pending = await lib.update_sticker(sid, {"scope_mode": "pending"})
            hub.llm.embed.reset_mock()
            assert not await lib.pending.available()
            assert not await lib.search_stickers("wave", use_embeddings=False)
            results = await asyncio.gather(*(
                lib.collect_sticker(image_bytes=png(42), scope_mode="public", character="other") for _ in range(8)
            ))
            current = rt.store.get_sticker(sid)
            assert all(not created and entry == current for entry, created in results)
            assert (current.scope_mode, current.origin_scope) == ("public", "")
            assert (current.character, current.tags, current.file_path) == ("alice", ["wave"], pending.file_path)
            assert rt.generation.get_character("alice").references == [sid]
            assert list(lib.stickers_dir.iterdir()) == [Path(pending.file_path)]
            assert await lib.pending.available()
            assert (await lib.search_stickers("wave", use_embeddings=False))[0].sticker.sticker_id == sid
            hub.llm.embed.assert_awaited_once()

    asyncio.run(run())


def test_late_exact_match_rechecks_capacity_and_cleans_staging(tmp_path, monkeypatch):
    async def run():
        async with runtime(tmp_path, max_disk_mb=16) as (rt, hub):
            lib = rt.library
            data = png(43)
            pending, _ = await lib.collect_sticker(image_bytes=data, scope_mode="pending")
            seed(rt.store, 1, 16 * MB - len(data) + 1, "public")
            with pytest.raises(ValueError, match="容量"):
                await lib.collect_sticker(image_bytes=data, scope_mode="public")
            assert rt.store.get_sticker(pending.sticker_id) == pending
            hub.llm.embed.assert_not_awaited()
            rt.store.execute("UPDATE stickers SET byte_size=byte_size-1 WHERE scope_mode='public'")

            # Simulate another writer committing the pending image just after the fast lookup.
            lookup = rt.store.get_sticker_by_sha256

            def miss_once(digest):
                assert digest == pending.sha256
                monkeypatch.setattr(rt.store, "get_sticker_by_sha256", lookup)
                return None

            monkeypatch.setattr(rt.store, "get_sticker_by_sha256", miss_once)
            saved, created = await lib.collect_sticker(image_bytes=data, scope_mode="public", allow_visual_dup=True)
            assert not created and saved.scope_mode == "public" and saved.sticker_id == pending.sticker_id
            assert rt.store.get_sticker(pending.sticker_id) == saved
            assert list(lib.stickers_dir.iterdir()) == [Path(pending.file_path)]
            hub.llm.embed.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("initial", ["pending", "group", "reference", "pick_pending"])
def test_duplicate_does_not_bypass_review_or_change_protected_scopes(tmp_path, initial):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            lib = rt.library
            data = png(44)
            item, _ = await lib.collect_sticker(
                image_bytes=data, scope_mode=initial.removeprefix("pick_"), origin_scope="one"
            )
            if initial == "pick_pending":
                rt.store.execute("UPDATE stickers SET sticker_id='pick_test'")
                item = rt.store.get_sticker("pick_test")
            hub.llm.embed.reset_mock()
            requests = [{}, {"scope_mode": "pending", "automatic_pending": True}, {"scope_mode": "group"}]
            if initial != "pending":
                requests.append({"scope_mode": "public"})
            for fields in requests:
                duplicate, created = await lib.collect_sticker(image_bytes=data, **fields)
                assert not created and duplicate == item
            assert rt.store.all_stickers() == [item]
            hub.llm.embed.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("spare", [0, 1, -1])
def test_exact_byte_boundary_and_oversize_rollback(tmp_path, spare):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            photo = png(61)
            seed(rt.store, 1, 16 * MB - len(photo) - spare)
            await rt.tools.on_turn_ingested(event(photo))
            await rt.tools.wait_pending_auto_collect()
            expected = int(spare >= 0)
            assert len(rt.store.all_stickers()) == 1 + expected
            assert len(list(rt.library.stickers_dir.iterdir())) == expected
            assert await rt.library.pending.available() is (spare != 0)
            hub.llm.embed.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["slots", "disk", "digest", "perceptual"])
def test_sqlite_multi_connection_race(tmp_path, case):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            second = VisualStore(rt.store.db_path)
            second.init()
            try:
                other = StickerLibraryService(second, tmp_path, config_getter=lambda: rt.config)
                if case == "slots":
                    seed(rt.store, 9, 5)
                if case == "disk":
                    seed(rt.store, 1, 16 * MB - 92)

                async def attempt(i):
                    lib = rt.library if i % 2 else other
                    return await lib.collect_sticker(
                        image_bytes=png(i + 2 if case != "digest" else 21),
                        scope_mode="pending",
                        allow_visual_dup=case != "perceptual",
                        automatic_pending=True,
                    )

                result = await asyncio.gather(*(attempt(i) for i in range(16)), return_exceptions=True)
                good = [item for item in result if not isinstance(item, Exception)]
                assert sum(x[1] for x in good) == 1, result
                assert len({x[0].sticker_id for x in good}) == 1
                for item in result:
                    if isinstance(item, Exception):
                        assert case in ("slots", "disk") and isinstance(item, PendingLimitReached)
                assert len(list(rt.library.stickers_dir.iterdir())) == 1
                assert rt.store.fetchone("SELECT count(*) AS n FROM stickers WHERE file_path<>''")["n"] == 1
                assert rt.store.fetchone("SELECT sum(byte_size) AS n FROM stickers")["n"] <= 16 * MB
                hub.llm.embed.assert_not_awaited()
            finally:
                second.close()

    asyncio.run(run())


def test_refusal_expires_and_local_review_or_config_change_reopens_immediately(tmp_path, monkeypatch):
    async def run():
        async with runtime(tmp_path) as (rt, _):
            seed(rt.store, 10, 100)
            pool = rt.library.pending
            now = [0.0]
            monkeypatch.setattr(pending_pool, "time", SimpleNamespace(monotonic=lambda: now[0]))
            assert not await pool.available()
            rt.config["steal_pool_capacity"] = 11
            assert await pool.available()
            rt.config["steal_pool_capacity"] = 10
            assert not await pool.available()
            rt.store.execute("DELETE FROM stickers WHERE sticker_id='fake_pending_0'")
            assert not await pool.available()
            now[0] = 2.01
            assert await pool.available()
            seed(rt.store, 1, 16 * MB)
            assert not await pool.available()
            await rt.library.update_sticker("fake_pending_0", {"scope_mode": "group"})
            assert await pool.available()
            seed(rt.store, 1, 16 * MB)
            assert not await pool.available()
            assert rt.library.delete_sticker("fake_pending_0")
            assert await pool.available()

    asyncio.run(run())


@pytest.mark.parametrize("reject", ["saturated", "error", "blacklist", "bot", "off", "check_timeout"])
def test_refusal_does_not_fall_back_or_leave_waiters(tmp_path, reject):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            if reject == "blacklist":
                rt.config["steal_target_blacklist"] = ["one"]
            if reject == "off":
                rt.update_config({"auto_collect_stickers": False})
            if reject == "check_timeout":

                async def slow():
                    await asyncio.sleep(4)

                rt.library.pending.available = slow
            fake = rt.handle.submit_io = Mock(return_value=False)
            if reject == "error":
                fake.side_effect = RuntimeError("disposed")
            background = hub.llm.submit_background = Mock()
            rt.tools._load_attachment_bytes = AsyncMock()
            t0 = time.monotonic()
            await rt.tools.on_turn_ingested(event(png(), bot=reject == "bot"))
            await rt.tools.wait_pending_auto_collect(timeout=0.5)
            assert time.monotonic() - t0 < 1
            assert fake.call_count == int(reject in ("saturated", "error"))
            assert not rt.tools._bg_collect_events and not rt.tools._bg_collect_tasks
            background.assert_not_called()
            rt.tools._load_attachment_bytes.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("condition", ["disabled", "full", "blocked", "unload", "during_load"])
def test_queued_job_rechecks_conditions(tmp_path, condition):
    async def run():
        async with runtime(tmp_path) as (rt, hub):
            jobs = []
            rt.handle.submit_io = lambda fn, **kw: not jobs.append(fn)

            async def receive(*args, **kw):
                rt.update_config({"auto_collect_stickers": False})
                return png()

            # Test changes *after* successful admission. Keep the real SQLite
            # check for the worker. Admission timeouts have a separate test above.
            probe = rt.library.pending.available
            assert await probe()
            rt.library.pending.available = AsyncMock(return_value=True)
            rt.tools._load_attachment_bytes = AsyncMock(side_effect=receive)
            try:
                await rt.tools.on_turn_ingested(event(png()))
                rt.library.pending.available.assert_awaited_once()
            finally:
                rt.library.pending.available = probe
            assert len(jobs) == 1
            if condition == "disabled":
                rt.update_config({"auto_collect_stickers": False})
            elif condition == "full":
                seed(rt.store, 10, 50)
            elif condition == "blocked":
                rt.config["steal_target_blacklist"] = ["one"]
            elif condition == "unload":
                rt.stop()
            await jobs[0]()
            assert rt.tools._load_attachment_bytes.await_count == int(condition == "during_load")
            await rt.tools.wait_pending_auto_collect()
            assert not list(rt.library.stickers_dir.iterdir())
            hub.llm.embed.assert_not_awaited()
            if condition == "unload":
                assert rt.store._conn is None

    asyncio.run(run())


def test_open_explicit_policy_and_non_review_mode_still_work(tmp_path):
    async def run():
        async with runtime(tmp_path, auto_collect_stickers=False, audit_required=False) as (rt, hub):
            seed(rt.store, 10, 16 * MB)
            rt.library.set_policy(scope_key="one", persona_id="p", auto_collect=True)
            await rt.tools.on_turn_ingested(event(png(1), group="two"))
            assert not rt.tools._bg_collect_events
            await rt.tools.on_turn_ingested(event(png(2)))
            await rt.tools.wait_pending_auto_collect()
            (group,) = rt.store.all_stickers(scope_modes=("group",))
            assert group.origin_scope == "unit:GroupMessage:one" and hub.io.stats()["queued"] == 0
            hub.llm.embed.assert_awaited_once()
            assert not rt.tools._sticker_visible_in_scope(group, "two")

    asyncio.run(run())


def test_closed_store_and_commit_failure_leave_no_files(tmp_path, monkeypatch):
    async def run():
        async with runtime(tmp_path) as (rt, _):
            lib = rt.library
            old = rt.store.upsert_sticker

            def fail(e):
                old(e)
                raise RuntimeError("rollback")

            monkeypatch.setattr(rt.store, "upsert_sticker", fail)
            with pytest.raises(RuntimeError, match="rollback"):
                await lib.collect_sticker(image_bytes=png(), scope_mode="pending", automatic_pending=True)
            assert not list(lib.stickers_dir.iterdir()) and not rt.store.all_stickers()
            rt.stop()
            assert not await lib.pending.available()
            with pytest.raises(RuntimeError, match="closed"):
                await lib.collect_sticker(image_bytes=png(), scope_mode="pending", automatic_pending=True)
            assert not list(lib.stickers_dir.iterdir()) and rt.store._conn is None

    asyncio.run(run())


def test_cancelled_background_insert_cleans_up_and_respects_shutdown(tmp_path, monkeypatch):
    async def run():
        async with runtime(tmp_path) as (rt, _):
            entered, release, done = threading.Event(), threading.Event(), threading.Event()
            commit = rt.library.pending._commit

            def deferred(*args):
                entered.set()
                release.wait(timeout=2)
                try:
                    return commit(*args)
                finally:
                    done.set()

            monkeypatch.setattr(rt.library.pending, "_commit", deferred)
            task = asyncio.create_task(
                rt.library.collect_sticker(image_bytes=png(), scope_mode="pending", automatic_pending=True)
            )
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            rt.stop()
            release.set()
            assert await asyncio.to_thread(done.wait, 2)
            assert rt.store._conn is None and not list(rt.library.stickers_dir.iterdir())

    asyncio.run(run())
