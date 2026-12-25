"""Image provenance across coalescing, exact quotes and an empty post-restart DAG."""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.models import ConversationNode, RoutingResult
from chat_dynamics.sdk import ReplyContext
from chat_dynamics.services import astra_vision, vision_route
from chat_dynamics.services.host_adapter import extract_image_urls, generate_host_reply
from chat_dynamics.services.image_context import prepare_reply_image_context
from chat_dynamics.services.local_tasks import MODEL, QWEN
from chat_dynamics.store import RecentImageStore

ROOM = "夏目安安:GroupMessage:g"
LOCAL = dict(vision_provider=QWEN, media_privacy_strict=False, media_understand_reply_enabled=True)
ASTRA = dict(LOCAL, vision_provider=astra_vision.PROVIDER, astra_vision_scope="groups")


def image(name, **extras):
    return dict(file_path=f"{name}.png", **extras)


def past(mid="old", *, user="a", photos=None, stamp=90, topic="t"):
    return ConversationNode(mid, user, user, "[图片]", stamp, topic_id=topic,
                            metadata={"image_attachments": photos if photos is not None else [image("red")]})


def prepare(text, *, current=(), chain=(), reply="", preview="[图片]", nodes=(), store=None, tuning=LOCAL, **extra):
    ctx = ReplyContext(ROOM, "g", "p", text, "a", "A", history=[{"id": n.msg_id, "text": n.text} for n in nodes])
    ctx.extra.update(_cached_persona_prompt="回答所问", routing={"explicit_mention": True}, _vision_tuning=tuning,
                     image_attachments=list(current), reply_image_attachments=list(chain), reply_to_id=reply,
                     reply_text=preview if reply else "", **extra)
    ask = ConversationNode("ask", "a", "A", text, 100, topic_id="t", reply_to_id=reply)
    dag = NS(nodes={n.msg_id: n for n in (*nodes, ask)}, topics={})
    prepare_reply_image_context(ctx, dag=dag, node=ask, routing=RoutingResult(topic_id="t"),
                                image_store=store, runtime_tuning=tuning)
    return ctx


def selected(ctx):
    return vision_route.choose_images(ctx, extract_image_urls(ctx.extra["image_attachments"]))[0]


def run(ctx, calls):
    provider = NS(provider_config=dict(id=QWEN, model=MODEL, modalities=["text", "image"],
                                       api_base="http://127.0.0.1:8085/v1"))

    async def chat(prompt, **kw):
        calls.append(kw)
        return "已核对"

    host = NS(get_provider_by_id=lambda _: provider, tool_loop_agent=lambda **kw: pytest.fail("unexpected agent"))
    return asyncio.run(generate_host_reply(host, NS(chat=chat), ctx, configured_provider_id=QWEN))


@pytest.mark.parametrize("tuning", [LOCAL, ASTRA])
@pytest.mark.parametrize("text", ["我引用的这张图片是什么颜色？", "引用的图上写了什么？", "这张图片是什么颜色？"])
def test_v02_expired_quote_cannot_be_filled_by_another_image(tuning, text):
    red = image("red", msg_id="old", user_id="a", image_id="stale", timestamp=90, umo=ROOM)
    wrong = [image("wrong-room", umo="other", msg_id="gone"), image("wrong-id", msg_id="unrelated")]
    store = NS(list_recent=lambda *a, **k: [red], get_by_msg_id=lambda *a: wrong)
    for nodes in ((), (past(),)):
        ctx = prepare(text, reply="gone", chain=wrong, nodes=nodes, store=store, tuning=tuning, reply_sender_id="b")
        assert not selected(ctx) and not ctx.extra["_image_context"].get("has_inspectable")
        calls = []
        assert "再发" in run(ctx, calls)
        assert not calls and not vision_route.allowed(ctx, tuning)


def test_v02_explicit_target_wins_over_an_incidental_new_attachment():
    question = "我引用的这张图片是什么颜色？"
    ctx = prepare(question, reply="pic", current=[image("green")], nodes=[past()])
    calls = []
    assert "再发" in run(ctx, calls) and not calls
    ctx = prepare(question, reply="pic", current=[image("green")], nodes=[past(), past("pic", photos=[image("blue")])])
    assert selected(ctx) == ["blue.png"]
    assert run(ctx, calls) == "已核对" and calls[0]["image_urls"] == ["blue.png"]


