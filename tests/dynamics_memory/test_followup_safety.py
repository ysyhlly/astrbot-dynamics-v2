"""Delivery, scope, and configuration boundaries for natural follow-ups. No real transport."""
import asyncio
import time
from datetime import datetime

import pytest

from chat_dynamics.api import CoreWebHost
from chat_dynamics.models import CoreConfig
from chat_dynamics.sdk import DynamicsHub, ReplyContext, ReplySentEvent
from chat_dynamics.services import CoreDialogueScheduler
from chat_dynamics.store import CoreSessionStore
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.services import followup_queue as followup

GROUP = "qq:GroupMessage:101"
DM = "qq:FriendMessage:77"
API = "/api/dynamics/memory/config"
FEED = "/api/dynamics/memory/autonomy/candidates"
NOON = datetime(2026, 12, 10, 13, 0).timestamp()


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(followup, "compute_speaker_familiarity", lambda *a, **kw: {"level": "high"})
    p = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    try:
        yield p
    finally:
        p.dispose()


def route(plugin, handler):
    h = plugin.handle.hub.register_extension("chat_dynamics", "2.0.0", official=True)
    h.register_api("POST", followup.CORE_OUTREACH_DISPATCH_PATH, handler)


def cue(plugin, umo=DM, *, member="77", persona="p", now=NOON, summary="明天考试", **extra):
    return plugin.runtime.followup_queue.enqueue_cue(
        umo=umo, member_id=member, persona_id=persona, summary=summary, now=now-15*3600, **extra,
    )


def row(plugin, cid):
    return plugin.store.fetchone("SELECT * FROM followup_cues WHERE id=?", (cid,))


def dispatch(plugin, **kwargs):
    kwargs.setdefault("persona_id", "p")
    return plugin.runtime.followup_queue.maybe_dispatch_private_proactive(
        plugin.handle, umo=DM, now=NOON, **kwargs,
    )


@pytest.mark.parametrize("patch", [
    {"followup_min_delay_hours": 48, "followup_ttl_hours": 24},
    {"followup_ttl_hours": 12}, {"followup_ttl_hours": 12.75},
    {"followup_ttl_hours__clear": True}, {"followup_min_delay_hours__clear": True},
])
def test_bad_window_does_not_persist_any_of_the_patch(plugin, patch):
    saved = plugin.store.get_setting("plugin_config")
    old = plugin.config.copy()
    with pytest.raises(ValueError, match="回访"):
        asyncio.run(plugin.handle.panel.dispatch("POST", API, body={"config": {**patch, "recall_top_k": 6}}))
    assert plugin.config == old
    assert plugin.store.get_setting("plugin_config") == saved


def test_window_partial_update_and_reset(plugin):
    def update(**body):
        asyncio.run(plugin.handle.panel.dispatch("POST", API, body=body))

    update(followup_min_delay_hours=48, followup_ttl_hours=49)
    with pytest.raises(ValueError, match="回访"):
        update(followup_ttl_hours=48)
    assert plugin.config["followup_ttl_hours"] == 49
    assert plugin.store.get_setting("plugin_config")["followup_ttl_hours"] == 49
    update(reset=True, group_id="learning")
    assert plugin.config["followup_min_delay_hours"] == 12
    assert plugin.config["followup_ttl_hours"] == 72


def test_no_mixed_scope_in_legacy_or_new_candidates(plugin):
    q = plugin.runtime.followup_queue
    now = time.time()
    assert not cue(plugin, GROUP, now=now, is_private=True)
    assert not cue(plugin, DM, now=now, is_private=False)
    a = cue(plugin, GROUP, now=now)
    b = cue(plugin, DM, now=now)
    assert a and b
    plugin.store.execute("UPDATE followup_cues SET is_private=1-is_private")
    assert q.build_reactive_followup_block(GROUP, "77", persona_id="p") == ("", 0)
    assert q.build_reactive_followup_block(DM, "77", persona_id="p") == ("", 0)
    assert not asyncio.run(plugin.handle.panel.dispatch("GET", FEED, params={"persona_id": "p"}))["items"]


