"""Offline scheduler and panel round trips, using only a temporary store."""

import asyncio
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_operations_v2 import GROUP, Event, command, request
from test_operations_v2 import core as core

from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn


@pytest.fixture
def tmp_path():
    # Use the same isolated directory pattern as test_group_activity_integration.
    folder = Path(tempfile.gettempdir()) / f"affairs-{uuid4().hex}"
    folder.mkdir()
    try:
        yield folder
    finally:
        shutil.rmtree(folder)


def test_direct_question_uses_local_decision_history(core, tmp_path):
    memory = DynamicsMemoryPlugin(core.context, data_dir=tmp_path / "memory")
    scheduler = core.scheduler
    scheduler.runtime_tuning["semantic_completion_enabled"] = False
    scheduler._reply_generator = AsyncMock(return_value="不应生成")
    scheduler._segment_sender = AsyncMock(return_value=["local"])
    now = time.time()
    for mid, uid, stamp, text, meta in (
        ("notice", "two", now - 60, "春游定在周六", {}),
        ("change", "three", now - 40, "改到周日", {"reply_to_id": "notice", "reply_to_sender_id": "two"}),
    ):
        memory.store.add_evidence(EvidenceTurn(
            umo=GROUP, group_id="123", sender_id=uid, persona_id="p", text=text, message_id=mid,
            timestamp=stamp, metadata=meta,
        ))
    question = "刚才最后怎么定的？"
    try:
        asyncio.run(scheduler.ingest_message(
            umo=GROUP, group_id="123", user_id="one", sender_name="One", text=question,
            msg_id="question", mentioned_users=["bot"], bot_id="bot", persona_id="p",
            event=Event(question, mention="bot", mid="question"), immediate=True,
        ))
        scheduler._reply_generator.assert_not_awaited()
        scheduler._segment_sender.assert_awaited_once()
        reply = scheduler._segment_sender.await_args.args[2]
        assert reply.index("周六") < reply.index("周日") and "后续改期" in reply
        assert "消息question" not in reply and reply.count("ev:") == 2
    finally:
        memory.runtime.dispose()


def test_review_round_trip_from_authorized_http_to_command(core):
    core.web_host.authorize_handbook_review = lambda umo: umo == GROUP
    post = "/群资料 投稿 FAQ|测试|未公开正文|出处|长期"
    assert "待审核" in command(core.cmd_handbook, Event(post))[0]
    scope = request(core, "group-work", query={"umo": GROUP})
    review = request(core, "handbook/review", dict(
        umo=GROUP, persona_id=scope["persona_id"], id=1, version=1, mode="pending",
    ))
    item = review["items"][0]
    code = item["review_codes"]["通过"]
    copied = f"/群资料 审核 #{item['id']} v{item['version']} 通过 范围{code} 确认"
    result = command(core.cmd_handbook, Event(copied, admin=True, mid="approve"))[0]
    assert "审核通过成功" in result and "未公开正文" not in result
    assert "未公开正文" in command(core.cmd_handbook, Event("/群资料 查询 #1"))[0]
