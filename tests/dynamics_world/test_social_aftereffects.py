"""Synthetic final contexts using Core's SDK bus and real routing/decision serialization."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from chat_dynamics.models import ParticipationDecision, RoutingResult
from chat_dynamics.sdk import ReplyContext, TurnEvent, get_hub, reset_hub
from chat_dynamics.services.context_budget import select_blocks
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.services.social_aftereffects import SocialAftereffects

START = 1_800_000_000.0
HURT = "你就是个废物！"
TAUNT = "我偏要拿你开玩笑"
REPAIR = "对不起，我刚才说重了。"


def context(text="今天在干嘛", *, uid="a", pid="anna", group="42", umo="", t=0, mid="", **kw):
    route = RoutingResult(bot_is_addressee=True, addressee_ids=("bot",), explicit_mention=True)
    decision = ParticipationDecision(True, action="reply", target_msg_id=mid or str(t), timestamp=START + t)
    return ReplyContext(
        umo or f"qq:GroupMessage:{group}", group, pid, text, sender_id=uid,
        extra={"routing": route.to_dict(), "mentioned_ids": ["bot"], "decision": decision.to_dict(), **kw},
    )


@pytest.fixture
def world(tmp_path):
    reset_hub()
    runtime = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config={"persona_id": "anna"})
    try:
        yield runtime
    finally:
        runtime.dispose()
        reset_hub()


@pytest.fixture
def reply(world, monkeypatch):
    def run(text="今天在干嘛", *, t=0, **kw):
        monkeypatch.setattr("time.time", lambda: START + t)
        ctx = context(text, t=t, **kw)
        result = asyncio.run(get_hub().bus.run_middleware("finalize_reply_context", ctx))
        assert result.extra == ctx.extra
        return "\n".join(block for tag, block in select_blocks(result) if tag == "world_social_aftereffect")
    return run


def test_final_hook_decay_and_repair_without_persona_writes(world, reply):
    before = world.clock.note_interaction("anna", now=START - 1)
    cue = reply(HURT)
    assert "稍微收" in cue and HURT not in cue
    assert reply(t=30) == cue
    assert "淡了" in reply(t=180)
    assert "放松" in reply(REPAIR, t=190)
    assert "放松" in reply(t=309)
    assert not reply(t=310)
    assert not reply(REPAIR, t=311)
    assert world.clock.get_state("anna") == before
    assert not world._social._items


def test_repetition_needs_distinct_turns_and_expires(world, reply):
    assert not reply(TAUNT)
    assert not reply(TAUNT, mid="0", t=2)
    assert not reply(t=3)
    assert "界限" in reply(TAUNT, t=4)
    assert "界限" in reply(t=303)
    assert "淡了" in reply(t=304)
    assert not reply(t=604)
    assert not reply(TAUNT, t=605)
    assert not reply(TAUNT, t=785)
    world._social.prune(START + 965)
    assert not world._social._items


def test_scope_and_exclusions(world, reply):
    for kw in (
        {"is_private": True}, {"umo": "qq:FriendMessage:42"}, {"umo": "qq:GroupMessage:43"},
        {"uid": "bot"}, {"uid": ""}, {"pid": ""}, {"multi_speaker_ambient": True},
        {"mentioned_ids": ["bot", "b"]}, {"reply_to_id": "x", "reply_sender_id": "b"},
        {"reply_to_id": "unknown"}, {"routing": {}}, {"is_bot": True},
        {"decision": {"action": "close", "should_reply": True}}, {"speculative_prefetch": True},
        {"suppress_optional_media": True}, {"comfort_kind": "vent"}, {"no_learning": True},
        {"decision": {"action": "reply", "should_reply": False}}, {"image_attachments": ["image"]},
    ):
        assert not reply(HURT, **kw)
    for text in ("他说你就是废物", "“你就是废物”", "你真笨", "开个玩笑", "如果你就是废物呢", "别说你就是废物"):
        assert not reply(text)
    assert not world._social._items
    cue = reply(HURT)
    assert cue
    for kw in ({"uid": "b"}, {"pid": "beth"}, {"group": "43"}, {"umo": "other:GroupMessage:42"},
               {"is_private": True}, {"multi_speaker_ambient": True}, {"mentioned_ids": ["b"]},
               {"routing": {"ongoing_bot_thread": True, "bot_is_addressee": True}}):
        assert not reply(REPAIR, t=1, **kw)
    for text in ("帮我看看这个", "不要说了", "停下", "请问怎么处理", "别理我"):
        assert not reply(text, t=2)
    assert reply(t=3) == cue


def test_quote_only_uses_current_words_and_verified_author(reply):
    route = RoutingResult(bot_is_addressee=True, addressee_ids=("bot",), explicit_reply_to_bot=True)
    quote = dict(routing=route.to_dict(), mentioned_ids=[], reply_to_id="msg", reply_to_sender_id="bot")
    assert not reply("知道了", reply_text=HURT, **quote)
    assert not reply(HURT, reply_sender_id="third", **quote)
    assert reply(HURT, t=1, **quote)
    assert "放松" in reply(REPAIR, t=2, **quote)


def test_ingest_does_not_preempt_final_route_or_learn_bot_quotes(world, reply):
    for bot in (True, False):
        event = TurnEvent("qq:GroupMessage:42", "42", "a", "member", HURT, timestamp=START,
                          mentions_bot=True, is_bot=bot, persona_id="anna")
        asyncio.run(get_hub().bus.emit("on_turn_ingested", event))
    assert not reply(t=1)


def test_opt_out_forgets_and_disable_clears(world, reply):
    assert reply(HURT)
    controls = SimpleNamespace(read=lambda umo, uid: {"remember": False})
    get_hub()._member_controls = (world.handle, controls)
    assert not reply(t=1)
    assert not reply(HURT, t=2)
    assert not world._social._items
    controls.read = lambda umo, uid: {"remember": True}
    assert not reply(t=3)
    assert reply(HURT, t=4)
    world._apply_live_config({**world.config, "enabled": False})
    assert not world._social._items
    assert not reply(HURT, t=5)


def test_capacity_and_out_of_order():
    effects = SocialAftereffects()
    for i in range(257):
        effects.apply(context(HURT, uid=str(i), t=i), "anna", now=START + i)
    assert len(effects._items) == 256
    for ctx in (context(uid="0", t=257), context(REPAIR, uid="256", t=255)):
        effects.apply(ctx, "anna", now=START + 257)
        assert not ctx.system_blocks
    last = context(uid="256", t=258)
    effects.apply(last, "anna", now=START + 258)
    assert "稍微收" in last.system_blocks[0]
    effects.prune(START + 700)
    assert not effects._items
