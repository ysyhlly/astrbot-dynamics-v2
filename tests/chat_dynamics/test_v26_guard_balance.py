"""Regression tests ensuring v2.6 security guards do not over-block normal chats."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS

import pytest
from test_autonomy_live_regressions import Scene
from test_external_memory import FACT as EXT_FACT
from test_external_memory import setup_turn as setup_external_turn
from test_host_search import Context as SearchHost
from test_host_search import Tools as SearchTools
from test_host_search import ctx as search_ctx

from chat_dynamics.sdk import DynamicsHub, ReplyContext, TurnEvent
from chat_dynamics.services import (
    astra_vision,
    autonomy_feedback,
    external_memory,
    host_search,
    image_intent,
    media_intake,
)
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn, LearningTrait
from dynamics_memory.services import continuation
from dynamics_memory.services.impression_sources import RefreshInputs
from dynamics_memory.services.shared_exchange import lookup as shared_lookup


@pytest.mark.parametrize("query", [
    "群里上次聊过什么？",
    "帮我查一下记忆里上次野餐的事",
    "我们群之前说过啥来着",
])
def test_external_memory_allows_ordinary_group_memory_questions(query):
    plugin, ctx, search = setup_external_turn()
    ctx.trigger_text = query
    ctx.extra.update(image_attachments=[{"file_path": "a.png"}], followup_cue_id=5)
    assert EXT_FACT in asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_awaited_once()


def test_external_memory_still_respects_explicit_stay_local():
    plugin, ctx, search = setup_external_turn()
    ctx.trigger_text = "只在本机回忆一下，不上云"
    assert not asyncio.run(external_memory.recall(plugin, ctx))
    search.assert_not_awaited()


@pytest.mark.parametrize("text", [
    "帮我查一下 GPT-5 的 token 价格",
    "联网搜一下怎么重置 Windows 密码",
    "搜一下 Steam 密码找回步骤",
    "查一下去日本办护照要多久",
    "查一下微信转账限额是多少",
    "帮我搜一下不用联网的单机游戏推荐",
    "搜一下 100000000 等于多少亿",
    "查一下苹果最新的隐私政策",
])
def test_host_search_allows_public_everyday_questions(text):
    host = SearchHost()
    row = search_ctx(text, followup_cue_id=9)
    assert host_search.enabled(host, row)


def test_private_search_allows_natural_keyword_extraction_but_blocks_history_leak(monkeypatch):
    import sys

    calls = []

    async def fake_search(wrapper, **kwargs):
        calls.append(kwargs)
        return "结果"

    def apply(req, settings, event):
        req.func_tool = SearchTools([NS(name="web_search_tavily", active=True, call=fake_search)])

    monkeypatch.setitem(
        sys.modules,
        "astrbot.core.astr_agent_runtime.main_agent.web_search",
        NS(apply_web_search=apply),
    )
    host = SearchHost()
    row = search_ctx("帮我搜一下崩铁最新版本的卡池", private=True, _tool_profile="search")
    row.history.append({"text": "我昨天去了街角的蓝山咖啡店"})
    tools, allowed = asyncio.run(host_search.attach(host, row, None, False))
    assert allowed
    wrapper = NS(context=NS(context=host, event=row.extra["event"]))
    # Natural reformulation dropping particle '的' / '版本' must succeed.
    assert asyncio.run(tools.tools[0].call(wrapper, query="崩铁 最新卡池")) == "结果"
    # Terms lifted from prior private history must still be blocked.
    assert "未执行" in asyncio.run(tools.tools[0].call(wrapper, query="蓝山咖啡店"))
    assert "未执行" in asyncio.run(tools.tools[0].call(wrapper, query="崩铁 蓝山咖啡店"))
    assert calls == [{"query": "崩铁 最新卡池"}]


@pytest.mark.parametrize("text", [
    "我用本地部署的，帮我看下报错截图",
    "这个单机不用联网也能玩，图里这关怎么过",
    "文件不能上传了，帮我看下这个报错图",
    "帮我看看这个 App 隐私设置截图里哪项该关",
])
def test_astra_keep_local_and_sensitive_image_do_not_false_positive(text):
    assert not astra_vision.keep_local(text)
    assert not image_intent.sensitive_image(text)


def test_astra_binding_accepts_valid_proxy_and_rejects_invalid_proxy():
    base = "https://vision.example.invalid/v1"
    prov = NS(
        provider_config=dict(
            id="p", type="openai_responses", model="gpt-6.3-astra", enable=True,
            api_base=base, provider_source_id="src", modalities=["text", "image"],
            proxy="http://127.0.0.1:7890",
        ),
        client=NS(base_url=base + "/"),
        chosen_api_key="test",
    )
    bound = astra_vision.binding(prov, "p")
    assert bound.proxy == "http://127.0.0.1:7890"
    prov.provider_config["proxy"] = "invalid"
    with pytest.raises(ValueError):
        astra_vision.binding(prov, "p")


@pytest.mark.parametrize("question", ["帮我总结一下", "里面说了啥", "你能看到吗", "这条记录说了什么"])
def test_forward_question_matches_natural_followups(question):
    assert media_intake._FORWARD_QUESTION.search(question)


def test_autonomous_followup_allows_style_shaper_markdown_strip(tmp_path):
    async def run():
        scene = Scene(tmp_path)
        try:
            scene.cue()
            scene.decision = {"action": "speak", "group_id": "101", "intent_id": "pick"}
            scene.draft = "上次那台**电脑**后来修好了没"
            result = await scene.run()
            assert result["action"] == "speak", result
            assert scene.captured and "电脑" in scene.captured[0]["text"] and "**" not in scene.captured[0]["text"]
        finally:
            await scene.close()

    asyncio.run(run())


def test_autonomy_feedback_recovers_after_two_positive_followups(tmp_path):
    async def run():
        scene = Scene(tmp_path)
        try:
            now = scene.now
            base = {"persona_id": "p", "opening_source": "spontaneous", "platform_msg_ids": ["m1"], "form": "statement"}
            entries = [
                ("c1", now - 3000, "ignored", {**base, "reaction": "pushback"}),
                ("c2", now - 2000, "replied", {**base, "reaction": "followup"}),
                ("c3", now - 1000, "replied", {**base, "reaction": "followup"}),
            ]
            for cid, ts, outcome, detail in entries:
                scene.svc.repo.add_outcome(cid, "qq:GroupMessage:101", "x", ts, ts + 60, detail=detail)
                scene.svc.repo.finish_outcome(cid, outcome, now=ts + 60, detail=detail)
            assert autonomy_feedback.expression_strategy(
                scene.core, "p", "qq:GroupMessage:101", "spontaneous", now
            ) == "share_detail"
        finally:
            await scene.close()

    asyncio.run(run())


def test_shared_exchange_supports_normal_length_quotes_and_truncated_reply(tmp_path, monkeypatch):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    plugin.config.update(enable_vectors=False, enable_rerank=False, followup_queue_enabled=False)
    monkeypatch.setattr(plugin.runtime, "_schedule_interactive_backfill", lambda *a, **kw: None)
    try:
        rt = plugin.runtime
        room = "qq:GroupMessage:101_42"
        start = time.time() - 3600
        long_a = "我昨天把「蓝色钟楼」的模型尖顶重新调了一下比例，现在看起来比上一版协调多了，打算周末继续细化材质"
        long_b = "蓝色钟楼这个新尖顶比例确实协调很多，我刚才放大看了下细节，周末一起看看材质效果呀"
        def _ingest(uid, text, mid, at, **meta):
            asyncio.run(rt._on_turn_ingested(TurnEvent(
                room, "42", uid, "昵称", text, timestamp=at, message_id=mid,
                persona_id="p", metadata={"bot_id": "99", **meta},
            )))
            return rt.store.get_evidence(rt.store.fetchone("SELECT id FROM evidence WHERE message_id=?", (mid,))["id"])

        a = _ingest("101", long_a, "a", start)
        b = _ingest(
            "102", long_b, "b", start + 20,
            reply_to_id="a", reply_to_sender_id="101",
            reply_text=long_a[:28] + "...",
        )
        rt.chronicle_service.submit_event(
            room,
            dict(title="蓝色钟楼材质", detail="讨论尖顶比例", evidence_ids=[a.id, b.id], corroborated=True),
            [a, b],
        )
        ctx = ReplyContext(
            room, "42", "p", "还记得上次的蓝色钟楼吗？", sender_id="101",
            extra={"context_tier": "minimal", "natural_group": True, "routing": {"explicit_mention": True}},
        )
        moment = shared_lookup(rt, ctx, "p")
        assert moment is not None and len(moment.block) <= 220
    finally:
        plugin.dispose()


def test_continuation_matches_multi_subject_sentences():
    assert continuation.same_subject("我的代码和服务器部署还没弄完，明天继续", "今天接着调代码")
    assert not continuation.same_subject("明天继续写《纸上的灯塔》", "今天继续写《海上的灯塔》")


def test_impression_refresh_ignores_unrelated_trait_change(tmp_path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        rt = plugin.runtime
        room = "qq:GroupMessage:42"
        ev = rt.store.add_evidence(EvidenceTurn(room, "101", "我平时喜欢画画和喝手冲咖啡", persona_id="p"))
        inputs = RefreshInputs.capture(rt.impression_service, room, "101", "p", "小雨")
        # Add an unrelated non-cited trait while impression generation is in flight.
        rt.store.upsert_trait(LearningTrait(
            room, "typing_habit", "句末习惯", {"text": "爱用波浪号"},
            member_id="101", persona_id="p", evidence_ids=[ev.id],
        ))
        saved = inputs.save(
            rt.impression_service,
            "p",
            {
                "summary": "喜欢画画和手冲咖啡",
                "highlights": [
                    {"tag": "兴趣", "detail": "平时喜欢画画"},
                    {"tag": "饮品", "detail": "喜欢喝手冲咖啡"},
                    {"tag": "氛围", "detail": "聊天比较轻松"},
                ],
            },
            "refresh",
            "system",
        )
        assert saved is not None and saved.category == "impression"
    finally:
        plugin.dispose()