@pytest.mark.parametrize("case", ["room", "persona", "member", "missing_sender", "early", "hidden", "disabled", "correct"])
def test_consume_only_visible_live_cue_owned_by_the_reply(plugin, case):
    now = time.time()
    cid = cue(plugin, GROUP, now=now+(14*3600 if case=="early" else 0))
    sender = "88" if case == "member" else "" if case == "missing_sender" else "77"
    if case == "hidden":
        plugin.chronicle_store.hide_target(GROUP, "member", "77")
    if case == "disabled":
        plugin.config["followup_queue_enabled"] = False
    event = ReplySentEvent(
        "qq:GroupMessage:102" if case == "room" else GROUP, "102" if case == "room" else "101",
        "考得怎么样？", persona_id="q" if case == "persona" else "p",
        metadata={"bot_msg_id": "local", "platform_msg_ids": ["91"], "followup_cue_id": cid, "trigger_sender_id": sender},
    )
    asyncio.run(plugin.runtime._on_reply_sent(event))
    assert row(plugin, cid)["status"] == ("consumed" if case == "correct" else "pending")


def test_speculation_does_not_mark_an_injection(plugin):
    cid = cue(plugin, GROUP, now=time.time())
    ctx = ReplyContext(GROUP, "101", "p", "刚考完了", sender_id="77", extra={"speculative_prefetch": True})
    asyncio.run(plugin.runtime._before_reply_context(ctx))
    assert ctx.extra["followup_cue_id"] == cid
    assert row(plugin, cid)["injected_at"] == 0
    event = ReplySentEvent(GROUP, "101", "辛苦啦", persona_id="p", metadata={
        "bot_msg_id": "expected", "trigger_sender_id": "77", "followup_cue_id": cid,
    })
    asyncio.run(plugin.runtime._on_reply_sent(event))
    # A delivered generic acknowledgement is an offer, not a reference to the exam.
    assert row(plugin, cid)["injected_at"] > 0 and row(plugin, cid)["status"] == "pending"
    assert plugin.runtime.followup_queue.build_reactive_followup_block(GROUP, "77", persona_id="p") == ("", 0)


@pytest.mark.parametrize("case", ["disabled", "room", "sender", "hidden", "private_label", "bad_sources", "normal"])
def test_autonomy_feed_respects_member_and_current_settings(plugin, case):
    cid = cue(plugin, GROUP, now=time.time())
    if case == "disabled":
        plugin.config["followup_queue_enabled"] = False
    elif case in ("room", "sender"):
        plugin.config["access_control_disabled_ids"] = "101" if case == "room" else "77"
    elif case == "hidden":
        plugin.chronicle_store.hide_target(GROUP, "member", "77")
    elif case == "private_label":
        plugin.store.execute("UPDATE followup_cues SET is_private=1 WHERE id=?", (cid,))
    elif case == "bad_sources":
        plugin.store.execute("UPDATE followup_cues SET source_evidence_ids_json='broken' WHERE id=?", (cid,))
    resp = asyncio.run(plugin.handle.panel.dispatch("GET", FEED, params={"umo": GROUP, "persona_id": "p"}))
    assert len(resp["items"]) == int(case == "normal")


def test_private_cues_are_reserved_once_per_conversation_even_across_connections(plugin, tmp_path):
    calls = []
    first = cue(plugin)
    second = cue(plugin, summary="还有一场比赛")

    async def fake(**kwargs):
        calls.append(kwargs["body"]["umo"])
        await asyncio.sleep(.04)
        return {"sent": True}

    route(plugin, fake)
    peer = DynamicsMemoryPlugin(hub=DynamicsHub(), data_dir=tmp_path)
    route(peer, fake)

    async def run():
        results = await asyncio.gather(*(dispatch(plugin if i % 2 else peer) for i in range(10)))
        assert calls == [DM]
        assert sum(x["dispatched"] for x in results) == 1
        assert row(plugin, first)["status"] == "consumed"
        assert row(plugin, second)["status"] == "pending"
        assert not (await dispatch(peer))["dispatched"]

    try:
        asyncio.run(run())
    finally:
        peer.dispose()


