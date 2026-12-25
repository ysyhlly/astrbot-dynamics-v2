"""R02. Runtime provider loss, cache admission, durable provenance and safe fallback."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import DynamicsHub, LLMGateway
from chat_dynamics.services.host_gateway_binding import bind_host_llm_gateway
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import MemoryRecord
from dynamics_memory.services import index_text
from dynamics_memory.services.vector_cache import MemoryVectorCache
from dynamics_memory.store import UnifiedMemoryStore


class Host:
    def __init__(self):
        self.calls = []
        self.models = {name: self.provider(name) for name in ("A", "B")}
        self.default = "B"

    def provider(self, pid):
        async def embed(texts):
            self.calls.append((pid, texts))
            return [[1., 0.] if pid == "A" else [0., 1.] for _ in texts]

        return NS(provider_config={"id": pid, "model": "same", "version": "v1"},
                  get_embeddings=embed)

    def get_all_embedding_providers(self):
        return [self.models[self.default]]

    def get_provider_by_id(self, pid):
        return self.models.get(pid)

    def bind(self, gateway):
        bind_host_llm_gateway(self, gateway, lambda: NS(reply_provider=""))


@pytest.mark.parametrize("failure", ["missing", "disabled", "mismatch", "raises", "no_lookup"])
def test_explicit_unavailable_never_reads_an_old_hit_or_calls_default(failure):
    host, gw = Host(), LLMGateway()
    host.bind(gw)

    async def run():
        assert await gw.embed(["sample"], provider_id="A") == [[1., 0.]]
        a = host.models.pop("A")
        getter = host.get_provider_by_id
        if failure == "disabled":
            host.models["A"] = a
            a.provider_config["enable"] = False
        elif failure == "mismatch":
            host.models["A"] = host.models["B"]
        elif failure == "raises":
            def missing(pid):
                raise KeyError(pid)
            host.get_provider_by_id = missing
        elif failure == "no_lookup":
            host.get_provider_by_id = None
        for text in ("sample", "new"):
            with pytest.raises(RuntimeError, match="unavailable"):
                await gw.embed([text], provider_id="A")
        assert host.calls == [("A", ["sample"])]
        assert gw.stats()["embed_cache_size"] == 0
        host.get_provider_by_id = getter
        host.models["A"] = a
        a.provider_config["enable"] = True
        assert await gw.embed(["sample"], provider_id="A") == [[1., 0.]]
        assert await gw.embed(["sample"], provider_id="A") == [[1., 0.]]
        assert await gw.embed(["sample"]) == [[0., 1.]]
        assert [pid for pid, _ in host.calls] == ["A", "A", "B"]
        host.default = "A"
        assert await gw.embed(["sample"]) == [[1., 0.]]

    asyncio.run(run())


def test_replaced_provider_during_admission_and_inflight_cannot_populate_cache():
    host, gw = Host(), LLMGateway(concurrency_limit=1)
    host.bind(gw)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def pending(texts):
            entered.set()
            await release.wait()
            return [[0., 1.]]

        host.models["A"].get_embeddings = pending
        leader = asyncio.create_task(gw.embed(["one"], provider_id="A"))
        await asyncio.wait_for(entered.wait(), 1)
        queued = asyncio.create_task(gw.embed(["two"], provider_id="A"))
        await asyncio.sleep(0)
        host.models["A"] = host.provider("A")
        release.set()
        for task in (leader, queued):
            with pytest.raises(RuntimeError, match="changed"):
                await task
        assert not host.calls and gw.stats()["embed_cache_size"] == 0
        assert await gw.embed(["one"], provider_id="A") == [[1., 0.]]

    asyncio.run(run())


@pytest.mark.parametrize("fallback", [True, False])
def test_store_keeps_spaces_separate_across_restarts_and_same_dimension_revisions(tmp_path, fallback):
    path = tmp_path / "memory.db"
    store = UnifiedMemoryStore(path)
    store.init()
    host, gw = Host(), LLMGateway()
    host.bind(gw)
    cache = MemoryVectorCache(force_fallback=fallback)
    room = "qa:GroupMessage:1"
    original = store.add_memory(MemoryRecord(umo=room, content="legacy"), embedding=[1., 0.])
    before = store.fetch_memory_vector_rows(room)

    async def run():
        va = (await gw.embed(["same"], provider_id="A"))[0]
        vb = (await gw.embed(["same"], provider_id="B"))[0]
        host.models["A"].provider_config["version"] = "v2"
        revised = (await gw.embed(["same"], provider_id="A"))[0]
        assert len(host.calls) == 3
        assert va == revised and va.space != revised.space
        return va, vb, revised

    try:
        vectors = asyncio.run(run())
        for index, vec in enumerate(vectors):
            store.add_memory(MemoryRecord(umo=room, content=str(index)), embedding=vec)
        store.close()
        store.init()
        for index, vec in enumerate(vectors):
            result = cache.search(store, room, vec)
            assert [rec.content for rec, _ in result] == [str(index)]
            raw = store.fetchone("SELECT embedding_space FROM memories WHERE id=?", [result[0][0].id])
            assert json.loads(raw["embedding_space"]) == list(vec.space)
            assert vec.space[1] == "same" and vec.space[3] == 2
        assert before[0] in store.fetch_memory_vector_rows(room)
        assert store.fetchone("SELECT embedding_space FROM memories WHERE id=?", [original.id])["embedding_space"] is None
        store.update_memory(original.id, embedding=vectors[1])
        assert len(cache.search(store, room, vectors[1])) == 2
        store.update_memory(original.id, clear_embedding=True)
        assert len(cache.search(store, room, vectors[1])) == 1
        assert store.fetchone("SELECT embedding_space FROM memories WHERE id=?", [original.id])["embedding_space"] is None
    finally:
        store.close()


def test_bm25_remains_available_and_original_index_resumes(tmp_path, caplog):
    host, hub = Host(), DynamicsHub()
    host.bind(hub.llm)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    recall = plugin.recall_service
    recall.config.update(embedding_provider_id="A", enable_vectors=True)
    room = "qa:GroupMessage:9"

    async def run():
        vec = (await hub.llm.embed(["match"], provider_id="A"))[0]
        plugin.store.add_memory(MemoryRecord(umo=room, content="match"), embedding=vec, indexed_tokens=index_text("match"))
        before = plugin.store.fetch_memory_vector_rows(room)
        a = host.models.pop("A")
        hits = await recall.builtin_retrieve(room, "match")
        assert hits and hits[0].bm25_score is not None and not hits[0].vector_score
        assert "BM25-only" in caplog.text and "unavailable" in caplog.text
        assert plugin.store.fetch_memory_vector_rows(room) == before
        assert hub.llm.stats()["embed_cache_size"] == 0
        host.models["A"] = a
        hits = await recall.builtin_retrieve(room, "match")
        assert hits[0].vector_score > 0.9
        assert host.calls == [("A", ["match"]), ("A", ["match"])]

    try:
        asyncio.run(run())
    finally:
        plugin.dispose()


def test_legacy_upgrade_preserves_untagged_vectors_and_fts(tmp_path):
    path = tmp_path / "memory.db"
    store = UnifiedMemoryStore(path)
    store.init()
    room = "qa:GroupMessage:1"
    store.add_memory(MemoryRecord(umo=room, content="legacy"), indexed_tokens="legacy", embedding=[1., 0.])
    before = store.fetch_memory_vector_rows(room)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE memories DROP COLUMN embedding_space")
    db.close()
    try:
        store.init()
        assert store.fetch_memory_vector_rows(room) == before
        assert store.search_memories_fts(room, "legacy")
        assert store.fetchone("SELECT embedding_space FROM memories")["embedding_space"] is None
        host, gw = Host(), LLMGateway()
        host.bind(gw)
        query = asyncio.run(gw.embed(["new"], provider_id="B"))[0]
        assert not MemoryVectorCache().search(store, room, query)
    finally:
        store.close()


def test_loss_cannot_evict_other_providers_or_revive_a_changed_instance():
    host, gw = Host(), LLMGateway()
    host.bind(gw)

    async def run():
        await gw.embed(["x"], provider_id="B")
        await gw.embed(["x"], provider_id="A")
        a = host.models.pop("A")
        with pytest.raises(RuntimeError):
            await gw.embed(["x"], provider_id="A")
        assert gw.stats()["embed_cache_size"] == 1
        await gw.embed(["x"], provider_id="B")
        host.models["A"] = a
        await gw.embed(["x"], provider_id="A")
        a.provider_config["dimensions"] = 5
        with pytest.raises(RuntimeError, match="dimensions"):
            await gw.embed(["x"], provider_id="A")
        assert gw.stats()["embed_cache_size"] == 1
        assert [pid for pid, _ in host.calls] == ["B", "A", "A", "A"]

    asyncio.run(run())
