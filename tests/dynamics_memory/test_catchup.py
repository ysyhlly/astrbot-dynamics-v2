"""Real evidence and SDK bus. No paid providers or live configuration."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplyDraft
from chat_dynamics.sdk.member_preferences import MemberControls
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.services.catchup import DAY, DENIED, EMPTY, classify, natural_request, parse_command

U = "qq:GroupMessage:42"


@pytest.fixture()
def plugin(monkeypatch):
    hub = DynamicsHub()
    monkeypatch.setattr("dynamics_memory.main._resolve_db_path", lambda *a, **kw: ":memory:")
    p = DynamicsMemoryPlugin(hub=hub)
    p.session = dict(umo=U, group_id="42", persona_id="p", is_private=False, takeover_enabled=True,
                     shadow_mode=False, recent_nodes=[])
    p.handle.register_api("GET", "/api/dynamics/core/session", lambda umo: p.session)
    p.controls = MemberControls(p.handle, p.store)
    try:
        yield p
    finally:
        p.dispose()


def add(p, text, mid="m", uid="a", age=5, **kw):
    fields = dict(group_id="42", umo=U, persona_id="p", timestamp=time.time()-age)
    return p.store.add_evidence(EvidenceTurn(sender_id=uid, text=text, message_id=mid, **{**fields, **kw}))


def ask(p, raw, *, uid="me", umo=U, gid="42"):
    event = SimpleNamespace(unified_msg_origin=umo, group_id=gid, sender_id=uid, persona_id="p",
                            message_str=raw, plain_result=str, stopped=False)
    event.stop_event = lambda: setattr(event, "stopped", True)

    async def run():
        fn = p.cmd_timeline if raw.startswith("/事件线") else p.cmd_catchup
        replies = [s async for s in fn(event)]
        assert event.stopped == bool(replies)
        return "".join(replies)

    return asyncio.run(run())


def test_timeline_and_grouping(plugin):
    p = plugin
    texts = ["春游计划周六", "改期到周日", "大巴取消了", "正在集合", "车辆故障", "已解决", "已完成"]
    for i, text in enumerate(texts):
        row = add(p, text, f"m{i}", age=20-i)
        p.session["recent_nodes"].append(dict(user_id="a", timestamp=row.timestamp, msg_id=f"m{i}",
                                               topic_id="trip", text="绝不能引用图中内容"))
    add(p, "决定打球", "else", metadata={"topic_id": "unrelated"})
    result = ask(p, "/事件线 春游")
    assert all(t in result for t in texts)
    assert all(f"[{t}]" in result for t in ("计划", "改期", "取消", "进行中", "故障", "解决", "已完成"))
    assert "打球" not in result and "图中" not in result
    assert result.index("消息m0") < result.index("消息m6") and f"ev:{row.id}" in result
    assert "请指定" in ask(p, "/事件线")
    assert "决定打球" in ask(p, "/补课 1小时 决定")


def test_query_boundaries_and_mentions(plugin):
    p = plugin
    add(p, "决定公开", "start", metadata={"mentioned_ids": ["me"]})
    add(p, "回复小荷", "next", metadata={"reply_to_id": "start", "reply_to_sender_id": "me"})
    add(p, "决定其他", "other", metadata={"mentioned_ids": ["me2"]})
    add(p, "决定过期", age=2*DAY)
    add(p, "决定未来", age=-60)
    add(p, "决定未授权", uid="deny")
    p.config["access_control_disabled_ids"] = ["deny"]
    for kw in (dict(hidden=True), dict(group_id="43"), dict(persona_id="x"), dict(role="assistant"),
               dict(umo="qq:FriendMessage:42"), dict(umo="qq:GroupMessage:43"), dict(metadata={"deleted": True}),
               dict(metadata={"is_private": True}), dict(metadata={"recalled": True})):
        add(p, "决定禁止", **kw)
    out = ask(p, "/补课")
    assert "公开" in out and "其他" in out
    assert all(x not in out for x in ("禁止", "未授权", "未来", "过期"))
    assert "过期" in ask(p, "/补课 3天")
    mine = ask(p, "/补课 提到我")
    assert "公开" in mine and "回复小荷" in mine and "其他" not in mine
    assert "公开" not in ask(p, "/补课 提到我", uid="me2")
    assert "回复小荷" in ask(p, "/事件线 公开")
    assert not ask(p, "/补课", uid="deny")
    assert not ask(p, "/补课", umo="qq:FriendMessage:42")
    assert not ask(p, "/补课", gid="43")


@pytest.mark.parametrize("key", ["remember", "chronicle"])
def test_revoke(plugin, key):
    p = plugin
    add(p, "决定买花", metadata={"mentioned_ids": ["me"]})
    assert "买花" in ask(p, "/补课")
    p.controls.update(U, "a", {key: False})
    assert EMPTY in ask(p, "/补课")
    p.controls.update(U, "a", {key: True})
    p.controls.update(U, "me", {key: False})
    assert ask(p, "/补课") == DENIED
    assert EMPTY in ask(p, "/补课", uid="b")


def test_core_and_privacy(plugin):
    add(plugin, "决定骑行")
    plugin.session["shadow_mode"] = True
    assert not ask(plugin, "/补课")
    plugin.session.update(shadow_mode=False, takeover_enabled=False)
    assert not ask(plugin, "/补课")
    plugin.session.update(takeover_enabled=True, persona_id="x")
    assert ask(plugin, "/补课") == DENIED
    plugin.session.update(persona_id="p")
    asyncio.run(plugin.commands.cmd_privacy(U, "a", hide=True))
    assert EMPTY in ask(plugin, "/补课")


def test_english_catchup_is_direct_and_excludes_negation():
    assert natural_request("What did I miss?").seconds == 3 * DAY
    assert natural_request("WHO MENTIONED ME?").mode == "提到我"
    assert natural_request("What did we decide?", "t").topic == "t"
    assert natural_request("They said: What did I miss?") is None
    assert classify("We decided to meet on Friday.") == "决定"
    assert classify("The meeting has been rescheduled.") == "改期"
    for phrase in ("We haven't decided.", "We never agreed on Friday.", "If approved, we'll meet."):
        assert classify(phrase) not in {"决定", "已完成"}


def test_parsers():
    assert natural_request("我离开这几天群里有什么新决定？").seconds == 3*DAY
    assert natural_request("刚才讨论最后怎么决定的").mode == "决定"
    assert natural_request("最近有没有人找我").mode == "提到我"
    assert natural_request("他说最近有没有人找我") is None
    assert parse_command("2h 决定 春游").keyword == "春游"
    with pytest.raises(ValueError):
        parse_command("31天")
    assert classify("我反对") == "争议"
    assert classify("地点待定") == "未解决"
    for text in ("还没决定", "听说取消了", "如果已完成", "是否决定", "决定了吗？", "可能改期", "没取消"):
        assert classify(text) not in ("决定", "取消", "改期", "已完成")


def test_draft_binding_and_revocation(plugin):
    add(plugin, "赶紧集合", "one", metadata={"mentioned_ids": ["me"]})
    add(plugin, "准备进场", "two", metadata={"mentioned_ids": ["b"]})

    async def run():
        bus = plugin.handle.bus

        async def bind(mid, uid, direct=True):
            ctx = ReplyContext(U, "42", "p", "最近有没有人找我", uid, extra={
                "routing": {"bot_is_addressee": direct, "explicit_mention": True},
                "event": SimpleNamespace(message_obj=SimpleNamespace(message_id=mid), sender_id=uid),
            })
            await bus.run_middleware("finalize_reply_context", ctx)
            assert bool(ctx.system_blocks) == direct
            assert "赶紧集合" not in str(ctx.system_blocks)

        async def draft(mid):
            d = ReplyDraft(U, "42", "p", "模型猜测", metadata={"trigger_msg_id": mid})
            return (await bus.run_middleware("after_reply_draft", d)).text

        await bind("x", "me")
        await bind("y", "b")
        await bind("z", "me", False)
        assert await draft("z") == "模型猜测"
        text = await draft("y")
        assert "准备进场" in text and "集合" not in text and "模型" not in text
        plugin.store.execute("DELETE FROM evidence WHERE message_id='one'")
        assert EMPTY in await draft("x")
        assert await draft("x") == "模型猜测"

    asyncio.run(run())


def test_hidden_event_and_malformed_metadata(plugin):
    row = add(plugin, "决定闭馆")
    plugin.store.execute("""INSERT INTO chronicle_events
        (umo,kind,title,detail,evidence_ids_json,status,event_at,created_at)
        VALUES(?,?,?,?,?,'hidden',?,?)""", (U, "event", "title", "detail", f"[{row.id}]", time.time(), time.time()))
    bad = add(plugin, "决定损坏")
    plugin.store.execute("UPDATE evidence SET metadata_json='{' WHERE id=?", (bad.id,))
    add(plugin, "决定私聊内容")
    add(plugin, "决定故障", metadata={"deleted_at": 1})
    assert EMPTY in ask(plugin, "/补课")


def test_legacy_preferences_and_two_argument_host(plugin, monkeypatch):
    from dynamics_memory.services import preference_access

    add(plugin, "决定开门")
    monkeypatch.setattr(preference_access, "_sdk", lambda: None)
    assert "开门" in ask(plugin, "/补课")
    sdk = SimpleNamespace(get_preferences=lambda umo, uid: {"chronicle": uid != "a"})
    monkeypatch.setattr(preference_access, "_sdk", lambda: sdk)
    assert EMPTY in ask(plugin, "/补课")


def test_focus_and_unlinked_chronology(plugin):
    from dynamics_memory.services.catchup_binding import query

    add(plugin, "决定散步", metadata={"topic_id": "walk"})
    add(plugin, "决定开会", metadata={"topic_id": "meet"})
    add(plugin, "春游计划周日", "a", age=120)
    add(plugin, "春游计划取消了", "b", age=40)
    out = ask(plugin, "/事件线 春游")
    assert "归属未确认" in out and out.index("[计划]") < out.index("[取消]")
    for topic in ("walk", "absent"):
        req = natural_request("刚才讨论最后怎么决定的", topic)
        result = asyncio.run(query(plugin.runtime, req, umo=U, gid="42", pid="p", sender="me"))
        assert "开会" not in result and "春游" not in result
        assert ("散步" in result) == (topic == "walk")


@pytest.mark.parametrize("extra", [
    {"multi_speaker_ambient": True}, {"reply_to_id": "someone"}, {"is_private": True},
    {"mentioned_ids": ["bot", "other"]}, {"image_attachments": ["x"]},
])
def test_unaddressed_does_not_bind(plugin, extra):
    ctx = ReplyContext(U, "42", "p", "最近有没有人找我", "me", extra={
        "routing": {"bot_is_addressee": True, "explicit_mention": True}, "trigger_msg_id": "xx", **extra,
    })
    plugin.runtime.catchup.bind(ctx)
    assert not ctx.system_blocks and not plugin.runtime.catchup.pending


def test_final_scope_rechecked_and_duplicate_trigger_fails_closed(plugin):
    async def run():
        def bind(mid, sender):
            plugin.runtime.catchup.bind(ReplyContext(U, "42", "p", "最近有没有人找我", sender, extra={
                "routing": {"bot_is_addressee": True, "explicit_mention": True}, "trigger_msg_id": mid,
            }))

        async def finish(mid):
            draft = ReplyDraft(U, "42", "p", "猜测", metadata={"trigger_msg_id": mid})
            return await plugin.runtime.catchup.finish(draft)

        bind("dup", "a")
        bind("dup", "b")
        assert (await finish("dup")).suppress
        bind("off", "a")
        plugin.session.update(takeover_enabled=False)
        assert (await finish("off")).suppress

    asyncio.run(run())
