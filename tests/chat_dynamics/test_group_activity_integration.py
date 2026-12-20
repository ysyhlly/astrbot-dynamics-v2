"""Offline integration. Real plugin entrypoints, SDK bus and isolated SQLite only."""

import asyncio
import itertools
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplyDraft
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn

U = "qq:GroupMessage:77_42"
V = "qq:GroupMessage:42"
PATH = "/api/dynamics/core/handbook/review"
IDS = itertools.count(1)


def event(text, admin=False, user="77", umo=U):
    parts = [NS(type="Plain", text=text)]
    e = NS(message_str=text, message_obj=NS(message_id=str(next(IDS)), message=parts, self_id="bot"),
           get_messages=lambda: parts, get_self_id=lambda: "bot", get_group_id=lambda: "42",
           get_sender_id=lambda: user, unified_msg_origin=umo, persona_id="p", plain_result=str,
           is_admin=lambda: admin, stopped=False, sent=[])
    e.send = e.sent.append
    e.stop_event = lambda: setattr(e, "stopped", True)
    e.is_stopped = lambda: e.stopped
    return e


@pytest.fixture
def isolated_dir():
    directory = Path(tempfile.gettempdir()) / ("group-" + uuid.uuid4().hex)
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


@pytest.fixture
def core(isolated_dir, monkeypatch):
    hub = DynamicsHub()
    monkeypatch.setattr("chat_dynamics.main.register_extension", hub.register_extension)
    ctx = NS(persona_manager=NS(get_default_persona_v3=lambda **kw: {"name": "p"}))
    plugin = ChatDynamicsPlugin(ctx, {"enable": True, "takeover_groups": ["42"], "bot_names": ["小测", "Bot"]},
                                data_dir=isolated_dir / "core")
    plugin.scheduler.ingest_message = AsyncMock()
    assert hub.panel.resolve_route("POST", PATH)
    yield plugin
    asyncio.run(plugin.terminate())


async def cmd(fn, text, **kw):
    e = event(text, **kw)
    replies = [reply async for reply in fn(e)]
    assert e.stopped or not replies
    return "".join(replies)


async def direct(core, text):
    e = event(text)
    await core.on_message(e)
    assert e.stopped and len(e.sent) == 1
    core.scheduler.ingest_message.assert_not_awaited()
    return e.sent[0]


async def review(core, mode, status=200, **params):
    body = dict(umo=U, persona_id="p", mode=mode)
    code, result = await core.web_host.dispatch_http("POST", PATH, body={**body, **params})
    assert code == status, result
    return result


def test_real_poll_and_scope(core):
    async def run():
        fn = core.cmd_affairs
        assert "已创建" in await direct(core, "Bot, please create a poll Lunch | Rice | 面")
        assert "已创建" in await direct(core, "小测，帮我创建一个投票 晚饭|鱼|肉")
        assert "不同选项" in await cmd(fn, "/群事务 create poll Bad|Tea|ＴＥＡ")
        assert "已记录" in await cmd(fn, "/群事务 vote #1 2")
        for vote in ("0", "-1", "3", "1.5", "1 2"):
            assert "选项序号" in await cmd(fn, f"/群事务 投票 1 {vote}")
        assert "仅创建者" in await cmd(fn, "/群事务 取消 1", admin="true", user="other")
        assert "未找到" in await cmd(fn, "/群事务 view 1", umo=V)
        for bad in ("group:42", "qq:group:*", "qq:private:42", "qq:group:43"):
            assert not await cmd(fn, "/群事务 列表", umo=bad)
        code, work = await core.web_host.dispatch_http("GET", "/api/dynamics/core/group-work", query={"umo": U})
        assert code == 200 and work["affairs"]["total"] == 2
        poll = work["affairs"]["items"][1]
        assert poll["options"] == ["Rice", "面"] and poll["votes"] == [0, 1]
        core.scheduler.member_controls.update(U, "77", {"proactive": False})
        assert "未订阅" in await cmd(fn, "/群事务 提醒我 1")
        e = event("/群事务 创建 活动 Bad")
        e.message_obj.raw_message = {"message": [{"type": "reply"}]}
        assert not [x async for x in fn(e)]
    asyncio.run(run())


