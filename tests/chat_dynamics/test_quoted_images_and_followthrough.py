"""Scoped regressions for picture provenance, empty mentions, local lore and multi-bubble delivery."""

import asyncio
import sys
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import ConversationNode, CoreConfig, RoutingResult
from chat_dynamics.sdk import ReplyContext, register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler, delivery_control, turn_input, vision_focus, vision_route
from chat_dynamics.services.context_budget import select_blocks
from chat_dynamics.services.image_context import prepare_reply_image_context
from chat_dynamics.services.local_tasks import QWEN
from chat_dynamics.services.tool_profiles import predict_prefetch_tier, select_context_tier
from chat_dynamics.store import CoreSessionStore, RecentImageStore

ROUTE = dict(vision_provider=QWEN, media_privacy_strict=False, media_understand_reply_enabled=True)
ROOM = "test:GroupMessage:one"


def context(question="这个可爱吗？", **fields):
    c = ReplyContext(ROOM, "one", "a", question, "u", "友")
    c.extra.update(routing={"explicit_mention": True}, _vision_tuning=ROUTE, **fields)
    return c


def attach(c, node=None, store=None, other=None):
    n = ConversationNode("ask", "u", "友", c.trigger_text, 200, topic_id="t", reply_to_id="pic")
    nodes = {"ask": n}
    if node:
        nodes["pic"] = node
    if other:
        nodes["older"] = other
    prepare_reply_image_context(
        c, dag=NS(nodes=nodes, topics={}), node=n, routing=RoutingResult(topic_id="t"), image_store=store, runtime_tuning=ROUTE
    )
    return c.extra["_image_context"]


@pytest.mark.parametrize("include_node", [True, False])
@pytest.mark.parametrize("question", ["这个可爱吗？", "猜一下我在吃什么药", "我在吃啥药？", "喜欢这个吗？", "这个可爱不", "这盒药叫啥"])
def test_repeated_quote_different_filenames_once(tmp_path, include_node, question):
    async def run():
        store = RecentImageStore(tmp_path / "image.db")
        try:
            for i, ts in enumerate((160.0, 190.0)):
                p = tmp_path / f"host-cache-{i}.png"
                p.write_bytes(b"same-photo")
                store.record_message_images(
                    umo=ROOM,
                    msg_id="pic",
                    user_id="author",
                    sender_name="a",
                    attachments=[{"file_path": str(p)}],
                    timestamp=ts,
                    schedule_download=False,
                )
            first, second = store.get_by_msg_id(ROOM, "pic")
            assert first["image_id"] != second["image_id"]
            quoted = ConversationNode("pic", "author", "a", "[图片]", 160.0, topic_id="t", metadata={"image_attachments": [first]})
            c = context(question, reply_image_attachments=[second])
            image = attach(c, quoted if include_node else None, store)
            assert image["attached_count"] == 1 and image["quoted_anchors"] == ["#1"]
            assert not image["text_takes_priority"] and not image["has_inspectable"]
            assert c.extra["image_attachments"][0]["file_path"] == second["file_path"]
        finally:
            await store.aclose()

    asyncio.run(run())