def test_v02_quote_only_comparison_does_not_fill_an_incomplete_album():
    ctx = prepare("引用的这两张截图有什么区别？", chain=[image("blue")], reply="pic", nodes=[past()])
    assert selected(ctx) == ["blue.png"]
    calls = []
    assert "只找到1张" in run(ctx, calls) and not calls


def test_v02_only_same_message_cache_can_restore_an_unavailable_preview():
    blue = image("blue", msg_id="pic", user_id="b", image_id="actual", timestamp=92, umo=ROOM)
    store = NS(list_recent=lambda *a, **k: [blue], get_by_msg_id=lambda umo, mid: [blue] if (umo, mid) == (ROOM, "pic") else [])
    ctx = prepare("引用的这张图是什么颜色？", reply="pic", nodes=[past(), past("pic", user="b", photos=[])],
                  store=store, reply_sender_id="b")
    assert selected(ctx) == ["blue.png"]
    assert selected(prepare("刚才那张图上写了什么", reply="words", preview="一句话", nodes=[past()])) == ["red.png"]
    assert selected(prepare("我刚发的截图上写的是什么", reply="gone", current=[image("green")])) == ["green.png"]


def test_v02_image_id_alone_cannot_rebind_a_quote_to_another_message(tmp_path):
    path = tmp_path / "red.png"
    path.write_bytes(b"older image")
    cached = dict(file_path=str(path), msg_id="old", user_id="a", image_id="shared", timestamp=90, umo=ROOM)
    store = NS(list_recent=lambda *a, **k: [cached], get_by_msg_id=lambda *a: [])
    ctx = prepare("我引用的图片什么颜色？", reply="pic", reply_sender_id="b",
                  chain=[{"image_id": "shared", "msg_id": "pic"}], store=store)
    calls = []
    assert not selected(ctx) and "再发" in run(ctx, calls) and not calls


def test_v02_no_id_on_a_broken_quote_does_not_authorize_history():
    ctx = prepare("我引用的这张图是什么颜色？", nodes=[past()], reply_to_text="[图片]")
    calls = []
    assert not selected(ctx) and "再发" in run(ctx, calls) and not calls


def test_v02_private_and_ambient_missing_quote_never_call_a_provider():
    for flags, token in (({"is_private": True}, "再发"), ({"_vision_ambient": True}, "[SKIP]")):
        ctx = prepare("引用的图片是什么颜色？", reply="gone", nodes=[past()], **flags)
        calls = []
        assert token in run(ctx, calls) and not calls


@pytest.mark.parametrize("question", ["对比这两张图", "这张图是什么颜色"])
def test_v07_coalesced_original_and_host_copy_count_once(question):
    old = image("original", image_id="source", msg_id="pic")
    copy = image("copy", image_id="preview", msg_id="pic")
    ctx = prepare(question, current=[old], chain=[copy], reply="pic", nodes=[past("pic", photos=[old])])
    calls = []
    assert selected(ctx) == ["copy.png"]
    assert not ctx.extra["_image_context"]["has_inspectable"]
    if "对比" in question:
        assert "只找到1张" in run(ctx, calls) and not calls
    else:
        assert run(ctx, calls) == "已核对" and calls[0]["image_urls"] == ["copy.png"]


@pytest.mark.parametrize("preview", [[image("thumb")], [image("red-copy"), image("blue-copy")]])
def test_v07_preserve_all_distinct_members_of_quoted_album(preview):
    originals = [image("red"), image("blue")]
    ctx = prepare("对比这三张图", current=[*originals, image("green")], chain=preview,
                  reply="pic", nodes=[past("pic", photos=originals)])
    expected = originals if len(preview) == 1 else preview
    assert selected(ctx) == [item["file_path"] for item in expected] + ["green.png"]


