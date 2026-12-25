import pytest
from test_catchup import U, add, ask
from test_catchup import plugin as plugin


def trip(p, count):
    first = add(p, "春游定在周六", "notice", age=36)
    second = add(p, "改到周日", "amend", uid="b", age=35,
                 metadata={"reply_to_id": "notice", "reply_to_sender_id": "a"})
    nodes = [
        dict(msg_id="notice", topic_id="trip", user_id="a", timestamp=first.timestamp),
        dict(msg_id="amend", topic_id="trip", user_id="b", timestamp=second.timestamp, text="图中原文"),
    ]
    nodes.extend(dict(msg_id=f"x{i}", topic_id="other", user_id="c",
                      timestamp=second.timestamp + i * 0.2) for i in range(count))
    p.session["recent_nodes"] = nodes[-80:]
    return first, second


@pytest.mark.parametrize("count", [78, 79, 80])
def test_exact_reply_survives_graph_window(plugin, count):
    first, second = trip(plugin, count)
    add(plugin, "改到周二", "other", uid="b", metadata={"topic_id": "other"})
    result = ask(plugin, "/事件线 春游")
    assert result.index("[决定] 春游定在周六") < result.index("[改期] 改到周日")
    assert f"后续改期，引用证据 #{first.id}" in result
    assert result.index(f"ev:{first.id}") < result.index(f"ev:{second.id}")
    assert result.count("▸") == 1 and "周二" not in result and "图中原文" not in result


@pytest.mark.parametrize("change", ["hide", "recall", "optout", "delete"])
def test_hidden_amendment_is_not_a_source_or_a_link(plugin, change):
    first, second = trip(plugin, 79)
    assert "周日" in ask(plugin, "/事件线 春游")
    if change == "hide":
        plugin.store.execute("UPDATE evidence SET hidden=1 WHERE id=?", (second.id,))
    elif change == "recall":
        plugin.store.execute("UPDATE evidence SET metadata_json=json_set(metadata_json,'$.recalled',1) WHERE id=?",
                             (second.id,))
    elif change == "optout":
        plugin.controls.update(U, "b", {"chronicle": False})
    else:
        plugin.store.execute("DELETE FROM evidence WHERE id=?", (second.id,))
    add(plugin, "改到周一", "third", uid="c", metadata={"reply_to_id": "amend", "topic_id": "trip"})
    result = ask(plugin, "/事件线 春游")
    assert f"ev:{first.id}" in result and "周六" in result
    assert all(x not in result for x in ("周日", "周一", "改期", "图中原文", f"ev:{second.id}"))


def test_child_does_not_bridge_conflicting_topics(plugin):
    add(plugin, "春游定在周六", "start", age=60, metadata={"topic_id": "trip"})
    add(plugin, "晚餐定在周三", "meal", age=45, metadata={"topic_id": "meal"})
    add(plugin, "改到周日", "change", age=30, metadata={"reply_to_id": "start", "topic_id": "meal"})
    add(plugin, "提前到周五", "new", age=15, metadata={"reply_to_id": "change"})
    result = ask(plugin, "/事件线 春游")
    assert result.index("周六") < result.index("周日") < result.index("周五")
    assert "周三" not in result
    assert "周日" not in ask(plugin, "/事件线 晚餐")


def test_graph_reply_only_accepted_for_verified_sender_and_time(plugin):
    add(plugin, "春游定在周六", "start", age=60)
    change = add(plugin, "改到周日", "change", uid="b", age=30)
    node = dict(msg_id="change", user_id="b", timestamp=change.timestamp, reply_to_id="start", topic_id="trip")
    for patch in ({"user_id": "a"}, {"timestamp": change.timestamp - 30}):
        plugin.session["recent_nodes"] = [{**node, **patch}]
        assert "周日" not in ask(plugin, "/事件线 春游")
    plugin.session["recent_nodes"] = [node]
    assert "周日" in ask(plugin, "/事件线 春游")


def test_duplicate_message_id_needs_sender_to_disambiguate(plugin):
    add(plugin, "春游定在周六", "same", uid="a", age=60)
    add(plugin, "晚餐定在周三", "same", uid="b", age=50)
    add(plugin, "改到周日", "change", age=30, metadata={"reply_to_id": "same", "reply_to_sender_id": "a"})
    add(plugin, "改到周四", "ambiguous", age=20, metadata={"reply_to_id": "same"})
    result = ask(plugin, "/事件线 春游")
    assert "周日" in result and "周三" not in result and "周四" not in result
    assert "周日" not in ask(plugin, "/事件线 晚餐")