@pytest.mark.parametrize("result", ["error", "cancel", "ambiguous", "denied", "sent"])
def test_only_explicit_no_send_can_retry_after_restart(plugin, result):
    calls = []
    cid = cue(plugin)

    async def fake(**kw):
        calls.append(kw["body"]["umo"])
        if len(calls) > 1:
            return {"sent": True}
        if result == "error":
            raise TimeoutError("uncertain")
        if result == "cancel":
            raise asyncio.CancelledError
        if result == "ambiguous":
            return {"sent": "false"}
        if result == "denied":
            return {"sent": False, "reason": "cooldown_active"}
        return {"sent": True}

    route(plugin, fake)
    if result == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(dispatch(plugin))
    else:
        assert asyncio.run(dispatch(plugin))["dispatched"] == (result == "sent")
    plugin.store.close()
    plugin.store.init()
    assert asyncio.run(dispatch(plugin))["dispatched"] == (result == "denied")
    assert len(calls) == (2 if result == "denied" else 1)
    assert (row(plugin, cid)["status"] == "consumed") == (result in {"denied", "sent"})


@pytest.mark.parametrize("case", ["wrong_persona", "wrong_peer", "disabled", "hidden", "empty", "normal"])
def test_private_scope_rechecked_after_queue_wait(plugin, case):
    delivered = []
    member = "88" if case == "wrong_peer" else "77"
    ev = plugin.store.add_evidence(EvidenceTurn(
        DM, member, "明天考试", persona_id="p", timestamp=NOON-15*3600,
    ))
    cid = cue(plugin, member=member, source_evidence_ids=[ev.id])

    async def fake(**kw):
        if case == "disabled":
            plugin.config["followup_private_proactive_enabled"] = False
        if case == "hidden":
            plugin.store.update_evidence(ev.id, hidden=True)
        guard = kw.get("before_segment")
        if not guard or not await guard():
            return {"sent": False, "reason": "delivery_interrupted"}
        delivered.append(kw["body"]["umo"])
        return {"sent": True}

    route(plugin, fake)
    pid = "other" if case == "wrong_persona" else "" if case == "empty" else "p"
    result = asyncio.run(dispatch(plugin, persona_id=pid))
    assert result["dispatched"] == (case == "normal")
    assert delivered == ([DM] if case == "normal" else [])
    if case != "normal":
        assert row(plugin, cid)["status"] != "consumed"


def test_blocked_rows_are_filtered_before_candidate_limit(plugin):
    now = time.time()
    for i in range(53):
        assert cue(plugin, GROUP, member=f"m{i}", now=now-1800)
    want = cue(plugin, GROUP, now=now)
    plugin.config["access_control_disabled_ids"] = ",".join(f"m{i}" for i in range(53))
    params = {"umo": GROUP, "persona_id": "p", "limit": 1}
    feed = plugin.handle.panel.dispatch
    result = asyncio.run(feed("GET", FEED, params=params))
    assert [v["cue_id"] for v in result["items"]] == [want]
    for bad in (-1, 0, "unknown", 2**63, True):
        got = asyncio.run(feed("GET", FEED, params={**params, "cue_id": bad}))
        assert not got["items"]


def test_malformed_cue_id_never_selects_first_candidate(plugin):
    first = cue(plugin, GROUP, now=time.time())
    assert first == 1
    feed = plugin.handle.panel.dispatch
    for invalid in (True, False, 1.5, "１", -1, None, "", "1.0", 2**63):
        result = asyncio.run(feed("GET", FEED, params={"umo": GROUP, "persona_id": "p", "cue_id": invalid}))
        assert result["items"] == []
    for valid in (1, "1"):
        result = asyncio.run(feed("GET", FEED, params={"umo": GROUP, "persona_id": "p", "cue_id": valid}))
        assert result["items"][0]["cue_id"] == first


def test_persona_alias_only_changes_memory_scope_not_the_platform_persona(plugin):
    plugin.config["filtering_settings_persona_aliases"] = "host-p=p"
    cid = cue(plugin)
    seen = []

    async def fake(**kw):
        assert await kw["before_segment"]()
        seen.append(kw["body"]["persona_id"])
        return {"sent": True}

    route(plugin, fake)
    assert asyncio.run(dispatch(plugin, persona_id="host-p"))["dispatched"]
    assert row(plugin, cid)["status"] == "consumed"
    assert seen == ["host-p"]