def test_v07_original_and_copy_with_same_message_id_survive_dag_eviction_as_one():
    original = image("original", msg_id="pic", image_id="one")
    copy = image("copy", msg_id="pic", image_id="two")
    ctx = prepare("比较这两张截图", reply="pic", current=[original], chain=[copy])
    assert selected(ctx) == ["copy.png"]
    calls = []
    assert "只找到1张" in run(ctx, calls) and not calls


@pytest.mark.parametrize("legacy", [False, True])
def test_v08_restart_preserves_album_order_and_selects_last_member(tmp_path, legacy):
    path = tmp_path / "recent.db"
    if legacy:
        connection = sqlite3.connect(path)
        try:
            connection.execute("""CREATE TABLE recent_images(
                image_id TEXT PRIMARY KEY, umo TEXT, msg_id TEXT, user_id TEXT, sender_name TEXT, topic_id TEXT,
                source_url TEXT, file_path TEXT, sha256 TEXT, created_at REAL)""")
            connection.executemany("INSERT INTO recent_images VALUES(?,?,'album','a','A','t','',?,'',90)",
                                   [("z", ROOM, "red.png"), ("a", ROOM, "blue.png")])
            connection.commit()
        finally:
            connection.close()
    store = RecentImageStore(path)
    try:
        if not legacy:
            store.record_message_images(umo=ROOM, msg_id="album", user_id="a", sender_name="A", timestamp=90,
                                        attachments=[image("red", image_id="z"), image("blue", image_id="a")],
                                        schedule_download=False)
        store.record_message_images(umo=ROOM, msg_id="older", user_id="a", sender_name="A", timestamp=85,
                                    attachments=[image("older")], schedule_download=False)
        store.record_message_images(umo=ROOM, msg_id="album", user_id="a", sender_name="A", timestamp=95,
                                    attachments=[image("partial-preview")], schedule_download=False)
    finally:
        asyncio.run(store.aclose())
    store = RecentImageStore(path)
    try:
        assert selected(prepare("刚才两张截图有什么区别？", store=store)) == ["red.png", "blue.png"]
        assert selected(prepare("上一张图是什么？", store=store)) == ["blue.png"]
        assert selected(prepare("引用的两张图有什么区别？", store=store, reply="album")) == ["red.png", "blue.png"]
        album = store.get_by_msg_id(ROOM, "album")
        assert [row["attachment_index"] for row in album] == [0, 1, 0]
        assert [row["file_path"] for row in store.list_recent(ROOM, limit=2)] == ["partial-preview.png", "blue.png"]
    finally:
        asyncio.run(store.aclose())


@pytest.mark.parametrize("tuning", [LOCAL, ASTRA])
def test_v09_explicit_three_image_request_fills_one_slot_only(tuning):
    args = dict(current=[image("green")], chain=[image("blue")], reply="pic",
                nodes=[past("other", stamp=78, photos=[image("yellow")]), past(),
                       past("pic", user="b", photos=[image("original-blue")])], tuning=tuning)
    ctx = prepare("对比这三张图，哪张清楚？", **args)
    assert selected(ctx) == ["red.png", "blue.png", "green.png"]
    assert not ctx.extra["_image_context"]["has_inspectable"]
    if tuning is LOCAL:
        calls = []
        assert run(ctx, calls) == "已核对" and calls[0]["image_urls"] == selected(ctx)
    for question in ("对比这两张图", "对比这张和引用的图", "这张图和上一张有什么区别"):
        assert selected(prepare(question, **args)) == ["blue.png", "green.png"]
    assert selected(prepare("当前图、引用图加上一张旧图，这三张哪张清楚？", **args)) == ["red.png", "blue.png", "green.png"]


def test_v09_count_never_bypasses_sender_privacy_or_the_configured_limit():
    args = dict(current=[image("green")], chain=[image("blue")], reply="pic")
    for tuning, old in ((ASTRA, past(user="other")), (dict(LOCAL, max_context_images=2), past())):
        ctx = prepare("对比这三张图", nodes=[old], tuning=tuning, **args)
        assert selected(ctx) == ["blue.png", "green.png"]
        calls = []
        assert "只找到2张" in run(ctx, calls) and not calls
