"""Keep transport and per-fragment recipients intact until the participation decision."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from test_audit_core_lifecycle import scene

from chat_dynamics.models import DebounceItem, DebounceResult
from chat_dynamics.services import ingress, recipient_route
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.host_adapter import extract_event_fields
from chat_dynamics.services.room_rhythm import calls_peer, plan_batch_turn
from chat_dynamics.services.turn_resolution import resolve_batch_dag_node

ROOM = "local:GroupMessage:test"
NAMES = ("安安",)


class At:
    def __init__(self, qq):
        self.qq = qq


class Reply:
    def __init__(self, uid):
        self.id = "previous"
        self.sender_id = uid


@pytest.mark.parametrize(("parts", "private", "expected"), [
    ([At("b")], False, ["b"]),
    ([At("b"), At("bot")], False, ["b", "bot"]),
    ([Reply("b")], False, []),
    ([Reply("")], False, ["bot"]),
    ([Reply("bot")], False, []),
    ([Reply("b"), At("bot")], False, ["bot"]),
    ([], False, ["bot"]),
    ([], True, []),
])
def test_soft_wake_respects_platform_recipients(parts, private, expected):
    event = NS(get_messages=lambda: parts, is_at_or_wake_command=lambda: True,
               _extras={"_consumed_wake_prefix": "安安"})
    fields = extract_event_fields(event, bot_id="bot", is_private=private)
    assert fields["mentioned_users"] == fields["mentioned_ids"] == expected
    if parts and isinstance(parts[0], Reply):
        assert fields["reply_sender_id"] == parts[0].sender_id
        assert fields["reply_to_id"] == "previous"


@pytest.mark.parametrize(("author", "real_at", "expected_mentions", "direct"), [
    ("b", False, [], False),
    ("b", True, ["bot"], True),
    ("bot", False, [], True),
    ("", False, ["bot"], True),
])
def test_id_only_quote_resolves_before_dispatch(tmp_path, monkeypatch, author, real_at, expected_mentions, direct):
    async def run():
        async with scene(tmp_path) as s:
            session = s.core._get_or_create_session(ROOM, group_id="test", persona_id="p", bot_id="bot")
            if author:
                session.dag.add_message(
                    user_id=author, sender_name=author, msg_id="previous", text="明天出发", timestamp=time.time() - 1,
                    is_bot=author == "bot",
                )
            components = [Reply("")]
            if real_at:
                components.append(At("bot"))
            event = NS(
                message_str="你打算几点走？", message_obj=NS(message_id="current", message=components),
                is_at_or_wake_command=True, unified_msg_origin=ROOM, get_group_id=lambda: "test",
                get_self_id=lambda: "bot", get_sender_id=lambda: "a", get_sender_name=lambda: "甲",
                get_messages=lambda: components,
            )
            plugin = NS(scheduler=s.core, context=NS(), _start_idle_pump=lambda: None,
                        web_host=NS(usage_policy=NS(note_message=lambda *args: None)))
            monkeypatch.setattr(ingress.ha, "resolve_persona", AsyncMock(return_value=("p", "")))
            await ingress.ingest(plugin, event)
            await s.core.debounce.flush_session(ROOM)
            turn, = s.ingested
            assert turn.mentions_bot == turn.metadata["mentions_bot"] == bool(expected_mentions)
            assert turn.metadata["mentioned_ids"] == session.dag.nodes["current"].mentioned_users == expected_mentions
            assert turn.metadata.get("reply_to_sender_id", "") == author
            assert turn.metadata["reply_to_bot"] == (author == "bot")
            assert "_inferred_quote_wake" not in turn.metadata
            assert bool(s.sent) == direct

    asyncio.run(run())


def message(dag, uid, text, *, at=(), quote="", name="", image=False, **metadata):
    stamp = len(dag.nodes) + 1
    attachments = [{"url": f"mock-{stamp}"}] if image else []
    node = dag.add_message(
        user_id=uid, msg_id=str(stamp), timestamp=stamp, sender_name=name or uid, text=text,
        is_bot=uid == "bot", mentioned_users=list(at), reply_to_id=quote,
        metadata={**metadata, "image_attachments": attachments},
    )
    return DebounceItem(text, None, stamp, node.msg_id, quote, list(at), attachments, uid, node.sender_name)


def route(dag, items, *, backend="rerank", enabled=True, private=False):
    turn = DebounceResult(ROOM, items[-1].user_id, "\n".join(i.text for i in items), items,
                          {"_session_stamp": NS(is_private=private)})
    plan = plan_batch_turn(turn, bot_id="bot", bot_names=NAMES, dag=dag)
    node, uid, _, _ = resolve_batch_dag_node(dag, plan, turn, bot_id="bot", now=10)
    recipient_route.mark_fragments(dag, node, plan, uid)
    router = ConversationRouter()
    router.recipient_enabled = enabled
    router.threadlm_enabled = False
    base, _, _ = router.route_deterministic(dag, plan.routing_node(node), bot_id="bot", bot_names=NAMES)
    scheduler = NS(config=NS(routing_backend=backend, bot_names=NAMES), router=router)
    sess = NS(group_id="test", is_private=private, dag=dag, bot_id="bot")
    recipients = recipient_route.prepare_turn(scheduler, sess, node, plan, base)
    return plan, recipient_route.commit(dag, node, base, recipients, now=10)


@pytest.mark.parametrize(("backend", "enabled"), [("rerank", True), ("rerank", False), ("llm", True)])
@pytest.mark.parametrize("caption", ["小禾，这班车是几点？", "[图片] 小禾，这班车是几点？"])
def test_caption_overrides_an_old_bot_exchange_without_synthesizing_a_mention(backend, enabled, caption):
    dag = ConversationDAG(ROOM)
    message(dag, "b", "我昨天去过", name="小禾")
    previous = message(dag, "a", "帮我看看", at=["bot"])
    message(dag, "bot", "哪一班？", quote=previous.msg_id)
    current = message(dag, "a", caption, image=True)
    node = dag.nodes[current.msg_id]
    assert calls_peer(dag, node, "bot", NAMES)
    _, result = route(dag, [current], backend=backend, enabled=enabled)
    assert result.reason == "rule_peer_vocative" and result.addressee_ids == ("b",)
    assert not result.bot_is_addressee and not result.ongoing_bot_thread
    assert not node.mentioned_users and node.metadata["image_attachments"] == current.image_attachments
    follow = message(dag, "a", "你上次坐过吗？")
    base, _, _ = ConversationRouter().route_deterministic(dag, dag.nodes[follow.msg_id], bot_id="bot")
    assert not base.ongoing_bot_thread


@pytest.mark.parametrize("kind", ["mention", "quote", "caption"])
@pytest.mark.parametrize("public_author", ["a", "b", "c", ""])
def test_directed_question_and_exchange_do_not_absorb_an_open_question(kind, public_author):
    dag = ConversationDAG(ROOM)
    previous = message(dag, "b", "我昨天去过", name="小禾")
    if kind == "mention":
        first = message(dag, "a", "在吗", at=["b"])
    elif kind == "quote":
        first = message(dag, "a", "在吗", quote=previous.msg_id)
    else:
        first = message(dag, "a", "小禾，你在吗？", image=True)
    items = [first, message(dag, "a", "你买的票多少钱？", image=True), message(dag, "b", "两百块")]
    if public_author:
        public = message(dag, public_author, "大家今晚想玩什么？", image=True)
        items.append(public)
    plan, result = route(dag, items)
    expected = public if public_author else first
    assert plan.target_items == [expected] and plan.consolidated_text == expected.text
    assert plan.image_attachments == expected.image_attachments
    assert not plan.multi_speaker_ambient and not plan.merged_msg_ids
    assert all("merged_into" not in dag.nodes[it.msg_id].metadata for it in items)
    assert result.addressee_ids == (() if public_author else ("b",))
    assert not result.bot_is_addressee


@pytest.mark.parametrize("kind", ["mention", "quote", "name"])
def test_bot_anchor_and_its_tail_win_after_a_caption_to_a_peer(kind):
    dag = ConversationDAG(ROOM)
    message(dag, "b", "我昨天去过", name="小禾")
    previous = message(dag, "bot", "想去哪里？")
    first = message(dag, "a", "小禾，你也去吗？", image=True)
    second = message(dag, "a", "你还带人吗？")
    direct = message(dag, "a", "安安，你帮我查查", at=["b", "bot"] if kind == "mention" else [],
                     quote=previous.msg_id if kind == "quote" else "")
    last = message(dag, "a", "看看这条路", image=True)
    plan, result = route(dag, [first, second, direct, last])
    assert plan.background_items == [first, second] and plan.target_items == [direct, last]
    assert plan.image_attachments == last.image_attachments
    assert result.bot_is_addressee and plan.has_direct_anchor


def test_unrelated_questions_keep_speaker_labels_and_peer_caption_is_observed_separately():
    dag = ConversationDAG(ROOM)
    message(dag, "b", "我昨天去过", name="小禾")
    before = message(dag, "c", "有人想去成都吗？")
    peer = message(dag, "a", "小禾，你的导航正常吗？", image=True)
    after = message(dag, "d", "今晚哪里有夜市？")
    plan, result = route(dag, [before, peer, after])
    assert plan.multi_speaker_ambient and plan.target_items == [before, after]
    assert plan.consolidated_text == "[c]: 有人想去成都吗？\n[d]: 今晚哪里有夜市？"
    assert not plan.image_attachments and not result.addressee_ids
    edge = dag.nodes[peer.msg_id].metadata["recipient_edge"]
    assert edge["to"] == ("b",) and not edge["active"]


def test_no_peer_call_from_duplicate_names_forwarded_content_or_private_room():
    dag = ConversationDAG(ROOM)
    message(dag, "b", "你好", name="小禾")
    forwarded = message(dag, "a", "小禾，看看这个", image=True, forwarded=True)
    assert not calls_peer(dag, dag.nodes[forwarded.msg_id], "bot", NAMES)
    message(dag, "c", "你好", name="小禾")
    caption = message(dag, "a", "小禾，看看这个", image=True)
    assert not calls_peer(dag, dag.nodes[caption.msg_id], "bot", NAMES)
    first = message(dag, "a", "发给他", at=["b"])
    second = message(dag, "a", "请帮我看看")
    plan, _ = route(dag, [first, second], private=True)
    assert plan.target_items == [first, second]
