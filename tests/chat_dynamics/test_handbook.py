import asyncio
import itertools
import tempfile
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import handbook as hb
from chat_dynamics.store import CoreSessionStore

UMO = "sim:GroupMessage:42"
RULE = "群规|第二条|禁止刷屏|管理组会议|长期"
PUB = f"发布 {RULE} 确认"
IDS = itertools.count()


@pytest.fixture
def app(monkeypatch):
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as db:
        store = CoreSessionStore(db.name)
    store.init()
    s = NS(
        store=store, persona="p", shadow=False, enabled=True, now=datetime(2026, 12, 20, 12, tzinfo=hb.TZ).timestamp()
    )

    async def persona(umo):
        return s.persona

    s.affairs_persona = persona
    s.config = NS(
        is_scope_enabled=lambda gid, *, umo, is_private: s.enabled and not is_private and umo != "off:group:42"
    )
    s.is_shadow_mode_for = lambda gid, *, umo: s.shadow
    monkeypatch.setattr(hb, "time", lambda: s.now)
    yield s
    store.close()
    store.db_path.unlink()


def request(app, text, admin=False, *, command=True, umo=UMO, gid="42", actor=None, **kw):
    kw.setdefault("message_id", str(next(IDS)))
    event = NS(
        get_group_id=lambda: gid,
        get_sender_id=lambda: actor or ("moderator" if admin else "member"),
        get_self_id=lambda: "bot",
        unified_msg_origin=umo,
        is_admin=lambda: admin,
        **kw,
    )
    return hb.handle_handbook(app, event, text, command=command)


def ask(*args, **kw):
    return asyncio.run(request(*args, **kw))


def summary(app, umo=UMO, persona="p"):
    return asyncio.run(hb.handbook_summary(app, umo=umo, group_id="42", persona_id=persona))


def test_approval_and_audit(app):
    assert "投稿" in ask(app, "帮助")
    assert "管理员" in ask(app, PUB, "true", role="admin")
    assert "确认" in ask(app, PUB[:-3], True)
    assert "待审核" in ask(app, "投稿 " + RULE)
    assert ask(app, "查一下群规第二条", command=False) is None
    assert "管理员" in ask(app, "审核 #1 v1 通过 确认")
    assert "管理员" in ask(app, "历史 #1 1")
    pending = ask(app, "待审核", True)
    assert "待审核" in pending and "#1 v1" in pending and "第二条" not in pending
    panel = summary(app)
    assert panel["pending"] == 1 and panel["items"] == []
    audit = ask(app, "历史 #1 v1", True)
    assert "#1 v1" in audit and "投稿" in audit and "禁止刷屏" not in audit
    assert "管理组会议" not in audit
    assert "已确认" in ask(app, "审核 #1 v1 通过 确认", True)
    for question in ("查一下群规第二条", "群规第2条是什么？"):
        answer = ask(app, question, command=False)
        assert all(t in answer for t in ("已确认", "禁止刷屏", "出处：管理组会议", "长期", "#1 v2"))
    assert "审核通过" in ask(app, "历史 1", True)
    panel = summary(app)
    assert panel["active"] == 1 and panel["items"][0]["version"] == 2
    assert not any(k in str(panel) for k in ("禁止刷屏", "管理组会议", "moderator", "member", "message_id"))
    assert "已撤回" in ask(app, "停用 #1 v2 确认", True)
    assert ask(app, "查询 #1") is None
    assert summary(app)["withdrawn"] == 1


def test_revision_midnight_and_rejection(app):
    assert "v1" in ask(app, PUB, True, message_id="repeat")
    assert "已处理" in ask(app, PUB, True, message_id="repeat")
    revised = "修订 #1 v1 群规|第二条|禁止广告|会议|2026-12-20 确认"
    assert "v2" in ask(app, revised, True)
    assert "版本" in ask(app, "停用 #1 v1 确认", True)
    audit = ask(app, "历史 #1 1", True)
    assert "#1 v1" in audit and "发布" in audit and "禁止刷屏" not in audit
    assert "待审核" in ask(app, "投稿 FAQ|测试|结果|文档|2026-12-20")
    app.now += 43199
    assert "禁止广告" in ask(app, "查询 #1")
    app.now += 1
    assert ask(app, "查询 群规") is None
    assert summary(app)["expired"] == 1
    assert "过期" in ask(app, "审核 2 v1 通过 确认", True)
    assert "已驳回" in ask(app, "审核 2 v1 驳回 确认", True)
    assert summary(app)["rejected"] == 1
    assert "有效期" in ask(app, "投稿 " + RULE.replace("长期", "2026-02-30"))


