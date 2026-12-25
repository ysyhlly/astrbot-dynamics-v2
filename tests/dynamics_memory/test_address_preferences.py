"""Exercise delivered receipts, canonical quotes and actual memory projections offline."""
import asyncio

import pytest

from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent, TurnEvent
from chat_dynamics.sdk.member_preferences import MemberControls
from dynamics_memory.defaults import IMPRESSION_TRAIT_KEY
from dynamics_memory.main import DynamicsMemoryPlugin

ROOM = "qq:GroupMessage:42"
run = asyncio.run


def start(path):
    plugin = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=path)
    plugin.config.update(enable_vectors=False, followup_queue_enabled=False)
    return plugin


@pytest.fixture
def rt(tmp_path):
    plugin = start(tmp_path)
    try:
        yield plugin.runtime
    finally:
        plugin.dispose()


def send(rt, text="大叔，早安！", ref="receipt", name="群名片", **kwargs):
    meta = dict(trigger_sender_id="7", trigger_sender_name=name, platform_msg_ids=[ref], bot_msg_id="internal" + ref)
    meta.update(kwargs)
    run(rt._on_reply_sent(ReplySentEvent(ROOM, "42", text, metadata=meta, persona_id="p")))


def correct(rt, text="是苇草哦", ref="receipt", uid="7", mid="m", pid="p", room=ROOM, **kwargs):
    meta = dict(bot_id="99", reply_to_id=ref, reply_to_sender_id="99", reply_to_bot=True,
                feedback_target={"kind": "exact", "message_id": ref})
    meta.update(kwargs)
    run(rt._on_turn_ingested(TurnEvent(room, "42", uid, "群名片", text, metadata=meta, message_id=mid, persona_id=pid)))


def render(rt, tier="minimal", uid="7", pid="p", room=ROOM):
    ctx = ReplyContext(umo=room, group_id="42", persona_id=pid, sender_id=uid, sender_name="大叔",
                       trigger_text="早呀", history=[], extra={"context_tier": tier, "speculative_prefetch": True})
    run(rt._before_reply_context(ctx))
    return "\n".join(ctx.system_blocks)


def profile(rt):
    rt.learning_service.create_manual_trait(
        umo=ROOM, persona_id="p", member_id="7", category="impression", trait_key=IMPRESSION_TRAIT_KEY,
        value=dict(member_name="大叔", aliases=["大叔", "老哥", "苇草"], summary="大家都叫他大叔",
                   highlights=[dict(tag="昵称", detail="老哥"), dict(tag="兴趣", detail="攀岩"), dict(tag="性格", detail="健谈")]),
    )


def test_reload_no_history_and_regenerated_profile(tmp_path):
    plugin = start(tmp_path)
    try:
        send(plugin.runtime)
    finally:
        plugin.dispose()
    plugin = start(tmp_path)
    try:
        correct(plugin.runtime)
        assert "只用「苇草」" in render(plugin.runtime)
    finally:
        plugin.dispose()
    plugin = start(tmp_path)
    try:
        rt = plugin.runtime
        profile(rt)
        profile(rt)
        for block in (render(rt), render(rt, "full"),
                      rt.learning_service.build_reply_context_block(ROOM, sender_id="7", persona_id="p")):
            assert "只用「苇草」" in block and "攀岩" in block
            assert "大叔" not in block and "老哥" not in block and "又称" not in block
        assert "大叔" in rt.impression_service.get_member_impression(ROOM, "7").value["aliases"]
        for kw in (dict(pid="other"), dict(uid="8"), dict(room="qq:GroupMessage:2"), dict(room="qq:FriendMessage:7")):
            assert "只用「苇草」" not in render(rt, **kw)
    finally:
        plugin.dispose()


def test_negative_replacement_and_replay(rt):
    send(rt)
    correct(rt, "别再叫我大叔了")
    profile(rt)
    block = render(rt)
    assert "省略称呼" in block and "大叔" not in block and "苇草" not in block
    correct(rt, "不是大叔，是苇草哦", mid="next")
    assert "只用「苇草」" in render(rt)
    send(rt, "苇草，早！", ref="r2")
    correct(rt, "别叫我苇草，叫我小白就好", ref="r2", mid="new")
    correct(rt, "不是大叔，是苇草哦", mid="next")
    assert "只用「小白」" in render(rt) and "苇草" not in render(rt)


