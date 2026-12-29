"""Synthetic data only, using the real route dispatcher, store and replay writer."""

import asyncio
import json
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.models import CoreConfig, ParticipationDecision
from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.sdk.member_preferences import MemberControls
from chat_dynamics.services.platform_send import DeliveryUncertain
from chat_dynamics.services.quality_sample import bind_quality, quality_sample
from chat_dynamics.services.scheduler import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore

PATH = "/api/dynamics/core/quality-sample"
DAY = "2026-12-20"
START = datetime.fromisoformat(DAY + "T00:00:00+08:00").timestamp()
ROOM = "qq:GroupMessage:111"


@pytest.fixture
def host():
    with closing(CoreSessionStore(":memory:")) as store:
        store.init()
        h = object.__new__(CoreWebHost)
        h.hub = DynamicsHub()
        h.handle = h.hub.register_extension("chat_dynamics", "1")
        h.store = store
        h.scheduler = SimpleNamespace(store=store, config=CoreConfig(takeover_groups=["111", "222"]),
                                      runtime_tuning={}, _sessions={})
        h.controls = MemberControls(h.handle, store)
        bind_quality(h)
        yield h


def record(h, msg="secret-message", room=ROOM, action="reply", offset=0, user="secret-id", **kw):
    return h.store.record_decision_snapshot(
        umo=room, action=action, created_at=START + offset, msg_id=msg, user_id=user,
        sender_name="secret-name", trigger_text="secret-text", **kw,
    )


def get(h, **kw):
    return asyncio.run(h.hub.panel.dispatch("GET", PATH, query={"date": DAY, **kw}))


def save(h, did, **kw):
    body = {"date": DAY, "decision_id": did, "confirmed": True, "label": "wrong_target", **kw}
    return asyncio.run(h.hub.panel.dispatch("POST", PATH + "/label", body=body))


def test_rare_first_rounds_dedup_and_dates(host):
    for n in range(32):
        record(host, str(n))
    record(host, "0")
    record(host, "0", "group:222", "ignore")
    record(host, "direct", explicit_mention=True)
    record(host, "quote", reply_to_sender_id="other")
    record(host, "miss", action="wait", explicit_reply_to_bot=True)
    record(host, "early", offset=-1)
    record(host, "late", offset=86400)
    a = get(host, limit=5)
    assert a == get(host, limit="5")
    assert len({r["room"] for r in a["items"][:2]}) == 2
    assert {r["stratum"] for r in a["items"]} == {"direct", "miss", "target", "interject", "silence"}
    assert a["population"]["total"] == 36 and a["sample"]["total"] == 5
    assert get(host, umo=ROOM)["population"]["total"] == 35
    assert get(host, date="2026-12-21")["items"][0]["time"] == "00:00"
    assert get(host, date="2026-12-22")["sample"]["coverage"] is None
    assert a["sample"]["error_rate"] is None
    assert "secret" not in json.dumps(a) and ROOM not in json.dumps(a)


def test_confirmed_only_archive_and_frozen_order(host):
    did = record(host)
    silent = record(host, "silent", action="ignore")
    record(host, "rest")
    before = get(host)
    for patch in ({"confirmed": "true"}, {"label": "good_silence"}, {"date": "2026-12-21"},
                  {"umo": "group:222"}, {"label": "fake"}):
        with pytest.raises(ValueError):
            save(host, did, **patch)
    assert not host.store.fetchall("SELECT * FROM participation_archive")
    assert save(host, did) == {"decision_id": did, "label": "wrong_target", "ok": True}
    with pytest.raises(ValueError):
        save(host, did, label="good_reply")
    save(host, silent, label="good_silence")
    after = get(host)
    assert [i["decision_id"] for i in before["items"]] == [i["decision_id"] for i in after["items"]]
    stats = after["sample"]
    assert stats["label_counts"]["wrong_target"] == stats["label_counts"]["good_silence"] == 1
    assert stats["coverage"] == 2 / 3 and stats["error_rate"] == 0.5
    host.store.execute("DELETE FROM decision_snapshots WHERE decision_id=?", (did,))
    assert len(host.store.fetchall("SELECT * FROM participation_archive")) == 2
    assert get(host)["sample"]["error_rate"] == 0


