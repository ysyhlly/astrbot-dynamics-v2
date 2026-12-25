"""Offline scheduler replays with a real per-test store and controllable SDK / transport awaits."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from chat_dynamics.models import CoreConfig, PacedPlan, PacedSegment, ParticipationDecision
from chat_dynamics.sdk import register_extension, reset_hub
from chat_dynamics.services import CoreDialogueScheduler, host_adapter, ingress
from chat_dynamics.services.host_history import _load_host_history
from chat_dynamics.store import CoreSessionStore

ROOM = "qq:GroupMessage:g"
PRIVATE = "qq:FriendMessage:a"


class Scene:
    def __init__(self, path):
        reset_hub()
        self.store = CoreSessionStore(path / "isolated.db")
        self.store.init()
        self.events, self.ingested, self.decisions, self.contexts, self.sent = [], [], [], [], []
        handle = register_extension("chat_dynamics", "2.0.0", official=True)
        handle.on("on_turn_ingested", self.ingested.append)
        handle.on("after_reply_sent", self.events.append)
        self.core = CoreDialogueScheduler(
            handle=handle, store=self.store,
            config=CoreConfig(enable=True, takeover_all=True, private_chat_enabled=True, bot_names=["安安"]),
            reply_generator=self.generate, segment_sender=self.send, sleep_fn=lambda _: asyncio.sleep(0),
        )
        self.core.decider.decide = self.decide
        self.core._invoke_pacer = self.pace
        self.core.router.threadlm_enabled = False

    @staticmethod
    async def pace(*, text, **kwargs):
        return PacedPlan([PacedSegment(s, 0.0) for s in text.split("|")])

    async def decide(self, inp):
        self.decisions.append(inp)
        direct = inp.explicit_mention or inp.explicit_reply_to_bot or inp.vocative_mention or inp.is_private
        return ParticipationDecision(direct, "reply" if direct else "ignore", target_msg_id=inp.msg_id, backend="fixture")

    async def generate(self, ctx, decision):
        self.contexts.append(ctx)
        return "收到啦"

    async def send(self, umo, gid, text, meta):
        self.sent.append((umo, text, meta["trigger_msg_id"]))
        return [f"receipt-{len(self.sent)}"]

    async def enter(self, mid, text="周三几点开会？", user="a", *, umo=ROOM, at=True, immediate=True, persona="p", **kw):
        private = umo == PRIVATE
        return await self.core.ingest_message(
            umo=umo, group_id="" if private else umo.split(":")[-1], user_id=user, sender_name=user, msg_id=mid,
            text=text, persona_id=persona, is_private=private, bot_id="bot", immediate=immediate,
            mentioned_users=["bot"] if at and not private else [], **kw,
        )


@asynccontextmanager
async def scene(path):
    s = Scene(path)
    try:
        yield s
    finally:
        await s.core.close()
        s.core.handle.dispose()
        s.store.close()


@pytest.mark.parametrize("umo", [ROOM, PRIVATE])
def test_c01_duplicate_inflight_completed_reconnect_and_umo_isolation(tmp_path, umo):
    async def run():
        async with scene(tmp_path) as s:
            start, finish = asyncio.Event(), asyncio.Event()

            async def slow(ctx, decision):
                start.set()
                await finish.wait()
                return await s.generate(ctx, decision)

            s.core._reply_generator = slow
            task = asyncio.create_task(s.enter("7788", umo=umo))
            await asyncio.wait_for(start.wait(), 2)
            await asyncio.gather(*(s.enter("7788", umo=umo) for _ in range(3)))
            finish.set()
            await asyncio.wait_for(task, 2)
            await s.enter("7788", umo=umo)
            await s.enter("7788", umo=umo, persona="stale")
            sess = s.core._sessions[umo]
            assert (sess.persona_id, sess.turn_count, sess.reply_count) == ("p", 1, 1)
            assert len(s.contexts) == len(s.sent) == len(s.events) == len(s.ingested) == len(s.decisions) == 1
            assert s.events[0].metadata["platform_msg_ids"] == ["receipt-1"]
        async with scene(tmp_path) as s:
            await s.enter("7788", umo=umo)
            assert not s.decisions and not s.sent and not s.ingested
            await s.enter("7788", umo="qq:GroupMessage:other")
            await s.enter("", umo=umo)
            await s.enter("", umo=umo)
            assert len(s.sent) == len(s.events) == 3
            assert s.sent[1][2] != s.sent[2][2]
            await s.core.reset_session(umo)
            await s.enter("7788", umo=umo)
            assert len(s.sent) == 4
    asyncio.run(run())


@pytest.mark.parametrize("rebuild", [False, True])
def test_c06_receipt_after_reset_cannot_recreate_or_overwrite_session(tmp_path, rebuild):
    async def run():
        async with scene(tmp_path) as s:
            entered, release = asyncio.Event(), asyncio.Event()

            async def transport(*args):
                if args[-1]["trigger_msg_id"] == "old":
                    entered.set()
                    await release.wait()
                    return ["obsolete"]
                return await s.send(*args)

            s.core._segment_sender = transport
            t = asyncio.create_task(s.enter("old"))
            await asyncio.wait_for(entered.wait(), 2)
            await s.core.reset_session(ROOM)
            assert s.store.get_session(ROOM) is None
            if rebuild:
                await s.enter("new", persona="new")
            before = s.store.get_session(ROOM)
            release.set()
            await asyncio.wait_for(t, 2)
            assert s.store.get_session(ROOM) == before
            assert [e.metadata["trigger_msg_id"] for e in s.events] == (["new"] if rebuild else [])
            stale = s.store.list_audit(domain="delivery")
            assert [row["action"] for row in stale] == ["stale_receipt"]
            assert [row["detail"] for row in stale] == [{"segments": 1, "attachments": 0, "receipts": 1}]
            if rebuild:
                sess = s.core._sessions[ROOM]
                assert sess.persona_id == "new" and "obsolete" not in sess.dag.receipts.aliases
                assert sess.turn_count == sess.reply_count == 1
            else:
                assert ROOM not in s.core._sessions and ROOM not in s.core.room_budget._states
    asyncio.run(run())


@pytest.mark.parametrize("hook", ["on_persona_changed", "on_turn_ingested", "before_decision_context"])
def test_c06_stale_input_cannot_cross_a_hook_or_an_aba_persona_switch(tmp_path, hook):
    async def run():
        async with scene(tmp_path) as s:
            await s.enter("init", at=False)
            entered, release = asyncio.Event(), asyncio.Event()

            async def hold(event):
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                return event

            if hook.startswith("before"):
                s.core.handle.use(hook, hold)
            else:
                s.core.handle.on(hook, hold)
            t = asyncio.create_task(s.enter("old", persona="second"))
            await asyncio.wait_for(entered.wait(), 2)
            await s.enter("third", at=False, persona="third", immediate=False)
            await s.enter("latest", persona="second", immediate=False)
            release.set()
            await asyncio.wait_for(t, 2)
            await s.core.debounce.flush_session(ROOM)
            assert [r[2] for r in s.sent] == ["latest"]
            assert [e.message_id for e in s.ingested].count("old") <= 1
            assert "old" not in s.core._sessions[ROOM].dag.nodes
            assert all(d.msg_id != "old" for d in s.decisions)
    asyncio.run(run())


@pytest.mark.parametrize("umo", [ROOM, PRIVATE])
def test_c09_shadow_at_arrival_never_replays_or_merges_into_a_live_request(tmp_path, umo):
    async def run():
        async with scene(tmp_path) as s:
            s.core.config.shadow_mode = True
            await s.enter("observed", "旧的观察消息？", umo=umo, immediate=False)
            s.core.config.shadow_mode = False
            await s.enter("live", "新问题？", umo=umo, immediate=False)
            await s.core.debounce.flush_session(umo)
            await asyncio.gather(*list(s.core.debounce._background_tasks), return_exceptions=True)
            assert [ctx.trigger_text for ctx in s.contexts] == ["新问题？"]
            assert [row[2] for row in s.sent] == ["live"]
            assert {d.msg_id for d in s.decisions} == {"observed", "live"}
            await s.enter("live-again", umo=umo, immediate=False)
            s.core.config.shadow_mode = True
            await s.core.debounce.flush_session(umo)
            assert len(s.sent) == 1
    asyncio.run(run())


def test_c09_host_takeover_frozen_before_persona_lookup(tmp_path, monkeypatch):
    async def run():
        async with scene(tmp_path) as s:
            plugin = SimpleNamespace(scheduler=s.core, _start_idle_pump=lambda: None, context=object(),
                                     web_host=SimpleNamespace(usage_policy=SimpleNamespace(note_message=lambda *_: None)))
            event = SimpleNamespace(
                unified_msg_origin=PRIVATE, message_str="等会几点开门？", message_id="shadow-host",
                get_group_id=lambda: "", get_sender_id=lambda: "a", get_self_id=lambda: "bot",
                get_messages=lambda: [], call_llm=False,
            )

            async def lookup(*_):
                s.core.config.shadow_mode = False
                return "p", "prompt"

            monkeypatch.setattr(host_adapter, "resolve_persona", lookup)
            s.core.config.shadow_mode = True
            await ingress.ingest(plugin, event)
            await s.core.debounce.flush_session(PRIVATE)
            assert not event.call_llm and not s.contexts and not s.sent
            assert [i.msg_id for i in s.decisions] == ["shadow-host"]
    asyncio.run(run())


@pytest.mark.parametrize("umo", [ROOM, PRIVATE])
def test_c11_cold_host_history_limits_including_reset(tmp_path, umo):
    async def run():
        rows = [dict(role="user", content=f"history-row-{i}") for i in range(125)]
        calls, prompts = [], []

        async def chat(prompt, **_):
            prompts.append(prompt)
            return "好呀"

        manager = SimpleNamespace(
            get_curr_conversation_id=lambda key: calls.append(key) or "id",
            get_conversation=lambda *_: SimpleNamespace(history=rows),
        )
        host = SimpleNamespace(conversation_manager=manager)
        async with scene(tmp_path) as s:
            async def generate(ctx, _):
                s.contexts.append(ctx)
                return await host_adapter.generate_host_reply(
                    host, SimpleNamespace(chat=chat), ctx, configured_provider_id="fixture", history_messages=100,
                    host_history_messages=s.core.config.host_history_messages,
                )
            s.core._reply_generator = generate
            for i, limit in enumerate((0, 2, 20, 0)):
                if i:
                    await s.core.reset_session(umo)
                s.core.config.host_history_messages = limit
                # A supplied persona isolates history reads from the host's independent persona lookup.
                await s.enter(str(i), umo=umo, persona_prompt="测试角色")
                assert len(s.contexts[-1].history) == limit
                assert len(prompts) == i + 1 and ("history-row-124" in prompts[-1]) == bool(limit)
                if limit:
                    assert s.contexts[-1].history[0]["text"] == f"history-row-{125 - limit}"
            assert not await _load_host_history(host, umo, -1)
            assert calls == [umo, umo]
    asyncio.run(run())


def test_c12_three_successes_per_period_and_blocked_speech_extends_timer(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            s.core.runtime_tuning.update(peer_bot_ids=["peer"], peer_bot_max_rounds=3, peer_bot_reset_seconds=60.0)
            key = ROOM, "peer"
            for cycle in range(2):
                for i in range(3):
                    await s.enter(f"{cycle}-{i}", user="peer")
                    assert s.core._peer_bot_rounds[key][0] == i + 1
                assert len(s.sent) == 3 * (cycle + 1)
                count, stamp = s.core._peer_bot_rounds[key]
                s.core._peer_bot_rounds[key] = count, stamp - 45
                await s.enter(f"blocked-{cycle}", user="peer")
                assert s.store.recent_decisions(umo=ROOM)[0]["reason"] == "peer_bot_limit"
                assert s.core._peer_bot_rounds[key][1] >= stamp and len(s.sent) == 3 * (cycle + 1)
                s.core._peer_bot_rounds[key] = count, stamp - 61
    asyncio.run(run())


def test_c06_reset_before_async_observers_run_drops_stale_callbacks(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            deferred = []
            s.core._spawn_bg_task = lambda coro, **kw: deferred.append(coro)
            await s.enter("before", immediate=False, dispatch_async=True)
            await s.core.debounce.flush_session(ROOM)
            await s.core.reset_session(ROOM)
            await asyncio.gather(*deferred)
            assert len(deferred) == 2 and not s.events and not s.ingested
            assert s.store.get_session(ROOM) is None and not s.store.list_decision_snapshots(umo=ROOM)
    asyncio.run(run())


def test_c06_host_persona_lookup_cannot_reopen_a_reset_umo(tmp_path, monkeypatch):
    async def run():
        async with scene(tmp_path) as s:
            plugin = SimpleNamespace(scheduler=s.core, _start_idle_pump=lambda: None, context=object(),
                                     web_host=SimpleNamespace(usage_policy=SimpleNamespace(note_message=lambda *_: None)))
            event = SimpleNamespace(
                unified_msg_origin=PRIVATE, message_str="现在方便吗？", message_id="host-before",
                get_group_id=lambda: "", get_sender_id=lambda: "a", get_self_id=lambda: "bot",
                get_messages=lambda: [], call_llm=False,
            )

            async def lookup(*_):
                await s.core.reset_session(PRIVATE)
                return "old", "old prompt"

            monkeypatch.setattr(host_adapter, "resolve_persona", lookup)
            await ingress.ingest(plugin, event)
            await s.core.debounce.flush_session(PRIVATE)
            assert event.call_llm and not s.sent and not s.ingested
            assert PRIVATE not in s.core._sessions and not s.store.get_session(PRIVATE)
    asyncio.run(run())


def test_c01_dedup_is_short_lived_scoped_and_erased_without_raw_ids(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            store = s.store
            for umo in (ROOM, PRIVATE):
                assert store.claim_inbound(umo, "raw-platform-message-id")
                assert not store.claim_inbound(umo, "raw-platform-message-id")
            rows = store.fetchall("SELECT * FROM inbound_seen")
            assert len(rows) == 2
            assert not any(raw in repr(rows) for raw in (ROOM, PRIVATE, "raw-platform-message-id"))
            assert rows[0]["scope"] != rows[1]["scope"] and rows[0]["digest"] != rows[1]["digest"]
            await s.core.reset_session(PRIVATE)
            assert len(store.fetchall("SELECT * FROM inbound_seen")) == 1
            assert not store.claim_inbound(ROOM, "raw-platform-message-id")
            store.execute("UPDATE inbound_seen SET seen_at=seen_at-86401")
            assert store.claim_inbound(ROOM, "raw-platform-message-id")
            assert len(store.fetchall("SELECT * FROM inbound_seen")) == 1
    asyncio.run(run())


def test_c01_store_claim_is_atomic_across_scheduler_connections(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            other = CoreSessionStore(s.store.db_path)
            other.init()
            try:
                results = await asyncio.gather(*(
                    asyncio.to_thread(store.claim_inbound, ROOM, "a-retry") for store in [s.store, other] * 4
                ))
                assert results.count(True) == 1 and results.count(False) == 7
            finally:
                other.close()
    asyncio.run(run())


def test_c09_room_override_is_checked_at_admission_and_each_bubble(tmp_path):
    async def run():
        async with scene(tmp_path) as s:
            def override(shadow):
                s.store.set_kv("group_profiles", {"g": {"shadow_mode": shadow}})

            override(True)
            await s.enter("silent", immediate=False)
            override(False)
            await s.core.debounce.flush_session(ROOM)
            assert not s.sent and not s.contexts
            assert s.store.recent_decisions(umo=ROOM)[0]["backend"].endswith(":shadow")

            async def two(*_):
                return "第一段|第二段"

            async def send(*args):
                override(True)
                return await s.send(*args)

            s.core._reply_generator, s.core._segment_sender = two, send
            await s.enter("allowed")
            assert s.sent == [(ROOM, "第一段", "allowed")]
            assert [e.segments for e in s.events] == [["第一段"]]
    asyncio.run(run())