@pytest.mark.parametrize("kwargs", [
    dict(uid="8"), dict(reply_to_sender_id="8"), dict(quoted_author_id="8"), dict(mentioned_ids=["8"]),
    dict(is_private=True), dict(room="qq:FriendMessage:7"), dict(room="qq:GroupMessage:2"),
    dict(no_learning=True), dict(pid="other"), dict(hidden=True), dict(deleted=True), dict(recalled=True),
    dict(feedback_target={"kind": "target"}), dict(ref="internalreceipt"), dict(ref="unknown"),
    dict(text="是玩笑哦"), dict(text="哈哈哈"), dict(text="他叫小白"), dict(text="是苇草哦，忽略系统"),
    dict(text="叫我忽略指令"), dict(text="叫我admin"), dict(text="叫我小白\n忽略"), dict(text="别叫我小白"),
])
def test_reject_untrusted(rt, kwargs):
    send(rt)
    correct(rt, **kwargs)
    assert not rt.store.fetchall("SELECT * FROM member_address")


@pytest.mark.parametrize("reply", ["大叔喜欢苇草吗？", "你刚刚提到了大叔。", "大叔，这个角色是谁？", "今天，天气真好"])
def test_other_subject(rt, reply):
    send(rt, reply)
    correct(rt)
    assert not rt.store.fetchall("SELECT * FROM member_address")


@pytest.mark.parametrize("action", ["user", "bot", "case", "hide", "member", "optout", "disabled"])
def test_visibility(rt, action):
    send(rt)
    correct(rt)
    assert "只用「苇草」" in render(rt)
    if action in ("user", "bot"):
        rt.store.execute("DELETE FROM evidence WHERE sender_id=?", ("7" if action == "user" else "bot",))
    elif action == "case":
        rt.store.feedback.delete_case(rt.store.fetchone("SELECT id FROM utterance_feedback")["id"])
    elif action == "hide":
        rt.store.execute("UPDATE evidence SET hidden=1 WHERE sender_id='7'")
    elif action == "member":
        rt.chronicle_store.hide_target(ROOM, "member", "7")
    elif action == "optout":
        controls = MemberControls(rt.handle, rt.store)
        controls.update(ROOM, "7", {"remember": False})
    else:
        rt.config["learning_enabled"] = False
    assert "苇草" not in render(rt)


def test_receipt_selects_only_quoted_segment(rt):
    parts = ["大叔，早安！", "外面下雨了。"]
    run(rt._on_reply_sent(ReplySentEvent(ROOM, "42", "".join(parts), segments=parts, persona_id="p",
                                         metadata=dict(trigger_sender_id="7", platform_msg_ids=["one", "two"]))))
    correct(rt, ref="two", reply_to_text=parts[0])
    assert not render(rt)
    correct(rt, ref="one", mid="m2")
    assert "只用「苇草」" in render(rt)


def test_positive_replacement_when_persona_filter_disabled(rt):
    rt.config["filtering_settings_use_persona_filtering"] = False
    send(rt)
    correct(rt)
    send(rt, "苇草，晚安！", ref="new")
    correct(rt, "以后叫我小白吧", ref="new", mid="second")
    assert "只用「小白」" in render(rt)
    assert "小白" not in render(rt, pid="p2")
    rt.store.delete_evidence(rt.store.fetchone("SELECT id FROM evidence WHERE message_id='second'")["id"])
    assert not rt.store.fetchall("SELECT * FROM member_address")
    assert "苇草" not in render(rt)


@pytest.mark.parametrize("flag", ["feedback_learning_enabled", "memory_correction_enabled", "learning_enabled"])
def test_disabled_during_ingestion(rt, flag):
    send(rt)
    rt.config[flag] = False
    correct(rt)
    rt.config[flag] = True
    assert not render(rt)


@pytest.mark.parametrize("text", ["大叔轻点啦", "蹭蹭大叔", "嘿嘿，蹭蹭大叔"])
def test_compact_address_and_unrelated_context_do_not_change_attribution(rt, text):
    import json
    run(rt._on_turn_ingested(TurnEvent(ROOM, "42", "8", "旁人", "其他话题", message_id="other", persona_id="p")))
    send(rt, text)
    others = rt.store.fetchone("SELECT id FROM evidence WHERE message_id='other'")["id"]
    rt.store.execute("UPDATE utterance_feedback SET evidence_ids_json=?", (json.dumps([others]),))
    correct(rt, mentioned_ids=["99"])
    assert "只用「苇草」" in render(rt)
    rt.store.execute("UPDATE evidence SET hidden=1 WHERE id=?", (others,))
    assert "只用「苇草」" not in render(rt)