def test_admin_only_snapshots_and_confirmed_priority(core):
    async def run():
        fn = core.cmd_handbook
        post = "/群资料 投稿 FAQ|Reset|pending-body|hidden-source|长期"
        assert "待审核" in await cmd(fn, post)
        assert "管理员" in await cmd(fn, "/群资料 历史 1", admin="true")
        for action in ("待审核", "历史 1", "历史 1 v1"):
            result = await cmd(fn, "/群资料 " + action, admin=True)
            assert "#1 v1" in result and all(x not in result for x in ("Reset", "pending-body", "hidden-source"))
        await review(core, "pending", 400, is_admin=True)
        host = core.web_host
        host.authorize_handbook_review = lambda umo: "true"
        await review(core, "history", 400)
        host.authorize_handbook_review = lambda umo: umo == U
        pending = await review(core, "pending")
        assert pending["items"][0]["title"] == "Reset" and "pending-body" not in str(pending)
        assert (await review(core, "pending", id=1, version=1))["items"][0]["body"] == "pending-body"
        assert not (await review(core, "active", id=1, version=1))["items"]
        assert "已确认" in await cmd(fn, "/群资料 发布 FAQ|Reset|approved|manual|长期 确认", admin=True)
        for question in ("小测，查询FAQ Reset", "Bot, show FAQ Reset?"):
            answer = await direct(core, question)
            assert "approved" in answer and "manual" in answer and "pending-body" not in answer
        assert "approved" in await cmd(fn, "/群资料 lookup #2")
        assert (await review(core, "active", id=2, version=1))["items"][0]["source"] == "manual"
        assert "已撤回" in await cmd(fn, "/群资料 停用 2 v1 确认", admin=True)
        assert not (await review(core, "active", id=2, version=1))["items"]
        assert "approved" not in await cmd(fn, "/群资料 历史 2 v1", admin=True)
        assert (await review(core, "history", id=2, version=1))["items"][0]["body"] == "approved"
        for params in (dict(umo=V), dict(persona_id="q"), dict(umo="group:42"), dict(page=False), dict(version=1)):
            await review(core, "history", 400, **params)
        grants = iter([True, False])
        host.authorize_handbook_review = lambda _: next(grants)
        await review(core, "history", 400, id=1, version=1)
        core.scheduler.config.shadow_mode = True
        await review(core, "active", 400)
        assert not await cmd(fn, "/群资料 查询 #2")
    asyncio.run(run())


def test_real_memory_and_core_session(core, isolated_dir):
    mem = DynamicsMemoryPlugin(core.context, hub=core.handle.hub, data_dir=isolated_dir / "memory")

    async def run():
        core.scheduler._get_or_create_session(U, group_id="42", persona_id="p")
        for i in range(1210):
            mem.store.add_evidence(EvidenceTurn(umo=U, group_id="42", persona_id="p", sender_id="a",
                message_id=f"m{i}", text=f"决定 Launch {i}", timestamp=time.time()-1300+i))
        result = await cmd(mem.cmd_catchup, "/补课 2h 决定 Launch")
        assert "1200" in result and "Launch 1209" in result and result.count("ev:") == 12
        assert "消息m0 " not in result
        ctx = ReplyContext(U, "42", "p", "最近群里有什么新决定", "77", extra={
            "routing": {"bot_is_addressee": True, "explicit_mention": True}, "trigger_msg_id": "zz",
        })
        mem.runtime.catchup.bind(ctx)
        draft = ReplyDraft(U, "42", "p", "guess", metadata={"trigger_msg_id": "zz"})
        assert "Launch 1209" in (await mem.runtime.catchup.finish(draft)).text
        core.scheduler.member_controls.update(U, "a", {"remember": False})
        assert "Launch" not in await cmd(mem.cmd_catchup, "/补课")
        core.scheduler.config.shadow_mode = True
        assert not await cmd(mem.cmd_catchup, "/补课")
    try:
        asyncio.run(run())
    finally:
        mem.dispose()


