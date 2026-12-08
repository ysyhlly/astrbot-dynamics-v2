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