def test_legacy_mixed_evidence_never_revives_after_another_member_is_hidden(plugin):
    now = time.time()
    src = [plugin.store.add_evidence(EvidenceTurn(
        GROUP, member, "明天考试", persona_id="p", timestamp=now-15*3600,
    )) for member in ["77", "88"]]
    assert cue(plugin, GROUP, now=now, source_evidence_ids=[s.id for s in src])
    q = plugin.runtime.followup_queue
    assert q.build_reactive_followup_block(GROUP, "77", persona_id="p")[0]
    plugin.chronicle_store.hide_target(GROUP, "member", "88")
    plugin.store.update_evidence(src[1].id, hidden=False)
    assert q.build_reactive_followup_block(GROUP, "77", persona_id="p") == ("", 0)
    assert not asyncio.run(plugin.handle.panel.dispatch("GET", FEED, params={"persona_id": "p"}))["items"]


def test_no_sender_is_not_a_private_delivery(plugin, tmp_path):
    async def run():
        hub = plugin.handle.hub
        core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
        store = CoreSessionStore(tmp_path / "core.db")
        store.init()
        cid = cue(plugin)
        sched = CoreDialogueScheduler(
            handle=core, config=CoreConfig(enable=True, private_chat_enabled=True), store=store,
            sleep_fn=lambda _: asyncio.sleep(0),
        )
        sched.runtime_tuning["proactive_quota_enabled"] = False
        web = CoreWebHost(handle=core, scheduler=sched, store=store)
        try:
            assert not (await dispatch(plugin, persona_id="p"))["dispatched"]
            assert row(plugin, cid)["status"] == "pending"
        finally:
            await web.autonomy.close()
            web.unmount()
            await sched.close()
            core.dispose()
            store.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["deleted", "hide", "persona", "stop", "disabled", "shadow", "removed", "success"])
def test_core_revalidates_the_private_claim_after_pacing(plugin, tmp_path, change):
    async def run():
        delivered = []
        hub = plugin.handle.hub
        core = hub.register_extension("chat_dynamics", "2.0.0", official=True)
        store = CoreSessionStore(tmp_path / "core.db")
        store.init()
        ev = plugin.store.add_evidence(EvidenceTurn(DM, "77", "明天考试", persona_id="p", timestamp=NOON-15*3600))
        cid = cue(plugin, source_evidence_ids=[ev.id])

        async def sender(umo, gid, text, meta):
            assert not gid and umo == DM
            delivered.append(text)
            return [str(3000+len(delivered))]

        async def pace(seconds):
            if change == "deleted":
                plugin.store.delete_evidence(ev.id)
            elif change == "hide":
                plugin.chronicle_store.hide_target(DM, "member", "77")
            elif change == "persona":
                sched._sessions[DM].persona_id = "other"
            elif change == "stop":
                sched._sessions[DM].cooldown_until = time.time()+3600
            elif change == "disabled":
                plugin.config["access_control_disabled_ids"] = "77"
            elif change == "shadow":
                sched.config.shadow_mode = True
            elif change == "removed":
                sched._sessions.pop(DM, None)

        sched = CoreDialogueScheduler(
            handle=core, config=CoreConfig(enable=True, private_chat_enabled=True, max_concurrent_agents=4),
            store=store, segment_sender=sender, sleep_fn=pace,
        )
        sched.runtime_tuning["proactive_quota_enabled"] = False
        web = CoreWebHost(handle=core, scheduler=sched, store=store)
        try:
            result = await dispatch(plugin, persona_id="p")
            assert result["dispatched"] == (change == "success"), result
            assert bool(delivered) == (change == "success")
            if change == "success":
                assert row(plugin, cid)["status"] == "consumed"
                assert "3001" in result["dispatch_result"]["platform_msg_ids"]
            else:
                assert row(plugin, cid)["status"] != "consumed"
        finally:
            await web.autonomy.close()
            web.unmount()
            await sched.close()
            core.dispose()
            store.close()

    asyncio.run(run())
