import asyncio
import itertools
import tempfile
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import member_preferences
from chat_dynamics.services import group_affairs as ga
from chat_dynamics.services.group_affairs_rules import TZ
from chat_dynamics.store import CoreSessionStore

UMO = "qq:GroupMessage:42"
NOW = datetime(2026, 12, 20, 12, tzinfo=TZ).timestamp()
DUE = NOW + 3600
ids = itertools.count(1)


def event(user="alice", admin=False, umo=UMO, gid="42", **kwargs):
    return NS(
        get_group_id=lambda: gid,
        get_sender_id=lambda: user,
        get_self_id=lambda: "bot",
        unified_msg_origin=umo,
        is_admin=lambda: admin,
        message_id=str(next(ids)),
        **kwargs,
    )


@pytest.fixture
def s(monkeypatch):
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as db:
        store = CoreSessionStore(db.name)
    store.init()
    app = NS(
        store=store,
        config=NS(is_scope_enabled=lambda gid, *, is_private: gid == "42"),
        is_shadow_mode_for=lambda gid: False,
        persona="p",
        sent=[],
    )
    app.affairs_persona = lambda umo: app.persona

    async def send(**kw):
        if not await kw["before_segment"]():
            return {"sent": False, "reason": "delivery_interrupted"}
        app.sent.append(kw)
        return {"sent": True}

    app.send_proactive_outreach = send
    monkeypatch.setattr(ga, "time", NS(time=lambda: NOW))
    hub = NS()
    app.controls = member_preferences.MemberControls(NS(hub=hub, disposed=False), store)
    monkeypatch.setattr(member_preferences, "_shared", lambda hub_arg=None: hub)
    yield app
    app.store.close()
    store.db_path.unlink()


def cmd(s, text, user="alice", **kw):
    return asyncio.run(ga.handle_affairs(s, event(user, **kw), text, command=True))


def panel(s, persona="p", umo=UMO):
    return asyncio.run(ga.affairs_summary(s, umo=umo, group_id="42", persona_id=persona))


def tick(s, now=DUE):
    asyncio.run(ga.tick_affairs(s, now))


def test_natural(s):
    for words in (
        "周五晚上八点开黑的报名表",
        "他说帮我创建开黑的报名表",
        "帮我创建报名表吗？",
        "如果帮我创建周会的活动",
    ):
        assert asyncio.run(ga.handle_affairs(s, event(), words)) is None
    assert panel(s)["total"] == 0
    assert not ga._exists(s.store)
    result = asyncio.run(ga.handle_affairs(s, event(), "帮我创建周五晚上八点开黑的报名表"))
    assert "#1 报名 开黑 2026-12-25 20:00" in result
    assert "开黑" in asyncio.run(ga.handle_affairs(s, event(), "/群事务 列表"))


def test_signup(s):
    cmd(s, "创建 报名 出游 限1人")
    assert "第 1 位" in cmd(s, "报名 #1")
    assert "候补第 1 位" in cmd(s, "报名 1", "bob")
    assert "候补第 2 位" in cmd(s, "报名 1", "carol")
    assert "本人" in cmd(s, "退出 1 alice", "bob")
    assert "已退出" in cmd(s, "退出 1")
    assert "你已参与" in cmd(s, "查看 1", "bob")
    assert "候补第 1 位" in cmd(s, "查看 1", "carol")
    assert panel(s)["items"][0]["waiting"] == 1


def test_poll_chain(s):
    assert "不同选项" in cmd(s, "创建 投票 去哪|家|家")
    cmd(s, "创建 投票 去哪|家|公园")
    cmd(s, "投票 1 2")
    cmd(s, "投票 1 1")
    cmd(s, "投票 1 1", "bob")
    assert panel(s)["items"][0]["votes"] == [2, 0]
    assert "alice" not in cmd(s, "查看 1", "bob")
    cmd(s, "创建 接龙 带菜")
    cmd(s, "接龙 2 苹果")
    cmd(s, "接龙 2 白菜", "bob")
    cmd(s, "接龙 2 西瓜")
    view = cmd(s, "查看 2")
    assert "1. 西瓜" in view and "2. 白菜" in view and "苹果" not in view
    assert "西瓜" not in repr(panel(s)) and "alice" not in repr(panel(s))


def test_todo_duty(s):
    cmd(s, "创建 待办 印海报")
    assert "已认领" in cmd(s, "认领 1", "bob")
    assert "已有人" in cmd(s, "认领 1", "cc")
    assert "仅认领人" in cmd(s, "完成 1", "cc")
    assert "已完成" in cmd(s, "完成 1", "bob")
    assert "关闭" in cmd(s, "认领 1")
    cmd(s, "创建 值日 整理")
    cmd(s, "报名 2", "bob")
    cmd(s, "报名 2", "cc")
    assert "仅当值者" in cmd(s, "轮换 2", "cc")
    assert "已轮换" in cmd(s, "完成 2", "bob")
    assert "本轮由你" in cmd(s, "查看 2", "cc")


