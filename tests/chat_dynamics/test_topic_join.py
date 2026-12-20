"""Guard the difference between a message ID, a discussion, a speaker and a platform reply."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import recipient_route as rr
from chat_dynamics.services import threadlm_route as tl
from chat_dynamics.services.graph import ConversationDAG, ConversationRouter
from chat_dynamics.services.recipient_candidates import EDGE
from chat_dynamics.services.topic_history import select_history

ROOM = "local:GroupMessage:room"


def add(dag, key, uid, text, ts, *, meta=None, reply="", mentions=(), active=True):
    n = dag.add_message(
        msg_id=key,
        user_id=uid,
        sender_name=uid,
        text=text,
        timestamp=ts,
        metadata=meta,
        is_bot=uid == "bot",
        reply_to_id=reply,
        mentioned_users=list(mentions),
    )
    if active:
        dag.assign_topic(n, n.msg_id)
        if not (meta or {}).get("image_attachments"):
            dag.threads.record(n)
    return n


def sample(text="是不是有点太早了", *, previous="我打算明早就出发", middle="sticker", delay=12, other="", scope=ROOM):
    dag = ConversationDAG(scope)
    anchor = add(dag, "a", "u", previous, 100)
    if middle:
        attrs = {"image_attachments": [{}], "is_sticker": middle == "sticker"}
        add(dag, "s", "u", "[图片]", 107, meta=attrs)
    if other:
        add(dag, "other", "v", other, 108)
    n = add(dag, "m", "u", text, 100 + delay, active=False)
    return dag, anchor, n


def plan(dag, n, **kwargs):
    router = ConversationRouter()
    router.threadlm_enabled = kwargs.get("enabled", True)
    sess = NS(dag=dag, bot_id="bot", group_id="room", is_private=kwargs.get("private", False))
    batch = NS(multi_speaker_ambient=False, background_items=[], merged_msg_ids=set(), image_attachments=[])
    owner = NS(router=router, config=NS(bot_names=["安安"], routing_backend="rerank"))
    base, cs, h = router.route_deterministic(dag, n, bot_id="bot", bot_names=("安安",))
    p = rr.prepare_turn(owner, sess, n, batch, base)
    return NS(sess=sess, n=n, dag=dag, p=p, router=router, cs=cs, h=h, base=base)


def run(c, *, mutate=None):
    class Rank:
        async def rerank(self, query, documents, **kw):
            return [{"index": i, "relevance_score": 0.03} for i, _ in enumerate(documents)]

    n = c.n
    result = asyncio.run(
        c.router.attribute_out_of_lock(
            base=c.base,
            text=n.text,
            author_id=n.user_id,
            bot_id="bot",
            candidates=c.cs,
            history=c.h,
            backend="rerank",
            llm=Rank(),
            recipients=c.p,
            umo=c.dag.umo,
        )
    )
    if mutate:
        mutate(c, result)
    rt = rr.commit(c.dag, n, result, c.p, now=n.timestamp + 1)
    if rt.topic_id:
        c.dag.assign_topic(n, rt.topic_id)
    c.dag.threads.commit(n, rt, bot_id="bot", allow=True)
    return rt


@pytest.fixture(scope="module", autouse=True)
def warm():
    tl._model()


def test_group_fragment_across_one_sticker_does_not_duplicate_or_promote_media():
    d, a, n = sample()
    c = plan(d, n)
    assert [row["id"] for row in c.cs] == ["a"]
    r = run(c)
    assert r.topic_id == a.topic_id and r.trace["stage"] == "topic_join"
    assert r.trace["topic_link"] == {"kind": "fragment", "parent": "a", "via": ["s"]}
    assert not n.reply_to_id and not n.parent_ids and not r.addressee_ids
    assert not r.ongoing_bot_thread and not r.bot_is_addressee and not n.metadata[EDGE]["active"]
    assert not d.nodes["s"].parent_ids and d.nodes["s"].topic_id == "s"
    assert [row["id"] for row in select_history([], d, r, n.msg_id, "u", 4)] == ["a"]
    assert rr.recipient_summary(c.sess, n)["topic_link"] == r.trace["topic_link"]
    c.sess.is_private = True
    assert rr.recipient_summary(c.sess, n) == {}


@pytest.mark.parametrize(
    "text",
    ["是不是太快了？", "会不会有点贵呀", "补充一下，我说的是周日", "我的意思是下周", "有点太早了吧", "准确来说是后天"],
)
def test_dependent_self_followup(text):
    d, a, n = sample(text, middle="")
    r = run(plan(d, n))
    assert r.topic_id == a.topic_id and not r.addressee_ids and not r.bot_is_addressee
    assert r.trace["topic_link"]["parent"] == "a"
    assert not n.parent_ids


@pytest.mark.parametrize(
    "text",
    [
        "今天打游戏吗",
        "你现在在哪里",
        "是不是有人忘了拿外卖？",
        "我显卡坏了",
        "换个话题",
        "别再回了",
        "真的",
        "any",
        "大家在干嘛",
        "谢谢",
        "http://test.invalid",
        "我明天买牛肉",
    ],
)
def test_no_same_author_or_proximity_shortcut(text):
    d, a, n = sample(text)
    assert "topic_link" not in run(plan(d, n)).trace


@pytest.mark.parametrize(
    "change",
    [
        "quote",
        "other",
        "picture",
        "late",
        "command",
        "name",
        "bot",
        "closed",
        "sticker_gone",
        "only_same_actor",
        "forward",
        "self_at",
        "old_at",
        "deleted",
        "different_author",
        "other_scope",
        "disabled",
        "private",
        "old_direct",
        "competing",
    ],
)
def test_breaks_and_switches_never_inherit(change):
    d, a, n = sample(
        delay=35 if change == "late" else 12,
        other="我也来讲点事情" if change == "other" else "",
        middle="photo" if change == "picture" else "sticker",
        scope="p:FriendMessage:room" if change == "other_scope" else ROOM,
    )
    if change == "quote":
        n.reply_to_id = "unknown"
    elif change == "command":
        n.text = "换个话题，是不是太早了"
    elif change == "name":
        n.text = "安安，是不是太早了"
    elif change == "bot":
        a.is_bot = True
    elif change == "closed":
        d.threads.close("a", 108)
    elif change == "sticker_gone":
        d.nodes["s"].metadata["recalled"] = True
    elif change == "only_same_actor":
        a.text = "啊"
    elif change == "forward":
        n.metadata["is_forward"] = True
    elif change == "self_at":
        n.mentioned_users = ["u"]
    elif change == "old_at":
        a.mentioned_users = ["x"]
    elif change == "old_direct":
        a.metadata[EDGE] = {"to": ("x",), "active": False}
    elif change == "deleted":
        a.metadata["deleted"] = True
    elif change == "different_author":
        d.nodes["s"].user_id = "x"
    elif change == "competing":
        add(d, "late", "x", "我来回答", 106)
    p = plan(d, n, enabled=change != "disabled", private=change == "private")
    if change == "private":
        assert p.p is None
    assert not p.p or not p.p.topic_anchor
    assert "topic_link" not in run(p).trace


@pytest.mark.parametrize(
    "change",
    ["recall", "hidden", "switch", "stale", "speaker", "unknown", "strong", "closed", "late", "interruption", "media"],
)
def test_commit_rechecks_the_specific_anchor(change):
    d, a, n = sample()
    c = plan(d, n)
    assert c.p.topic_anchor

    def alter(c, r):
        if change == "recall":
            a.metadata["recalled"] = True
        if change == "hidden":
            d.nodes["s"].metadata["hidden"] = True
        if change == "switch":
            a.text = "新的话题"
        if change == "speaker":
            a.user_id = "v"
        if change == "unknown":
            n.mentioned_users = ["another"]
        if change == "strong":
            r.topic_id = "verified"
            r.topic_confidence = 0.93
        if change == "closed":
            d.threads.close("a", 110)
        if change == "late":
            add(d, "mid", "x", "已经插话了", 110)
        if change == "interruption":
            d.nodes["s"].metadata["is_sticker"] = False
        if change == "stale":
            c.p.rank = "error"
        if change == "media":
            n.metadata["image_attachments"] = [{}]

    assert "topic_link" not in run(c, mutate=alter).trace


@pytest.mark.parametrize(
    ("text", "expected"), [("九点半", "time"), ("两千六，二手的", "price"), ("明早八点", "time"), ("2500元", "price")]
)
def test_different_questions_get_their_own_answers(text, expected):
    d = ConversationDAG(ROOM)
    add(d, "time", "u", "明天几点出发？", 100)
    add(d, "price", "v", "你显卡买了多少钱？", 104)
    n = add(d, "m", "w", text, 110, active=False)
    r = run(plan(d, n))
    assert r.topic_id == expected and r.addressee_ids == (d.nodes[expected].user_id,)
    assert r.trace["topic_link"] == {"kind": "answer", "parent": expected, "via": []}
    assert not n.parent_ids and not n.reply_to_id and not r.bot_is_addressee
    assert [x["id"] for x in select_history([], d, r, "m", "w", 3)] == [expected]


@pytest.mark.parametrize(
    "case",
    ["two", "closed", "directed", "bot", "lost", "gap", "changed", "different", "old", "topic_switch", "partial"],
)
def test_no_link_for_ambiguous_or_unavailable_questions(case):
    d = ConversationDAG(ROOM)
    p = add(d, "q", "bot" if case == "bot" else "a", "明天几点集合？", 1)
    if case == "two":
        add(d, "p", "c", "今晚几点走？", 3)
    if case == "closed":
        d.threads.close("q", 4)
    if case == "directed":
        p.mentioned_users = ["c"]
    if case == "lost":
        p.reply_to_id = "outside"
    if case == "topic_switch":
        add(d, "s", "b", "另外问个问题", 6)
    if case == "old":
        add(d, "h", "a", "后来取消了", 5)
        d.assign_topic(d.nodes["h"], "q")
        d.threads.record(d.nodes["h"])
    if case == "gap":
        ts = 98
    else:
        ts = 10
    n = add(
        d, "r", "b", {"different": "九点半我要去看电影", "partial": "九点半？"}.get(case, "九点半"), ts, active=False
    )
    c = plan(d, n)
    if case == "changed":
        p.metadata["deleted"] = True
    assert "topic_link" not in run(c).trace


def test_twelve_media_placeholders_cannot_evict_text_from_candidates():
    d = ConversationDAG(ROOM)
    add(d, "p", "a", "先试着关掉代理再重连", 1)
    for i in range(12):
        add(d, "s" + str(i), "b", "[图片]", i + 2, meta={"image_attachments": [{}]})
    n = add(d, "m", "c", "代理还是连不上", 15, active=False)
    cs = plan(d, n).cs
    assert [r["id"] for r in cs] == ["p"]
    assert len(d.nodes) == 14


def test_later_quoted_fragment_keeps_the_continued_topic_even_if_original_state_moves():
    d, a, n = sample()
    rt = run(plan(d, n))
    assert rt.topic_id == a.msg_id
    q = add(d, "later", "b", "我也觉得有点早", 115, reply="m", active=False)
    r = run(plan(d, q))
    assert r.topic_id == a.msg_id and r.trace["source"] == "quote"
    assert q.parent_ids == {"m"} and q.reply_to_id == "m"
    assert "topic_link" not in r.trace


@pytest.mark.parametrize(
    "case", ["two_stickers", "three_stickers", "addressed", "new_topic", "different_user", "quoted"]
)
def test_only_unaddressed_same_speaker_stickers_can_be_crossed(case):
    d, a, n = sample()
    s = add(
        d,
        "s2",
        "x" if case == "different_user" else "u",
        "[动画表情]",
        108,
        meta={"image_attachments": [{}], "qq_sticker_indices": [0]},
    )
    if case == "three_stickers":
        add(d, "s3", "u", "[表情]", 109, meta={"image_attachments": [{}], "is_sticker": True})
    elif case == "addressed":
        s.metadata[EDGE] = {"kind": "single", "to": ["else"]}
    elif case == "new_topic":
        d.assign_topic(s, "other")
    elif case == "quoted":
        s.reply_to_id = "else"
    r = run(plan(d, n))
    if case == "two_stickers":
        assert r.trace["topic_link"] == {"parent": "a", "kind": "fragment", "via": ["s", "s2"]}
        assert r.topic_id == a.topic_id and not n.parent_ids
    else:
        assert "topic_link" not in r.trace


@pytest.mark.parametrize(
    "case",
    [
        "model_off",
        "model_error",
        "conflicting_hint",
        "ambiguous",
        "review",
        "peer",
        "wrong_ref",
        "stale_route",
        "delayed",
    ],
)
def test_topic_join_abstains_on_conflicting_or_missing_inference(case):
    d, a, n = sample()
    c = plan(d, n)
    assert c.p.topic_anchor

    def mutate(c, r):
        if case == "model_off":
            c.p.local_check = None
        elif case == "model_error":
            c.p.local_check.vote = tl.Vote("error")
        elif case == "conflicting_hint":
            r.trace["hint"] = "another"
        elif case == "ambiguous":
            r.trace["stage"] = "ambiguous"
        elif case == "review":
            c.p.review = "busy"
        elif case == "peer":
            c.p.result = rr.Result("single", "exchange", ("other",), 0.90)
        elif case == "wrong_ref":
            c.p.result = rr.Result("self", "continuation", (), 0, ("different",))
        elif case == "stale_route":
            r.ongoing_bot_thread = True
        elif case == "delayed":
            r2 = rr.commit(d, n, r, c.p, now=n.timestamp + 32)
            assert "topic_link" not in r2.trace

    assert "topic_link" not in run(c, mutate=mutate).trace


def test_private_candidates_unchanged_and_group_keeps_real_captions():
    for scope in [ROOM, "test:FriendMessage:abc"]:
        d = ConversationDAG(scope)
        add(d, "pic", "a", "[图片]", 1, meta={"image_attachments": [{}]})
        add(d, "desc", "b", "[图片] 我想问下这个型号", 2, meta={"image_attachments": [{}]})
        n = add(d, "now", "c", "这个型号我有", 5, active=False)
        ids = [row["id"] for row in d.threads.candidates(n, 90)]
        assert "desc" in ids
        assert ("pic" in ids) == (scope != ROOM)


def test_interleaved_discussions_survive_independent_answers_and_followup_quotes():
    d = ConversationDAG(ROOM)
    add(d, "depart", "u", "明天几点出发？", 100)
    add(d, "card", "v", "你显卡买了多少钱？", 105)
    for i, (uid, text, expected) in enumerate([("w", "九点半", "depart"), ("x", "两千六，二手的", "card")]):
        n = add(d, f"ans{i}", uid, text, 108 + i * 6, active=False)
        r = run(plan(d, n))
        assert r.trace["topic_link"] == dict(parent=expected, kind="answer", via=[])
        assert r.topic_id == n.topic_id == expected
        assert not r.bot_is_addressee and not n.parent_ids
    for i, expected in enumerate(["card", "depart"]):
        n = add(d, f"later{i}", "z", "明白了", 125 + i, reply=f"ans{1 - i}", active=False)
        r = run(plan(d, n))
        assert r.trace["source"] == "quote" and r.topic_id == expected
        assert n.parent_ids == {n.reply_to_id}


def test_scheduler_carries_verified_sticker_gap_to_graph_and_snapshot(tmp_path, monkeypatch):
    import time

    from chat_dynamics.models import CoreConfig
    from chat_dynamics.sdk import register_extension, reset_hub
    from chat_dynamics.services import decision_replay
    from chat_dynamics.services.admin_ops import build_session_graph
    from chat_dynamics.services.scheduler import CoreDialogueScheduler
    from chat_dynamics.store import CoreSessionStore

    async def scenario():
        hub = reset_hub()
        store = CoreSessionStore(tmp_path / "isolated.db")
        store.init()
        handle = register_extension("chat_dynamics", "2.0.0", official=True, api_prefix="/api/dynamics/core")
        scheduler = CoreDialogueScheduler(
            handle=handle,
            config=CoreConfig(
                enable=True,
                takeover_all=True,
                shadow_mode=True,
                participation_backend="jev",
                routing_backend="rerank",
                decision_provider="test",
                rerank_provider="local_rerank",
            ),
            store=store,
        )
        try:
            monkeypatch.setattr(decision_replay, "should_capture_snapshot", lambda *_, **__: True)

            async def evaluator(*args, **kwargs):
                return None

            scheduler.decider.bind_jev_evaluator(evaluator)
            start = time.time() - 13
            for mid, content, ts, meta in [
                ("p", "明早六点就出发", 0, {}),
                ("gap", "[图片]", 6, {"image_attachments": [{"sub_type": 1}]}),
                ("follow", "会不会有点早？", 12, {}),
            ]:
                assert await scheduler.ingest_message(
                    umo=ROOM,
                    group_id="room",
                    user_id="u",
                    sender_name="u",
                    text=content,
                    msg_id=mid,
                    persona_id="p",
                    bot_id="bot",
                    immediate=True,
                    timestamp=start + ts,
                    metadata=meta,
                )
            session = scheduler._sessions[ROOM]
            assert session.dag.nodes["gap"].metadata["is_sticker"]
            result = build_session_graph(scheduler, ROOM)
            last = result["nodes"][-1]
            assert last["topic_id"] == "p" and not last["parent_ids"] and not last["reply_to_id"]
            assert last["topic_link"] == dict(kind="fragment", parent="p", via=["gap"])
            snap = store.list_decision_snapshots(umo=ROOM, limit=1)[0]["decision_json"]
            assert snap["graph"]["topic_link"] == last["topic_link"] and snap["routing"]["topic_id"] == "p"
            assert not snap["routing"]["bot_is_addressee"] and not snap["routing"]["addressee_ids"]
            assert not scheduler._segment_sender and not scheduler._reply_generator
        finally:
            await scheduler.close()
            store.close()
            await hub.llm.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case", ["agree", "abstain", "no_exact_parent", "new_target", "active", "mention", "bot", "directed", "missing"]
)
def test_tentative_question_needs_an_independent_exact_threadlm_match(case):
    d = ConversationDAG(ROOM)
    add(d, "a", "u", "明天几点出发？", 100)
    q = add(d, "q", "v", "你显卡买了多少钱？", 106)
    edge = {
        "kind": "single",
        "source": "question",
        "active": False,
        "to": ("u",),
        "confidence": 0.67,
        "evidence": ("a",),
    }
    q.metadata[EDGE] = edge
    if case == "active":
        edge["active"] = True
    elif case == "mention":
        q.mentioned_users = ["u"]
    elif case == "bot":
        edge["to"] = ("bot",)
    elif case == "directed":
        edge["source"] = "peer_call"
    elif case == "missing":
        edge.pop("active")
    n = add(d, "m", "w", "两千六，二手的", 112, active=False)
    c = plan(d, n)
    expected = dict(edge)

    def mutate(c, r):
        if case == "abstain":
            c.p.local_check.vote = tl.Vote("abstain")
        elif case == "no_exact_parent":
            c.p.local_check.vote = tl.Vote("peer", "v", "")
        elif case == "new_target":
            edge["to"] = ("other",)

    r = run(c, mutate=mutate)
    if case == "agree":
        assert r.topic_id == "q"
        assert r.trace["threadlm"]["status"] == "agree"
        assert r.trace["topic_link"] == {"kind": "answer", "parent": "q", "via": []}
        assert r.addressee_ids == ("v",)
        assert q.metadata[EDGE] == expected
        assert not n.reply_to_id and not n.parent_ids
    else:
        assert "topic_link" not in r.trace
    assert not r.bot_is_addressee