def test_review_paging_expiry_and_scale(core):
    async def run():
        fn = core.cmd_handbook
        assert "已确认" in await cmd(fn, "/群资料 发布 群规|第二条|No spam|Rules|长期 确认", admin=True)
        assert "No spam" in await direct(core, "Bot, show group rule 2")
        scope = core.store.fetchone("SELECT scope FROM group_handbook")["scope"]
        now = time.time()
        core.store.executemany(
            "INSERT INTO group_handbook VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(scope, i, 1, "FAQ", f"Title{i}", "X"*600, "source", now-1 if i == 2002 else None,
              "已确认", "发布", now, "secret-actor", f"id{i}") for i in range(2, 2003)],
        )
        code, work = await core.web_host.dispatch_http("GET", "/api/dynamics/core/group-work", query={"umo": U})
        book = work["handbook"]
        assert code == 200 and book["total"] == 2002 and book["expired"] == 1
        assert book["active"] == 2001 and len(book["items"]) == 20 and "X"*600 not in str(book)
        assert "Title2002" not in str(book)
        listing = await cmd(fn, "/群资料 查询 FAQ")
        assert listing.count("出处：") == 8 and "Title2001" in listing and "Title2 " not in listing
        assert "X"*600 in await cmd(fn, "/群资料 查询 FAQ Title2")
        assert not (await review(core, "active", id=2002, version=1))["items"]
        result = await review(core, "active", page=2)
        assert result["more"] and len(result["items"]) == 10
        assert "secret-actor" not in str(result) and "source" not in str(result)
        key = result["items"][0]["id"]
        detail = await review(core, "active", page=2, id=key, version=1)
        assert detail["items"][0]["body"] == "X"*600
        assert "secret-actor" not in str(detail)
    asyncio.run(run())


def test_missing_admin_and_replays(core):
    async def run():
        fn = core.cmd_handbook
        e = event("/群资料 发布 FAQ|Rule|Text|Manual|长期 确认")
        del e.is_admin
        assert "仅管理员" in "".join([x async for x in fn(e)])
        post = event("/群资料 投稿 FAQ|Rule|Text|Manual|长期")
        assert "待审核" in "".join([x async for x in fn(post)])
        replay = event(post.message_str)
        replay.message_obj.message_id = post.message_obj.message_id
        assert "已处理" in "".join([x async for x in fn(replay)])
        assert "已驳回" in await cmd(fn, "/群资料 审核 1 v1 驳回 确认", admin=True)
        assert "版本已变化" in await cmd(fn, "/群资料 审核 1 v1 通过 确认", admin=True)
        assert "Text" not in await cmd(fn, "/群资料 历史 1 v2", admin=True)
        assert "Text" not in await cmd(fn, "/群资料 查询 #1")
        core.scheduler.config.enable = False
        assert not await cmd(core.cmd_affairs, "/群事务 创建 活动 Test")
        await review(core, "active", 400)
    asyncio.run(run())


def test_registered_dashboard_review_context(core, monkeypatch):
    async def run():
        assert "待审核" in await cmd(core.cmd_handbook, "/群资料 投稿 FAQ|Test|private draft|notes|长期")
        request = NS(username="", plugin_name="astrbot_plugin_chat_dynamics", method="POST", path=PATH)
        monkeypatch.setitem(sys.modules, "astrbot.api.web", NS(request=request))
        await review(core, "pending", 400, username="admin", id=1, version=1)
        request.username = "admin"
        request.method = "GET"
        await review(core, "pending", 400, id=1, version=1)
        request.method = "POST"
        data = await review(core, "pending", id=1, version=1)
        assert data["items"][0]["body"] == "private draft"
    asyncio.run(run())
