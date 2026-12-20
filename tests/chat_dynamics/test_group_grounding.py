import asyncio
from types import SimpleNamespace

from chat_dynamics.sdk import LLMGateway
from chat_dynamics.services.host_adapter import bind_host_llm_gateway
from chat_dynamics.services.tool_profiles import predict_prefetch_tier, select_context_tier
from dynamics_memory.models import RecallHit
from dynamics_memory.services.recall import HybridRecallService, grounded_hits


def test_live_intent_examples():
    for text, quote, expected in [
        ("我是谁？", "", "standard"), ("你昨天答应我的事呢", "", "standard"),
        ("我上次点的是什么？", "", "standard"), ("哈哈哈", "今天天气不错", "minimal"),
        ("帮我记住这个", "", "full"),
    ]:
        kw = dict(is_private=False, trigger_text=text, reply_text=quote)
        assert select_context_tier(action="reply", state="casual", length="normal", **kw) == expected
        assert predict_prefetch_tier(is_direct=True, **kw) == expected


def test_subject_and_provenance():
    other = dict(sender_id="other", id=1, text="我点了青柠茶")
    mine = dict(sender_id="me", id=2, text="我点了桂花乌龙")
    h = RecallHit(12, "青柠茶", 1, evidence=[other, mine], evidence_ids=[1, 2])
    query = "我点了什么？"
    out = grounded_hits([h], query, "me")
    assert out[0].evidence_ids == [2] and out[0].content == mine["text"]
    assert h.content == "青柠茶"
    assert not grounded_hits([h], query, "third")
    assert not grounded_hits([RecallHit(3, "虚构", 1)], query, "me")
    h.conflicts = [{"review_id": 1}]
    assert not grounded_hits([h], query, "me")


def test_pending_both_sides_and_pagination():
    from contextlib import closing

    from dynamics_memory.models import ReviewItem
    from dynamics_memory.store import UnifiedMemoryStore

    with closing(UnifiedMemoryStore(":memory:")) as store:
        store.init()
        for _ in range(100):
            store.enqueue_review(ReviewItem(umo="g", domain="memory", kind="other",
                                            target_id="1", payload={}, title="test"))
        store.enqueue_review(ReviewItem(umo="g", domain="memory", kind="memory_conflict",
                                        target_id="1", payload={"new_memory_id": 2}, title="old", reason="review"))
        for _ in range(105):
            store.enqueue_review(ReviewItem(umo="g", domain="memory", kind="other",
                                            target_id="1", payload={}, title="test"))
        hits = [RecallHit(i, "测试", 1) for i in (1, 2)]
        asyncio.run(HybridRecallService._attach_evidence_and_conflicts(SimpleNamespace(store=store), "g", hits))
    assert all(h.conflicts[0]["review_id"] == 101 for h in hits)


def test_fallback_reports_actual_provider():
    calls, records = [], []
    class Host:
        config = {"agent": {"config": {"model": {"fallback_provider_ids": ["backup"]}}}}

        async def llm_generate(self, chat_provider_id, **kw):
            calls.append(chat_provider_id)
            if chat_provider_id == "primary":
                raise ConnectionError("offline")
            return SimpleNamespace(completion_text="ok")

    gateway = LLMGateway()
    gateway.set_usage_listener(records.append)
    bind_host_llm_gateway(Host(), gateway, lambda: SimpleNamespace(reply_provider="primary"))
    assert asyncio.run(gateway.chat("test", provider_id="primary")) == "ok"
    assert calls == ["primary", "backup"]
    assert records[-1].provider_id == "backup"



def test_invalid_extraction_shrinks_without_dropping_suffix(tmp_path):
    import json

    from chat_dynamics.sdk import DynamicsHub
    from dynamics_memory.main import DynamicsMemoryPlugin
    from dynamics_memory.models import EvidenceTurn

    hub = DynamicsHub()
    sizes = []

    async def generate(prompt, **kw):
        sizes.append(len(json.loads(prompt)["evidence"]))
        return '{"memories":[' if len(sizes) == 1 else '{"memories":[]}'

    hub.llm.bind_chat(generate)
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False})
    try:
        group = "qq:GroupMessage:123"
        plugin.config["provider_settings_background_llm_provider_id"] = "localhost/gemma-4-12b-it-qat"
        for i in range(14):
            plugin.store.add_evidence(EvidenceTurn(umo=group, sender_id="A", text=f"我计划周日去参加第{i}场音乐会"))
        for _ in range(2):
            asyncio.run(plugin.extraction_service.extract_pending_turns(group, min_turns=12, batch_size=14))
        assert sizes == [7, 3]
        assert len(plugin.store.list_unextracted_evidence(group, limit=20)) == 11
    finally:
        plugin.dispose()
