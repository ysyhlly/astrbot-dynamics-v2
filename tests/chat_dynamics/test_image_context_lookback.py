"""Tests for topic-scoped multimodal image lookback, persistence, and inspect_recent_images."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chat_dynamics.models import CoreConfig, RoutingResult
from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub
from chat_dynamics.services.host_adapter import build_reply_inputs, extract_event_fields, generate_host_reply
from chat_dynamics.services.image_context import (
    INSPECT_IMAGES_TOOL_NAME,
    execute_inspect_recent_images,
    prepare_reply_image_context,
)
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore, RecentImageStore

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeImage:
    def __init__(self, *, url: str = "", file: str = "") -> None:
        self.url = url
        self.file = file


_FakeImage.__name__ = "Image"


class _FakeReply:
    def __init__(self, *, rid: str, sender_id: str, sender_nickname: str, text: str = "", chain: list[Any] | None = None) -> None:
        self.id = rid
        self.sender_id = sender_id
        self.sender_nickname = sender_nickname
        self.text = text
        self.chain = chain or []


_FakeReply.__name__ = "Reply"


class _FakeTool:
    def __init__(self, name: str, active: bool = True) -> None:
        self.name = name
        self.active = active


class _FakeToolSet:
    def __init__(self, tools: list[_FakeTool]) -> None:
        self.tools = list(tools)

    def get_tool(self, name: str) -> _FakeTool | None:
        return next((t for t in self.tools if t.name == name), None)


def _make_scheduler(tmp_path: Path, *, reply_generator: Any = None) -> tuple[CoreDialogueScheduler, CoreSessionStore, RecentImageStore]:
    reset_hub()
    store = CoreSessionStore(tmp_path / "chat_dynamics.db")
    store.init()
    img_store = RecentImageStore(store, cache_dir=tmp_path / "image_cache")
    handle = register_extension("chat_dynamics", "2.0.0", title="Test")
    cfg = CoreConfig(enable=True, takeover_all=True, debounce_seconds=0.2)
    sched = CoreDialogueScheduler(handle=handle, config=cfg, store=store, image_store=img_store, reply_generator=reply_generator)
    return sched, store, img_store


def test_extract_event_fields_captures_reply_chain_images() -> None:
    q_img = _FakeImage(url="https://example.com/quoted_noah.gif")
    c_img = _FakeImage(file="/tmp/current.png")
    rep = _FakeReply(rid="m_q1", sender_id="u1", sender_nickname="忆失忆失忆", chain=[q_img])
    ev = SimpleNamespace(
        message_obj=SimpleNamespace(message_id="m_cur", message=[rep, c_img]),
        get_messages=lambda: [rep, c_img],
        is_at_or_wake_command=lambda: False,
    )
    fields = extract_event_fields(ev, bot_id="bot1")
    assert fields["reply_to_id"] == "m_q1"
    assert fields["reply_text"] == "[图片]"
    assert len(fields["reply_image_attachments"]) == 1
    assert fields["reply_image_attachments"][0]["url"] == "https://example.com/quoted_noah.gif"
    assert len(fields["image_attachments"]) == 1
    assert fields["image_attachments"][0]["file_path"] == "/tmp/current.png"


def test_private_stickers_corrections_and_explicit_image_questions(tmp_path: Path) -> None:
    async def run() -> None:
        calls: list[tuple[str, str, str, list[dict[str, Any]]]] = []
        sent: list[str] = []
        first = "https://example.com/first.png"
        second = "https://example.com/second.png"
        quote = "这图里的人脸红了，吾辈可没那么容易生气。"

        async def model_chat(_prompt: str, **kwargs: Any) -> str:
            assert not kwargs.get("image_urls")
            return "嗯哼"

        async def reply(ctx: ReplyContext, decision: Any) -> str:
            system, prompt = build_reply_inputs(ctx)
            calls.append((ctx.trigger_text, system, prompt, ctx.extra.get("image_attachments", [])))
            if ctx.trigger_text == "[图片]":
                return "这图里画了一只猪。"
            if "写了什么" in ctx.trigger_text:
                return "你是要气死妈妈么"
            if "笨蛋安安" in ctx.trigger_text:
                return await generate_host_reply(SimpleNamespace(), SimpleNamespace(chat=model_chat), ctx)
            return "嗯哼"

        async def send(_umo: str, _group_id: str, text: str, _metadata: dict) -> None:
            sent.append(text)

        async def no_wait(_seconds: float) -> None:
            pass

        sched, store, _ = _make_scheduler(tmp_path, reply_generator=reply)
        sched.config.private_chat_enabled = True
        sched._segment_sender, sched._sleep = send, no_wait
        sched.decider.configure(semantic_completion_enabled=False)
        umo = "qq:FriendMessage:u1"

        async def ingest(msg_id: str, text: str, *, image: str = "", reply_id: str = "", quote_text: str = "") -> None:
            metadata: dict[str, Any] = {"image_attachments": [{"url": image}]} if image else {}
            if quote_text:
                metadata.update(reply_to_sender_id="bot", reply_to_sender_name="安安", reply_to_text=quote_text)
            await sched.ingest_message(
                umo=umo, group_id="", user_id="u1", sender_name="Alice", text=text, msg_id=msg_id,
                reply_to_id=reply_id, is_private=True, bot_id="bot", metadata=metadata, immediate=True,
            )

        try:
            await ingest("m0", "刚才说的是画画软件")
            await ingest("m1", "好吧别纠结上面的了")
            assert sent[-1] == "好啦"
            assert len(calls) == 1

            await ingest("m2", "[图片]", image=first)
            assert sent[-1] == "嗯？"
            assert "刚才说的是画画软件" not in calls[-1][2]
            assert "随手发表情包属于聊天" in calls[-1][1]
            assert [x["url"] for x in calls[-1][3]] == [first]

            await ingest("m3", "[图片]\n笨蛋安安", image=second)
            assert [x["url"] for x in calls[-1][3]] == [second]
            assert "[Current Turn] Alice: 笨蛋安安" in calls[-1][2]
            assert sent[-1] == "嗯哼"

            await ingest("m4", "不需要描述图片啦", reply_id="q1", quote_text=quote)
            await ingest("m5", "不许顶嘴喵")
            assert sent[-2:] == ["好啦", "好啦"]
            assert len(calls) == 3

            await ingest("m6", "你说的吾辈是谁呀？", reply_id="q1", quote_text=quote)
            assert "[Quoted 安安]" in calls[-1][2]
            assert "引用框的原作者是你" in calls[-1][2]
            assert not calls[-1][3]

            await ingest("m7", "那张图片下方写了什么？", reply_id="m3")
            assert [x["url"] for x in calls[-1][3]] == [second]
            assert sent[-1] == "你是要气死妈妈么"

            await ingest("m8", "请翻译这个句子：\n不许顶嘴")
            assert calls[-1][0] == "请翻译这个句子：\n不许顶嘴"
            n = len(sent)
            await ingest("m9", "别回了")
            assert len(sent) == n
        finally:
            await sched.close()
            sched.handle.dispose()
            store.close()

    asyncio.run(run())


def test_group_sticker_with_text_uses_words_and_blocks_invented_punctuation(tmp_path: Path) -> None:
    async def run() -> None:
        image = "https://example.com/sticker.jpg"
        requests: list[dict[str, Any]] = []
        sent: list[str] = []
        answers = iter(("这串连着八个问号，吾辈看了真得扶着墙站稳", "怎么还给吾辈记账了", "她举着望远镜"))

        async def agent(**kwargs: Any) -> Any:
            requests.append(kwargs)
            return SimpleNamespace(completion_text=next(answers))

        tool_set = _FakeToolSet([_FakeTool(INSPECT_IMAGES_TOOL_NAME), _FakeTool("steam_search_games")])
        host = SimpleNamespace(tool_loop_agent=agent, get_llm_tool_manager=lambda: tool_set)
        llm = SimpleNamespace(record_usage=lambda **_kwargs: None)

        async def reply(ctx: ReplyContext, _decision: Any) -> str:
            assert [att["url"] for att in ctx.extra["image_attachments"]] == [image]
            ctx.history = [
                {"id": "h1", "user_id": "u2", "sender_name": "Bob", "text": "困也得干"},
                {"id": "h2", "user_id": "bot", "is_bot": True, "text": "真困", "reply_to_id": "h1"},
                {"id": "h3", "user_id": "u1", "sender_name": "Alice", "text": "逗你一下"},
            ]
            return await generate_host_reply(host, llm, ctx)

        async def send(_umo: str, _group_id: str, text: str, _metadata: dict) -> None:
            sent.append(text)

        async def no_wait(_seconds: float) -> None:
            pass

        sched, store, _ = _make_scheduler(tmp_path, reply_generator=reply)
        sched._segment_sender, sched._sleep = send, no_wait
        sched.decider.configure(semantic_completion_enabled=False)
        sched.runtime_tuning["tiered_tool_routing_enabled"] = False
        umo = "qq:GroupMessage:g1"
        try:
            for index, text in enumerate((
                "安安不孝顺了（）\n[图片]", "安安不孝顺了（）\n[图片]", "你看这张图，她手里拿的是什么？\n[图片]",
            )):
                await sched.ingest_message(
                    umo=umo, group_id="g1", user_id="u1", sender_name="Alice", text=text, msg_id=f"m{index}",
                    bot_id="bot", mentioned_users=["bot"], metadata={"image_attachments": [{"url": image}]},
                    immediate=True,
                )

            assert sent == ["怎么还给吾辈记账了", "她举着望远镜"]
            for request in requests[:2]:
                assert "image_urls" not in request
                assert [tool.name for tool in request["tools"].tools] == ["steam_search_games"]
                assert "[Current Turn] Alice: 安安不孝顺了（）" in request["prompt"]
                assert "[图片#1]" not in request["prompt"]
                assert "困也得干" not in request["prompt"]
                assert "真困" not in request["prompt"]
                assert "逗你一下" in request["prompt"]
            assert requests[2]["image_urls"] == [image]
            assert "困也得干" in requests[2]["prompt"]
            assert any(row["reason"] == "unsupported_punctuation_claim" for row in store.recent_decisions(umo=umo))
        finally:
            await sched.close()
            sched.handle.dispose()
            store.close()

    asyncio.run(run())


def test_topic_scoped_lookback_includes_lead_in_and_isolates_other_text_topic(tmp_path: Path) -> None:
    async def _run() -> None:
        sched, store, img_store = _make_scheduler(tmp_path)
        umo = "qq:GroupMessage:620537488"
        f_gpu = tmp_path / "gpu.png"
        f_noah = tmp_path / "noah.png"
        f_cat = tmp_path / "cat.png"
        for f in (f_gpu, f_noah, f_cat):
            f.write_bytes(_TINY_PNG)

        t0 = 1_700_000_000.0
        # Topic A: Alice talks about GPU + sends GPU photo (text-bearing topic!)
        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_alice", sender_name="Alice",
            text="刚买的显卡到了", msg_id="m_gpu_txt", timestamp=t0,
        )
        sess = sched._sessions.get(umo)
        assert sess is not None
        sess.dag.assign_topic(sess.dag.nodes["m_gpu_txt"], "topic_gpu")

        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_alice", sender_name="Alice",
            text="", msg_id="m_gpu_img", reply_to_id="m_gpu_txt", timestamp=t0 + 2.0,
            metadata={"image_attachments": [{"file_path": str(f_gpu)}]},
        )
        sess.dag.assign_topic(sess.dag.nodes["m_gpu_img"], "topic_gpu")

        # Topic B (the exact screenshot pattern): User1 posts pure [图片] (Noah), User2 posts sticker + comments
        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_yi", sender_name="忆失忆失忆",
            text="", msg_id="m_noah_img", timestamp=t0 + 20.0,
            metadata={"image_attachments": [{"file_path": str(f_noah)}]},
        )
        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_bird", sender_name="乌鸦",
            text="", msg_id="m_cat_img", timestamp=t0 + 45.0,
            metadata={"image_attachments": [{"file_path": str(f_cat)}]},
        )
        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_bird", sender_name="乌鸦",
            text="这个诺亚不好看", msg_id="m_noah_txt1", timestamp=t0 + 50.0,
        )
        sess.dag.assign_topic(sess.dag.nodes["m_noah_txt1"], "topic_noah")

        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_bird", sender_name="乌鸦",
            text="表情不喜欢", msg_id="m_noah_txt2", timestamp=t0 + 57.0,
        )
        trig_node = sess.dag.nodes["m_noah_txt2"]
        sess.dag.assign_topic(trig_node, "topic_noah")

        _, _, history = sched.router.route_deterministic(sess.dag, trig_node, bot_id="bot")
        routing = RoutingResult(topic_id="topic_noah", topic_confidence=0.9)
        ctx = ReplyContext(
            umo=umo, group_id="620537488", persona_id="anan", trigger_text="表情不喜欢",
            sender_id="u_bird", sender_name="乌鸦", history=history,
            extra={"image_attachments": []},
        )
        prepare_reply_image_context(ctx, dag=sess.dag, node=trig_node, routing=routing, image_store=img_store)

        attached_paths = [a["file_path"] for a in ctx.extra["image_attachments"]]
        # Noah + Cat lead-in images enter automatically; Alice's GPU image in another text topic stays out!
        assert str(f_noah) in attached_paths
        assert str(f_cat) in attached_paths
        assert str(f_gpu) not in attached_paths

        _, user_prompt = build_reply_inputs(ctx, persona_prompt="你是安安。")
        assert "忆失忆失忆: [图片#1]" in user_prompt
        assert "乌鸦: [图片#2]" in user_prompt
        assert "[图片 id=img_" in user_prompt  # Alice's unattached GPU image gets an inspectable handle
        assert INSPECT_IMAGES_TOOL_NAME in user_prompt

        await sched.close()
        sched.handle.dispose()
        store.close()

    asyncio.run(_run())


def test_persisted_images_survive_restart_and_inspect_tool_fetches_them(tmp_path: Path) -> None:
    async def _run() -> None:
        img_file = tmp_path / "persisted_noah.png"
        img_file.write_bytes(_TINY_PNG)
        umo = "qq:GroupMessage:620537488"

        # Session 1: ingest image before restart
        sched1, store1, img_store1 = _make_scheduler(tmp_path)
        await sched1.ingest_message(
            umo=umo, group_id="620537488", user_id="u_yi", sender_name="忆失忆失忆",
            text="", msg_id="m_before_restart", timestamp=1_700_000_100.0,
            metadata={"image_attachments": [{"file_path": str(img_file)}]},
        )
        persisted = img_store1.list_recent(umo, limit=5)
        assert len(persisted) == 1
        img_id = persisted[0]["image_id"]
        await sched1.close()
        sched1.handle.dispose()
        store1.close()

        # Session 2: fresh scheduler after restart (cold in-memory DAG!)
        sched2, store2, img_store2 = _make_scheduler(tmp_path)
        ev = SimpleNamespace(unified_msg_origin=umo, get_group_id=lambda: "620537488", get_sender_id=lambda: "u_bird")
        res = await execute_inspect_recent_images(sched2, img_store2, ev, image_ids=[img_id], limit=2)
        if hasattr(res, "content"):
            blocks = res.content
            assert any(getattr(b, "type", "") == "image" for b in blocks)
        else:
            assert res["ok"] is True
            assert len(res["images"]) == 1
            assert res["images"][0]["image_id"] == img_id

        # Cold-start auto-attach within lead-in window
        await sched2.ingest_message(
            umo=umo, group_id="620537488", user_id="u_bird", sender_name="乌鸦",
            text="这个诺亚不好看", msg_id="m_after_restart", timestamp=1_700_000_120.0,
        )
        sess2 = sched2._sessions.get(umo)
        assert sess2 is not None
        node2 = sess2.dag.nodes["m_after_restart"]
        ctx2 = ReplyContext(
            umo=umo, group_id="620537488", persona_id="anan", trigger_text="这个诺亚不好看",
            sender_id="u_bird", sender_name="乌鸦", history=[], extra={"image_attachments": []},
        )
        prepare_reply_image_context(ctx2, dag=sess2.dag, node=node2, routing=RoutingResult(), image_store=img_store2)
        assert len(ctx2.extra["image_attachments"]) == 1
        assert ctx2.extra["image_attachments"][0]["image_id"] == img_id

        await sched2.close()
        sched2.handle.dispose()
        store2.close()

    asyncio.run(_run())


def test_native_image_route_and_disabled_reader_do_not_share_attachments() -> None:
    calls = []

    async def chat(prompt, **kwargs):
        calls.append(kwargs)
        return "已收到图片"

    def respond(tuning):
        ctx = ReplyContext("自定义平台:GroupMessage:G", "G", "persona", "图里写了什么？", "user")
        ctx.extra.update(
            image_attachments=[{"file_path": "sample.png"}],
            _image_context={"current_anchors": ["#1"], "attached_count": 1},
            _vision_tuning=tuning,
        )
        return asyncio.run(generate_host_reply(SimpleNamespace(), SimpleNamespace(chat=chat), ctx,
                                               configured_provider_id="standard-reader"))

    assert respond({}) == "已收到图片"
    assert calls[0]["provider_id"] == "standard-reader" and calls[0]["image_urls"] == ["sample.png"]
    disabled = dict(vision_provider="custom-vision", astra_vision_scope="off",
                    media_privacy_strict=False, media_understand_reply_enabled=True)
    assert "不细看" in respond(disabled)
    assert len(calls) == 1


def test_multi_speaker_ambient_whitelists_only_inspect_recent_images() -> None:
    async def _run() -> None:
        captured: dict[str, Any] = {}

        async def fake_tool_loop_agent(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(completion_text="看到了！")

        tool_set = _FakeToolSet([_FakeTool("memory_recall"), _FakeTool(INSPECT_IMAGES_TOOL_NAME), _FakeTool("steam_search_games")])
        context = SimpleNamespace(
            tool_loop_agent=fake_tool_loop_agent,
            get_llm_tool_manager=lambda: SimpleNamespace(get_full_tool_set=lambda: tool_set),
            get_current_chat_provider_id=lambda _umo: "openai/Qwen4-35B-A3B",
        )
        llm = SimpleNamespace(record_usage=lambda **_kw: None)
        ctx = ReplyContext(
            umo="qq:GroupMessage:620537488", group_id="620537488", persona_id="anan",
            trigger_text="[A]: 看图\n[B]: 好看", sender_id="u_b", sender_name="B",
            history=[], extra={"multi_speaker_ambient": True, "event": SimpleNamespace()},
        )
        out = await generate_host_reply(context, llm, ctx)
        assert out == "看到了！"
        passed_tools = captured["tools"].tools
        assert [t.name for t in passed_tools] == [INSPECT_IMAGES_TOOL_NAME]

    asyncio.run(_run())


def test_quoted_reply_chain_image_is_auto_attached_and_anchored(tmp_path: Path) -> None:
    async def _run() -> None:
        sched, store, img_store = _make_scheduler(tmp_path)
        umo = "qq:GroupMessage:620537488"
        q_file = tmp_path / "quoted.png"
        q_file.write_bytes(_TINY_PNG)

        await sched.ingest_message(
            umo=umo, group_id="620537488", user_id="u_bird", sender_name="乌鸦",
            text="这张图什么意思", msg_id="m_q_reply", reply_to_id="m_old_not_in_dag",
            timestamp=1_700_000_200.0,
            metadata={
                "reply_sender_id": "u_yi",
                "reply_sender_name": "忆失忆失忆",
                "reply_text": "[图片]",
                "reply_image_attachments": [{"file_path": str(q_file)}],
            },
        )
        sess = sched._sessions.get(umo)
        assert sess is not None
        node = sess.dag.nodes["m_q_reply"]
        ctx = ReplyContext(
            umo=umo, group_id="620537488", persona_id="anan", trigger_text="这张图什么意思",
            sender_id="u_bird", sender_name="乌鸦", history=[],
            extra={
                "image_attachments": [],
                "reply_sender_id": "u_yi",
                "reply_sender_name": "忆失忆失忆",
                "reply_text": "[图片]",
                "reply_image_attachments": node.metadata.get("reply_image_attachments") or [],
            },
        )
        prepare_reply_image_context(ctx, dag=sess.dag, node=node, routing=RoutingResult(), image_store=img_store)
        assert [a["file_path"] for a in ctx.extra["image_attachments"]] == [str(q_file)]
        _, prompt = build_reply_inputs(ctx, persona_prompt="你是安安。")
        assert "[Quoted 忆失忆失忆] [图片#1]" in prompt

        await sched.close()
        sched.handle.dispose()
        store.close()

    asyncio.run(_run())