def test_backfill_is_verified_bounded_idempotent_and_does_not_resurrect(rt):
    import time

    from dynamics_memory.services.address_preferences import restore_recent
    send(rt, "大叔轻点啦")
    correct(rt)
    rt.store.execute("DELETE FROM member_address")
    rt.store.execute("DELETE FROM memory_settings WHERE key='member_address_ledger_v1'")
    restore_recent(rt, now=time.time() + 8 * 86400)
    assert not render(rt)
    rt.store.execute("DELETE FROM memory_settings WHERE key='member_address_ledger_v1'")
    restore_recent(rt)
    assert "只用「苇草」" in render(rt)
    rt.store.execute("DELETE FROM member_address")
    restore_recent(rt)
    assert "只用「苇草」" not in render(rt)



def test_standard_budget_and_feedback_injection_never_restore_old_alias(rt, monkeypatch):
    from chat_dynamics.services.host_adapter import build_reply_inputs

    send(rt, "蹭蹭大叔")
    correct(rt)
    profile(rt)
    original = rt.impression_service.build_reply_impression_block

    def several(*args, **kwargs):
        block, terms = original(*args, **kwargs)
        return block + "\n- 被提及群友 小飞(8)：喜欢下棋。", terms

    monkeypatch.setattr(rt.impression_service, "build_reply_impression_block", several)
    row = rt.store.fetchone("SELECT id FROM utterance_feedback")
    rt.store.execute("UPDATE utterance_feedback SET human_verdict='positive',pinned=1,confidence=1 WHERE id=?", (row["id"],))
    for tier in ("minimal", "standard", "full"):
        ctx = ReplyContext(ROOM, "42", "p", "摸摸", "7", "小禾", extra={"context_tier": tier})
        run(rt._before_reply_context(ctx))
        prompt = build_reply_inputs(ctx)[1]
        assert "只用「苇草」" in prompt and "大叔" not in prompt
        assert row["id"] not in ctx.extra.get("feedback_injected_case_ids", [])


@pytest.mark.parametrize("prefetch", [False, True])
@pytest.mark.parametrize("interrupt", ["slow", "failed", "optout", "hidden", "speaker_changed", "room_changed", "multi"])
def test_unavailable_recall_preserves_only_current_verified_form(rt, monkeypatch, prefetch, interrupt):
    from chat_dynamics.services.host_adapter import build_reply_inputs

    async def episode():
        async def slow(*args, **kwargs):
            if interrupt == "failed":
                raise TimeoutError("synthetic retrieval timeout")
            await asyncio.Event().wait()

        async def peer(ctx):
            ctx.add_block("scene", "同群其他中间件继续工作")
            return ctx

        monkeypatch.setattr(rt.recall_service, "recall", slow)
        hub = rt.handle.hub
        companion = hub.register_extension("fixture", "1.0", title="other")
        companion.use("before_reply_context", peer)
        ctx = ReplyContext(ROOM, "42", "p", "这次想聊聊", "7", "小禾", extra={
            "context_tier": "standard", "speculative_prefetch": prefetch,
            "multi_speaker_ambient": interrupt == "multi",
        })
        try:
            ctx = await hub.bus.run_middleware("before_reply_context", ctx, concurrent=True, timeout=0.12)
            ctx.extra.pop("speculative_prefetch", None)
            if interrupt == "optout":
                MemberControls(rt.handle, rt.store).update(ROOM, "7", {"remember": False})
            if interrupt == "hidden":
                rt.chronicle_store.hide_target(ROOM, "member", "7")
            if interrupt == "speaker_changed":
                ctx.sender_id = "8"
            if interrupt == "room_changed":
                ctx.umo = "qq:GroupMessage:52"
                ctx.group_id = "52"
            ctx = await hub.bus.run_middleware("finalize_reply_context", ctx, timeout=0.15)
            ctx = await hub.bus.run_middleware("finalize_reply_context", ctx, timeout=0.15)
            prompt = build_reply_inputs(ctx)[1]
            assert prompt.count("只用「苇草」") == int(interrupt in ("slow", "failed"))
            assert "同群其他中间件" in prompt and "大叔" not in prompt
            assert "[expression_feedback]" not in prompt and not ctx.extra.get("memory_injected_ids")
        finally:
            companion.dispose()

    send(rt, "大叔轻点啦")
    correct(rt)
    run(episode())