def test_scope_and_late_opt_out(host):
    for room in ("qq:FriendMessage:111", "group:private", "group:333", "qq:GroupMessage:*"):
        record(host, room=room)
        with pytest.raises(ValueError):
            get(host, umo=room)
    did = record(host)
    record(host, "quote", user="other", reply_to_sender_id="secret-id")
    record(host, "history", user="other", history_window=[{"user_id": "secret-id"}])
    record(host, "mention", user="other", mentioned_ids=["secret-id"])
    record(host, "target", user="other", decision_json={"routing": {"addressee_ids": ["secret-id"]}})
    assert get(host)["population"]["total"] == 5
    host.scheduler.runtime_tuning["console_show_message_content"] = True
    host.controls.update(ROOM, "secret-id", {"remember": False})
    assert get(host)["items"] == []
    with pytest.raises(ValueError):
        save(host, did)
    host.controls.update(ROOM, "secret-id", {"remember": True})
    host.scheduler.config.exclude_groups = ["111"]
    assert not get(host)["items"]
    with pytest.raises(ValueError):
        save(host, did)
    assert not host.store.get_decision_snapshot(did)["label"]


def test_memory_plugin_and_text_projection(host):
    record(host, "a", user="hidden")
    record(host, "b", user="disabled")
    record(host, "c", user="allowed", reply_to_text="sensitive-quote")
    host.scheduler.runtime_tuning["console_show_message_content"] = True
    plugin = host.hub.register_extension("memory", "1")
    plugin.register_api("GET", "/api/dynamics/memory/config",
                        lambda: {"config": {"access_control_disabled_ids": "qq:disabled"}})
    with pytest.raises(ValueError):
        get(host)
    plugin.register_api("GET", "/api/dynamics/memory/chronicle/privacy", lambda params: {
        "umo": params["umo"], "items": [{"target_type": "member", "target_id": "hidden"}],
    })
    data = get(host)
    assert len(data["items"]) == 1 and data["items"][0]["text"] == "secret-text"
    assert all(s not in json.dumps(data) for s in ("secret-name", "allowed", "sensitive-quote"))


def test_http_persisted_scope_and_changed_action(host):
    did = record(host)
    host.store.execute("INSERT INTO sessions(umo,group_id) VALUES(?,?)", (ROOM, "222"))
    status, _ = asyncio.run(host.dispatch_http("GET", PATH, query={"date": DAY, "umo": ROOM}))
    assert status == 400 and not get(host)["items"]
    host.store.execute("UPDATE sessions SET group_id='111' WHERE umo=?", (ROOM,))
    status, data = asyncio.run(host.dispatch_http("GET", PATH, query={"date": DAY, "umo": ROOM}))
    assert status == 200 and data["items"][0]["decision_id"] == did
    host.store.execute("UPDATE decision_snapshots SET action='clarify' WHERE decision_id=?", (did,))
    with pytest.raises(ValueError):
        save(host, did, action="reply")
    assert not host.store.get_decision_snapshot(did)["label"]


def test_backfilled_duplicate_and_outside_sample(host):
    original = record(host)
    host.store.label_decision_snapshot(original, label="should_not_reply", label_note="secret-note")
    record(host)
    outside = record(host, "second", action="ignore")
    data = get(host)
    assert data["population"]["total"] == 2
    assert data["population"]["label_counts"]["should_not_reply"] == 1
    assert "secret-note" not in json.dumps(data)
    selected = get(host, limit=1)["items"][0]["decision_id"]
    if selected == outside:
        record(host, "third", action="ignore")
        assert get(host, limit=1)["items"][0]["decision_id"] == original
    with pytest.raises(ValueError):
        save(host, outside, label="good_silence", limit=1)