def test_identity_and_scope(s):
    assert cmd(s, "创建 活动 x", get_messages=lambda: [{"type": "reply"}]) is None
    assert cmd(s, "创建 活动 x", reply_to_id="abc") is None
    assert cmd(s, "创建 活动 x", "bot") is None
    assert cmd(s, "创建 活动 x", gid="") is None
    assert cmd(s, "创建 活动 x", umo="qq:FriendMessage:42") is None
    assert cmd(s, "创建 活动 x", umo="qq:GroupMessage:43") is None
    assert cmd(s, "创建 活动 x", gid="99", umo="qq:GroupMessage:99") is None
    assert "已创建" in cmd(s, "创建 活动 x")
    assert "未找到" in cmd(s, "查看 1", umo="other:GroupMessage:42")
    assert "仅创建者" in cmd(s, "改期 1 明天 10:00", "bob")
    assert "仅创建者" in cmd(s, "取消 1", "bob")
    s.persona = "other"
    assert "未找到" in cmd(s, "查看 1")
    assert panel(s)["total"] == 0
    s.persona = "p"
    assert "已取消" in cmd(s, "取消 1", "bob", admin=True)
    s.is_shadow_mode_for = lambda gid, *, umo: umo == UMO
    assert cmd(s, "创建 活动 y") is None
    assert panel(s)["items"] == []


def test_restart_and_concurrency(s):
    e = event()

    async def burst():
        return await asyncio.gather(*(ga.handle_affairs(s, e, "创建 报名 春游 限1人", command=True) for _ in range(8)))

    assert sum(bool(r) for r in asyncio.run(burst())) == 1
    s.store.close()
    s.store = CoreSessionStore(s.store.db_path)
    assert asyncio.run(ga.handle_affairs(s, e, "创建 报名 春游 限1人", command=True)) is None

    async def join():
        return await asyncio.gather(*(ga.handle_affairs(s, event(str(i)), "报名 1", command=True) for i in range(8)))

    assert sum("候补第" in r for r in asyncio.run(join())) == 7
    assert panel(s)["total"] == 1


def test_reminders(s):
    cmd(s, "创建 活动 球赛 今天 13:00")
    tick(s)
    assert not s.sent
    cmd(s, "提醒我 1")
    tick(s, DUE - 1)
    s.controls.update(UMO, "alice", {"proactive": False})
    tick(s)
    cmd(s, "提醒我 1", "bob")
    s.config.is_scope_enabled = lambda gid, *, is_private, umo: umo != UMO
    tick(s)
    s.config.is_scope_enabled = lambda gid, *, is_private, umo: umo == UMO
    s.is_shadow_mode_for = lambda gid: True
    tick(s)
    s.is_shadow_mode_for = lambda gid: False
    s.persona = "other"
    tick(s)
    assert not s.sent
    s.persona = "p"

    async def burst():
        await asyncio.gather(ga.tick_affairs(s, DUE), ga.tick_affairs(s, DUE))

    asyncio.run(burst())
    s.store.close()
    tick(s)
    assert len(s.sent) == 1
    sent = s.sent[0]
    assert sent["umo"] == UMO and sent["persona_id"] == "p" and sent["group_id"] == "42"
    assert "alice" not in sent["text"] and "bob" not in sent["text"]


@pytest.mark.parametrize("action", ["取消提醒 1", "取消 1", "改期 1 今天 14:00", "结束 1"])
def test_recheck(s, action):
    cmd(s, "创建 活动 看球 今天 13:00")
    cmd(s, "提醒我 1")

    async def paused(**kw):
        await ga.handle_affairs(s, event(), action, command=True)
        s.sent.append(await kw["before_segment"]())
        return {"sent": False, "reason": "delivery_interrupted"}

    s.send_proactive_outreach = paused
    tick(s)
    tick(s, DUE + 3600)
    assert s.sent == [False]


def test_quota_and_uncertain(s):
    cmd(s, "创建 活动 看球 今天 13:00")
    cmd(s, "提醒我 1")

    async def limited(**kw):
        s.sent.append(1)
        if len(s.sent) == 1:
            return {"sent": False, "reason": "hourly_quota_exceeded"}
        raise TimeoutError

    s.send_proactive_outreach = limited
    for _ in range(3):
        tick(s)
    assert len(s.sent) == 2


def test_limits_and_input(s):
    for words in ("创建 报名 x 今天25:00", "创建 接龙 [CQ:at,qq=all]", "创建 活动 @所有人", "创建 活动 昨天八点"):
        assert "已创建" not in cmd(s, words)
    assert panel(s)["total"] == 0
    for _ in range(11):
        assert cmd(s, "列表")
    assert cmd(s, "创建 活动 x") is None
    assert panel(s)["total"] == 0


def test_withdraw_during_rate_limit(s):
    cmd(s, "创建 活动 看球 今天 13:00")
    cmd(s, "提醒我 1")
    for _ in range(13):
        cmd(s, "列表")
    assert cmd(s, "取消提醒 1") is None
    tick(s)
    assert not s.sent


def test_reschedule_and_reconsent(s):
    cmd(s, "创建 活动 看球 今天 13:00")
    cmd(s, "提醒我 1")
    tick(s)
    assert len(s.sent) == 1
    assert "需重新同意" in cmd(s, "改期 1 今天 14:00")
    tick(s, DUE + 3600)
    assert len(s.sent) == 1
    cmd(s, "提醒我 1")
    tick(s, DUE + 3600)
    assert len(s.sent) == 2


def test_session_fallback_and_expiry(s, monkeypatch):
    del s.affairs_persona
    s._sessions = {UMO: NS(persona_id="p")}
    cmd(s, "创建 报名 看球 今天 13:00")
    cmd(s, "提醒我 1")
    assert panel(s)["total"] == 1
    monkeypatch.setattr(ga, "time", NS(time=lambda: DUE))
    assert "已截止" in cmd(s, "报名 1")
    tick(s, DUE + 3601)
    assert not s.sent