def test_cached_batch_preserves_two_real_photos():
    rows = [{"msg_id": "pic", "image_id": f"id{i}", "timestamp": i // 2 + 100, "file_path": f"{i}.png"} for i in range(4)]
    store = NS(list_recent=lambda *a, **k: rows[::-1], get_by_msg_id=lambda *a: rows)
    c = context("对比这两张图片")
    ic = attach(c, store=store)
    assert ic["attached_count"] == 2 and ic["quoted_anchors"] == ["#1", "#2"]
    assert [x["file_path"] for x in c.extra["image_attachments"]] == ["2.png", "3.png"]


def test_quoted_album_after_restart_keeps_all_originals():
    rows = [{"msg_id": "pic", "image_id": f"id{i}", "timestamp": i // 2 + 100, "file_path": f"{i}.png"} for i in range(3)]
    store = NS(list_recent=lambda *a, **k: rows[::-1], get_by_msg_id=lambda *a: rows)
    c = context("对比这两张图片", reply_image_attachments=[rows[2]])
    assert attach(c, store=store)["quoted_anchors"] == ["#1", "#2"]
    assert [x["file_path"] for x in c.extra["image_attachments"]] == ["0.png", "1.png"]


def test_current_plus_quote_and_old_topic():
    old = ConversationNode(
        "pic", "x", "s", "[图片]", 170, topic_id="t", metadata={"image_attachments": [{"file_path": "old-path.jpg"}]}
    )
    older = ConversationNode(
        "older", "x", "s", "[图片]", 160, topic_id="t", metadata={"image_attachments": [{"file_path": "earlier.jpg"}]}
    )
    c = context(
        "对比这两张图片", image_attachments=[{"file_path": "current.png"}], reply_image_attachments=[{"file_path": "recent.jpg"}]
    )
    c.history = [{"id": "older"}, {"id": "pic"}]
    ic = attach(c, old, other=older)
    assert ic["current_anchors"] == ["#2"] and ic["quoted_anchors"] == ["#1"]
    assert [x["file_path"] for x in c.extra["image_attachments"]] == ["recent.jpg", "current.png"]


def test_dont_reimport_original_as_history():
    node = ConversationNode(
        "pic", "u", "友", "[图片]", 181, topic_id="t", metadata={"image_attachments": [{"file_path": "original.jpg"}]}
    )
    c = context("和前一张图相比有什么不同？", reply_image_attachments=[{"file_path": "copy.jpg"}])
    c.history = [{"id": "pic"}]
    ic = attach(c, node)
    assert ic["attached_count"] == 1 and not ic["available_by_msg"] and not ic["has_inspectable"]


def test_preserve_complete_album_with_partial_quote_preview():
    original = [{"file_path": "photo1.jpg"}, {"file_path": "photo2.jpg"}]
    node = ConversationNode("pic", "a", "甲", "[图片][图片]", 192, metadata={"image_attachments": original})
    c = context("看看这两张图", reply_image_attachments=[{"file_path": "preview.jpg"}])
    assert attach(c, node)["quoted_anchors"] == ["#1", "#2"]
    assert [x["file_path"] for x in c.extra["image_attachments"]] == ["photo1.jpg", "photo2.jpg"]


def test_blocked_quote_never_restored():
    node = ConversationNode("pic", "a", "甲", "[图片]", 181, metadata={"image_blocked": True})
    c = context(reply_image_attachments=[{"file_path": "missing.jpg"}])
    assert attach(c, node) == {"blocked": True} and not c.extra["image_attachments"]


def test_quote_does_not_accept_mismatched_umo_or_message():
    rows = [
        {"umo": "other:GroupMessage:one", "msg_id": "pic", "image_id": "x", "file_path": "wrong-room.png"},
        {"umo": ROOM, "msg_id": "other", "image_id": "y", "file_path": "wrong-msg.png"},
    ]
    store = NS(list_recent=lambda *a, **k: [], get_by_msg_id=lambda *a: rows)
    c = context(reply_image_attachments=rows)
    assert not attach(c, store=store)["attached_count"]
    assert not c.extra["image_attachments"]


@pytest.mark.parametrize(
    "raw",
    [
        "药名不清楚",
        "盐酸某某片",
        "通用名称：建议立即服用药片",
        "这里是感冒药，剂量325。",
        "通用名称：维生素片\n每日三片",
        "通用名称：猜测有药片",
        "通用名称：推测某某片",
        "通用名称：可能是白玉片",
        "通用名称：疑似青石片",
        "通用名称：似乎是绿松胶囊",
        "通用名称：估计是白玉片",
    ],
)
def test_medication_not_reconstructed(raw):
    assert not vision_focus.read_label_name(raw)


@pytest.mark.parametrize(
    "replies,expected,expected_calls",
    [
        (["未见完整药名"], "不敢猜", 1),
        (["通用名称：青石片", "未见完整药名"], "不敢猜", 2),
        (["药品名称：青石片", "通用名称：白玉片"], "不敢猜", 2),
        (["药品名称：青石片", "通用名称：青石片"], "青石片", 2),
        ([""], "没看清图", 1),
    ],
)
def test_read_only_medicine_label(replies, expected, expected_calls):
    calls = []

    async def query(refs, prompt, system, *, task):
        assert refs == ["med.jpg"] and "青石片" not in prompt + system and "325" not in prompt + system
        calls.append(task)
        return replies[len(calls) - 1]

    c = context("安安猜一下我在吃什么药", reply_image_attachments=[{"file_path": "med.jpg"}])
    attach(c)
    out, _ = asyncio.run(vision_route.prepare(c, NS(query=query, enabled=True, handles=set()), ["med.jpg"], "角色", "325"))
    assert expected in out and len(calls) == expected_calls


@pytest.mark.parametrize(
    "words",
    [
        "别说了",
        "先停一下我想换个话题。",
        "停",
        "先别继续说了",
        "不要再发了",
        "打住！",
        "别讲了，谢谢",
        "别回了",
        "安安，别再提了",
        "不要继续",
        "请停止回复",
        "闭嘴",
        "后面不用发了",
        "先停。",
        "先别发了",
        "别往下说了",
        "请你不要继续发了",
        "安安，停一下，我先确认",
        "停止生成",
        "不用再回复了哦",
        "能不能先别发了？",
        "不要继续讲了好吗",
        "你先别再回了可以吗？",
    ],
)
def test_user_stop(words):
    assert turn_input.explicit_stop(words, ["安安"])


@pytest.mark.parametrize(
    "words",
    [
        "别停",
        "我没叫你停",
        "继续",
        "别说了是什么意思",
        "换个话题",
        "今天停电了",
        "停不下来",
        "我改成五点了",
        "她说别再说了",
        "我不是让你别说了",
        "翻译“别说了”",
        "先不说这个，问个事",
        "你别说，还真挺可爱",
        "别说，我也这么想",
        "先停一下？",
        "停了，刚才下雨了",
        "别停啊，说完",
        "我说的是“停一下”这句话",
        "别闹了哈哈哈",
        "别说了，继续说吧",
        "你继续说",
        "你别停啊",
        "别说了这三个字怎么读",
        "是啊",
        "哈哈",
        "？",
        "[引用消息(小七: 停 MSG_ID:123)] 继续",
    ],
)
def test_non_stop(words):
    assert not turn_input.explicit_stop(words, ["安安"])


@pytest.mark.parametrize("received", [True, False])
@pytest.mark.parametrize("private", [True, False])
def test_barge_in_during_dispatch_needs_explicit_stop(private, received):
    s = NS(_active_deliveries={})
    d, keys = delivery_control.register_active_delivery(
        s, umo=ROOM, target_speakers={"me"}, is_private=private, can_barge_in_pre_send=True
    )
    try:
        d.dispatch_started = True
        d.sent_any = received
        for sender, t in [("me", "哈哈"), ("me", "换个话题"), ("me", "我说错了"), ("other", "停")]:
            assert not delivery_control.trigger_user_barge_in(s, umo=ROOM, user_id=sender, is_private=private, incoming_text=t)
            assert not d.cancel_ev.is_set()
        assert delivery_control.trigger_user_barge_in(s, umo=ROOM, user_id="me", is_private=private, incoming_text="别说了")
        assert d.cancel_ev.is_set()
    finally:
        delivery_control.unregister_active_delivery(s, d, keys)


@pytest.mark.parametrize("after_receipt", [True, False])
@pytest.mark.parametrize(
    "who,words,tail",
    [
        ("u", "好像不是这样", True),
        ("u", "换个话题", True),
        ("u", "别停", True),
        ("u", "先停一下我想换个话题。", False),
        ("u", "不要再发了", False),
        ("u", "别说了", False),
        ("u", "别说了是什么意思", True),
        ("b", "别再说了", True),
    ],
)
def test_real_scheduler_keeps_tail_and_receipts(tmp_path, who, words, tail, after_receipt):
    async def scenario():
        reset_hub()
        handle = register_extension("chat_dynamics", "2.0.0", title="Core", official=True)
        spy = register_extension("tail_spy", "1", title="Spy")
        events = []
        sent = []
        observed = []
        spy.on("after_reply_sent", lambda e: events.append(e))
        store = CoreSessionStore(tmp_path / "tail.db")
        store.init()

        async def generate(*args, **kw):
            return "这是第一段的完整内容。\n\n中间这段也得交代清楚。\n\n最后一段留在这里。"

        async def interject():
            delivery = next(iter(scheduler._active_deliveries[(ROOM, "u")]))
            observed.append(delivery.sent_any)
            await scheduler.ingest_message(
                umo=ROOM, group_id="one", user_id=who, sender_name="群友", text=words, msg_id="second", bot_id="bot"
            )

        async def send(umo, group, text, meta):
            sent.append(text)
            if len(sent) == 1 and not after_receipt:
                await interject()
            return [str(200 + len(sent))]

        async def fast(seconds):
            if len(sent) == 1 and after_receipt and not observed:
                await interject()
            await asyncio.sleep(0)

        scheduler = CoreDialogueScheduler(
            handle=handle,
            config=CoreConfig(enable=True, takeover_all=True, debounce_seconds=2),
            store=store,
            segment_sender=send,
            reply_generator=generate,
            sleep_fn=fast,
        )
        scheduler.pacer.configure(base_thinking_delay=0.0, min_typing_delay=0.0, max_typing_delay=0.0, min_opening_floor=0.0)
        try:
            await scheduler.ingest_message(
                umo=ROOM,
                group_id="one",
                user_id="u",
                sender_name="群友",
                text="说详细点？",
                msg_id="first",
                mentioned_users=["bot"],
                bot_id="bot",
                immediate=True,
            )
            assert observed == [after_receipt]
            assert "第一段" in sent[0] and ("最后一段" in "".join(sent)) == tail
            assert (len(sent) > 1) == tail
            assert len(events) == 1 and events[0].reply_text == "\n".join(sent)
            assert len(events[0].metadata["platform_msg_ids"]) == len(sent)
        finally:
            await scheduler.close()
            spy.dispose()
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["木澄纱和", "西原景", "冰上梅露露", "城崎诺亚"])
def test_short_named_question_uses_current_worldbook(name):
    raw = f"[引用消息(朋友: 不知道。 MSG_ID:123)] {name}是谁啊"
    question = turn_input.sender_words(raw, "123")
    assert question == name + "是谁啊" and turn_input.sender_words(raw, "42") == raw
    common = dict(is_private=False, trigger_text=question, reply_text="不知道。")
    assert predict_prefetch_tier(is_direct=True, **common) == "standard"
    assert select_context_tier(action="reply", state="casual", length="normal", **common) == "standard"
    c = context(question, context_tier="standard", tool_profile="lean")
    c.add_block("member_impression", "x" * 2000)
    c.add_block("worldbook", "公开印象 " + name + " 喜欢安静的画室。")
    assert any(tag == "worldbook" and name in value for tag, value in select_blocks(c))
    assert not turn_input.named_person_question("你是谁？")


def test_early_mention_uses_temporary_scope_only(monkeypatch):
    class Snapshot(dict):
        pass

    shared = {"empty_mention_waiting": True, "empty_mention_waiting_need_reply": True}
    tmp = NS(umo=ROOM, active=True, config=Snapshot(platform_settings=shared))
    monkeypatch.setitem(sys.modules, "astrbot.core.config.runtime", NS(current_message_config=NS(get=lambda: tmp)))
    monkeypatch.setitem(sys.modules, "astrbot.core.config.snapshot", NS(AstrBotConfigSnapshot=Snapshot))
    ev = NS(get_group_id=lambda: "one", get_sender_id=lambda: "u", get_self_id=lambda: "bot", unified_msg_origin=ROOM)
    at = type("At", (), {"qq": "bot"})()
    plain = type("Plain", (), {"text": "问个问题"})()
    ev.get_messages = lambda: [at, plain]
    sched = NS(config=NS(is_scope_enabled=lambda g, is_private: True), is_shadow_mode_for=lambda gid: False)
    turn_input.quiet_empty_mention(sched, ev)
    assert tmp.config["platform_settings"] is shared
    ev.get_messages = lambda: [at]
    tmp.umo = "another"
    turn_input.quiet_empty_mention(sched, ev)
    assert tmp.config["platform_settings"] is shared
    tmp.umo = ROOM
    sched.is_shadow_mode_for = lambda gid: True
    turn_input.quiet_empty_mention(sched, ev)
    assert tmp.config["platform_settings"] is shared
    sched.is_shadow_mode_for = lambda gid: False
    turn_input.quiet_empty_mention(sched, ev)
    assert tmp.config["platform_settings"] == dict(shared, empty_mention_waiting_need_reply=False)
    assert shared["empty_mention_waiting_need_reply"]


@pytest.mark.parametrize("msg", [
    "你是谁？", "我到底是谁", "那个是谁", "你知道吗", "你知道今天吃什么吗", "说说今天的天气",
    "不知道该聊什么", "我不知道她是谁", "讲讲今天", "你认识我吗", "你认识他吗", "介绍一下自己",
    "她说“梅露露是谁”", "她说，梅露露是谁", "[引用消息(小七: 梅露露是谁 MSG_ID:123)] 继续", "翻译城崎诺亚是谁",
    "/介绍一下梅露露", "https://example.org/谁是城崎诺亚", "你知道我是谁吗",
])
def test_no_lookup_for_generic_or_reported_words(msg):
    assert not turn_input.named_person_question(msg)


@pytest.mark.parametrize("msg", [
    "冰上梅露露是谁啊", "城崎诺亚是哪一位", "谁是诺亚", "你还认识城崎诺亚吗", "你知道冰上梅露露是谁吗",
    "你认识梅露露吗？", "请问，冰上梅露露是什么人", "介绍一下城崎诺亚", "梅露露你认识吗？",
])
def test_name_variants(msg):
    assert turn_input.named_person_question(msg)