def test_legacy_gates_and_inconclusive_new_captures(host):
    original = record(host, "old", decision_json={"should_reply": True})
    close = record(host, "close", action="close", explicit_mention=True,
                   decision_json={"should_reply": False, "reason": "closure_skip"})
    blocked = record(host, "blocked", decision_json={"reason": "no_public_motive"})
    record(host, "shadow", decision_json={"backend": "builtin:direct:shadow"})
    record(host, "failed", decision_json={"should_reply": False, "reason": "reply_error:TimeoutError"})
    for status in ("pending", "cancelled", "failed", "shadow", "unknown", "unrecognized"):
        did = record(host, status, decision_json={"delivery_status": status, "should_reply": True})
        with pytest.raises(ValueError):
            save(host, did)
    rows = {item["decision_id"]: item for item in get(host)["items"]}
    assert set(rows) == {original, close, blocked}
    assert rows[original]["speaks"] and not rows[close]["speaks"]
    assert rows[close]["stratum"] == "miss" and rows[close]["action"] == "close"
    assert rows[blocked]["stratum"] == "silence" and rows[blocked]["action"] == "ignore"
    with pytest.raises(ValueError):
        save(host, close, action="close", label="good_reply")
    save(host, blocked, action="ignore", label="good_silence")
    snap = host.store.get_decision_snapshot(blocked)
    assert snap["action"] == "reply" and snap["label"] == "good_silence"
    assert host.store.fetchone("SELECT action FROM participation_archive WHERE decision_id=?", (blocked,))["action"] == "reply"


@pytest.mark.parametrize(("case", "expected"), [
    ("sent", True), ("closure_skip", False), ("closure_invalid", False), ("no_public_motive", False),
    ("generation_failed", None), ("cancelled", None), ("shadow", None), ("unknown", None),
    ("no_sender", None), ("rejected", None), ("empty", None),
])
def test_delivery_outcome_controls_sample_through_scheduler(host, case, expected):
    async def run():
        pending = []
        sent = []

        async def generate(ctx, decision):
            pending.append(await quality_sample(host))
            if case == "generation_failed":
                raise RuntimeError("generation failed")
            if case == "cancelled":
                scheduler.cancel_user_delivery(ROOM, "u")
            return {"closure_skip": "[SKIP]", "closure_invalid": "再问一句什么时候回来？", "empty": ""}.get(case, "去吧")

        async def send(umo, group_id, text, meta):
            if case == "unknown":
                raise DeliveryUncertain("no acknowledgement")
            if case == "rejected":
                return False
            sent.append(text)
            return ["platform-receipt"]

        scheduler = host.scheduler = CoreDialogueScheduler(
            handle=host.handle, store=host.store, config=CoreConfig(takeover_all=True, shadow_mode=case == "shadow"),
            reply_generator=generate, segment_sender=None if case == "no_sender" else send,
            sleep_fn=lambda seconds: asyncio.sleep(0),
        )
        scheduler.decider.configure(semantic_completion_enabled=False)
        try:
            direct = case != "no_public_motive"
            if not direct:
                async def decide(inp, msg_id):
                    return ParticipationDecision(True, backend="builtin:jev:ambient_calibrated", action="reply",
                                                 reason="open_group_topic", join_probability=0.1)

                scheduler._invoke_decider = decide
            text = "晚安" if case.startswith("closure_") else "我今天特意走了另一条路"
            await scheduler.ingest_message(umo=ROOM, group_id="111", user_id="u", sender_name="visitor",
                                           text=text, msg_id="trigger", mentioned_users=["bot"] if direct else [],
                                           immediate=True)
            assert all(not sample["items"] for sample in pending)
            snap = host.store.list_decision_snapshots(umo=ROOM)[0]
            decision = snap["decision_json"]
            sample = await quality_sample(host)
            assert [item["speaks"] for item in sample["items"]] == ([] if expected is None else [expected])
            if expected is not None:
                assert decision["delivery_status"] == ("sent" if expected else "silent")
                assert sent == (["去吧"] if expected else [])
                if not expected:
                    assert decision["reason"] == case and decision["should_reply"] is False
            elif case == "generation_failed":
                assert snap["action"] == "generation_failed" and decision["reason"] == "reply_error:RuntimeError"
                assert decision["planned_action"] == "reply" and not decision["generated"]
            elif case in {"shadow", "cancelled"}:
                assert decision["delivery_status"] == case
            assert "routing" in decision and "graph" in decision
            assert "platform-receipt" not in json.dumps(sample)
        finally:
            await scheduler.close()

    asyncio.run(run())