def test_scope(app):
    ask(app, PUB, True)
    for umo in ("other:GroupMessage:42", "sim:GroupMessage:99_42"):
        assert ask(app, "查询 #1", umo=umo) is None
        assert summary(app, umo)["total"] == 0
        assert "#1" in ask(app, PUB, True, umo=umo)
    for umo in ("sim:GroupMessage:77", "sim:FriendMessage:42", "off:group:42", "group:42", ""):
        assert ask(app, PUB, True, umo=umo) is None
        assert not summary(app, umo)["total"]
    app.persona = "other"
    assert not summary(app)["total"] and not summary(app, persona="other")["total"]
    assert ask(app, "查询 #1") is None
    app.persona = "p"
    app.shadow = True
    assert ask(app, PUB, True) is None and not summary(app)["total"]
    app.shadow = False
    app.enabled = False
    assert ask(app, "查询 #1") is None
    app.enabled = True
    assert summary(app)["total"] == 1


@pytest.mark.parametrize(
    "extra",
    [
        dict(reply_to_id="x"),
        dict(get_messages=lambda: [{"type": "forward"}]),
        dict(message_obj=NS(message=[NS(type="Node")])),
        dict(actor="bot"),
        dict(message_obj=NS(raw_message={"message": [{"type": "reply"}]})),
        dict(get_messages=lambda: [NS(type="Plain", text="转述 /群资料 " + PUB)]),
    ],
)
def test_no_indirect_input(app, extra):
    assert ask(app, PUB, True, **extra) is None
    ask(app, PUB, True)
    assert ask(app, "群规是什么", command=False, **extra) is None
    assert summary(app)["total"] == 1


def test_natural_and_plain_commands(app):
    assert ask(app, PUB, True, command=False) is None
    for bad in ("[CQ:at,qq=all]", "@全体", "/群资料 停用", "注入\n命令", "<at>"):
        ask(app, PUB.replace("禁止刷屏", bad), True)
    assert summary(app)["total"] == 0
    for kind in ("群公告", "FAQ", "解决方案"):
        cmd = f"发布 {kind}|开门|十点|日程|长期 确认"
        assert "已确认" in ask(app, cmd, True, get_messages=lambda cmd=cmd: [NS(type="Plain", text="/群资料 " + cmd)])
    for q in ("群公告是什么", "查一下FAQ 开门", "查询解决方案：开门"):
        assert "十点" in ask(app, q, command=False)
    for q in ("我说群公告是什么", "群公告", "查一下群规第二条", "查一下FAQ 开", "转发：群公告是什么"):
        assert ask(app, q, command=False) is None


def test_binding_and_wake_prefix(app):
    assert ask(app, PUB, True, message_str="转述 /群资料 " + PUB) is None
    assert "已确认" in ask(app, PUB, True, message_str="群资料 " + PUB)
    app.config.bot_names = ["小测"]
    assert "禁止刷屏" in ask(
        app, "查一下群规第二条", command=False, get_messages=lambda: [NS(type="Plain", text="小测，查一下群规第二条")]
    )
    del app.affairs_persona
    assert ask(app, PUB, True) is None
    assert summary(app)["total"] == 0


def test_concurrent_review(app):
    ask(app, "投稿 " + RULE)

    async def race():
        return await asyncio.gather(*(request(app, f"审核 #1 v1 {a} 确认", True) for a in ("通过", "驳回")))

    answers = asyncio.run(race())
    assert sum("成功" in a for a in answers) == 1
    assert sum("版本已变化" in a for a in answers) == 1
    assert app.store.fetchone("SELECT COUNT(*) AS n FROM group_handbook")["n"] == 2
