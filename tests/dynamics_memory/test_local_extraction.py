"""Atomicity, retries and fairness for single-slot local memory extraction."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.sdk import DynamicsHub
from chat_dynamics.services.budget import AgentBudgetScheduler
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import EvidenceTurn
from dynamics_memory.services.extraction_commit import validate_local_payload
from dynamics_memory.services.runtime_bg import find_ready_extraction_umos, schedule_extractions

PID = 'localhost/gemma-4-12b-it-qat'
UMO = 'test:GroupMessage:one'


@pytest.fixture
def stack(tmp_path):
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    plugin.config.update(provider_settings_background_llm_provider_id=PID, enable_vectors=False, extraction_min_turns=1)
    try:
        yield NS(hub=hub, p=plugin, rt=plugin.runtime, db=plugin.store, service=plugin.extraction_service)
    finally:
        plugin.dispose()


def add(s, n=1, *, umo=UMO, persona='p', age=2000):
    return [s.db.add_evidence(EvidenceTurn(umo, 'user', f'我家有只猫叫团子，喜欢吃鱼{i}。', group_id='one', persona_id=persona,
                                          timestamp=time.time()-age+i)) for i in range(n)]


def result(ids):
    return {'memories': [{'content': '小青家有一只猫叫团子。', 'evidence_ids': ids}], 'traits': [], 'events': [], 'culture': []}


def extract(s, **kw):
    return asyncio.run(s.service.extract_pending_turns(UMO, min_turns=1, **kw))


def count(s):
    return s.db.fetchone('SELECT count(*) AS n FROM memories')['n']


def test_atomic_ack_failure_and_retry(stack, monkeypatch):
    t = add(stack)[0]

    async def chat(prompt, **kw):
        assert kw['provider_id'] == PID and kw['group_sampling'] == 'memory_extract'
        return json.dumps(result([t.id]))

    stack.hub.llm.bind_chat(chat)
    ack = stack.db.mark_evidence_extracted

    def fail(ids):
        ack(ids)
        raise sqlite3.OperationalError('failure after update')

    monkeypatch.setattr(stack.db, 'mark_evidence_extracted', fail)
    assert extract(stack)['processed_turns'] == 0
    assert count(stack) == 0 and len(stack.db.list_unextracted_evidence(UMO)) == 1
    monkeypatch.setattr(stack.db, 'mark_evidence_extracted', ack)
    assert extract(stack)['processed_turns'] == 1 and count(stack) == 1
    assert not stack.db.list_unextracted_evidence(UMO)
    with pytest.raises(ValueError, match='changed'):
        asyncio.run(stack.service.apply_extraction_payload(UMO, 'p', [t], result([t.id]), acknowledge=True))
    assert count(stack) == 1


@pytest.mark.parametrize('field,value', [('text', '已修改'), ('hidden', 1), ('persona_id', 'changed'), ('extracted', 1)])
def test_change_during_embedding_discards_uncommitted_output(stack, field, value):
    t = add(stack)[0]
    stack.p.config['enable_vectors'] = True

    async def chat(prompt, **kw):
        return json.dumps(result([t.id]))

    async def embed(texts, **kw):
        stack.db.execute(f'UPDATE evidence SET {field}=? WHERE id=?', (value, t.id))
        return [[0.1, 0.2]]

    stack.hub.llm.bind_chat(chat)
    stack.hub.llm.bind_embed(embed)
    assert extract(stack)['processed_turns'] == 0 and count(stack) == 0
    assert stack.db.fetchone(f'SELECT {field} FROM evidence WHERE id=?', (t.id,))[field] == value


@pytest.mark.parametrize('data', [{}, {'memories': {}}, {'memories': ['invalid']}, {'memories': [{}]}, result([9087]),
                                 {'memories': [], 'events': 'invalid'}, {'memories': [], 'traits': [{}]}, {'memories': [], 'culture': [None]}])
def test_invalid_extraction_deferred_without_data_loss(stack, data):
    first = add(stack)[0]
    calls = []

    async def chat(prompt, **kw):
        calls.append(len(json.loads(prompt)['evidence']))
        return json.dumps(data)

    stack.hub.llm.bind_chat(chat)
    assert not extract(stack)['deferred']
    assert extract(stack)['deferred']
    assert extract(stack)['reason'] == 'below_min_turns'
    assert calls == [1, 1] and [t.id for t in stack.db.list_unextracted_evidence(UMO)] == [first.id]
    assert count(stack) == 0


def test_culture_uses_verbatim_sources(stack):
    turns = add(stack, 2)
    payload = dict(memories=[], culture=[dict(name='团子', meaning='猫名', sources=[dict(evidence_id=t.id, quote='团子') for t in turns])])
    validate_local_payload(payload, turns)
    payload['culture'][0]['sources'].append(dict(evidence_id=18498))
    with pytest.raises(ValueError):
        validate_local_payload(payload, turns)


def test_split_then_resume_only_uncommitted_turns(stack):
    items = add(stack, 9)
    calls = []

    async def chat(prompt, **kw):
        ids = [r['id'] for r in json.loads(prompt)['evidence']]
        calls.append(ids)
        if len(calls) == 1:
            return 'invalid'
        return json.dumps(result(ids))

    stack.hub.llm.bind_chat(chat)
    assert extract(stack, batch_size=15)['split']
    assert extract(stack, batch_size=15)['processed_turns'] == 3
    assert extract(stack, batch_size=15)['processed_turns'] == 6
    assert len(calls[0]) == 7 and calls[1] + calls[2] == [r.id for r in items]
    assert count(stack) == 2


def test_no_join_across_personas_or_large_gap(stack):
    add(stack, 2, age=9000)
    add(stack, 1, age=3900)
    add(stack, 2, age=3500, persona='p2')
    calls = []

    async def chat(prompt, **kw):
        ids = [r['id'] for r in json.loads(prompt)['evidence']]
        calls.append(ids)
        return json.dumps(result(ids))

    stack.hub.llm.bind_chat(chat)
    assert [extract(stack, batch_size=7)['processed_turns'] for _ in range(3)] == [2, 1, 2]
    assert [r['persona_id'] for r in stack.db.fetchall('SELECT persona_id FROM memories ORDER BY id')] == ['p', 'p', 'p2']


def test_tail_batches_and_inflight_fairness(stack):
    now = time.time()
    add(stack, 2, age=9000)
    add(stack, 3, umo='test:GroupMessage:small', age=2500)
    add(stack, 1, umo='test:GroupMessage:fresh', age=45)
    add(stack, 6, umo='test:GroupMessage:big', age=50)
    rows = find_ready_extraction_umos(stack.rt, '', 6, now)
    assert rows == [(UMO, 1), ('test:GroupMessage:small', 1), ('test:GroupMessage:big', 6)]
    stack.p.config['provider_settings_background_llm_provider_id'] = 'another'
    assert find_ready_extraction_umos(stack.rt, '', 6, now) == [('test:GroupMessage:big', 6)]


def test_preempted_job_retains_reservation_until_completion(stack):
    add(stack)

    async def test():
        budget = AgentBudgetScheduler(capacity=1, bg_idle_grace_seconds=.06)
        llm = stack.hub.llm
        llm.bind_budget(budget)
        calls, started, completed = [], asyncio.Event(), asyncio.Event()
        ev = NS(umo=UMO, persona_id='p')

        async def chat(prompt, **kw):
            ids = [r['id'] for r in json.loads(prompt)['evidence']]
            calls.append(ids)
            if len(calls) == 1:
                started.set()
                await asyncio.Event().wait()
            completed.set()
            return json.dumps(result(ids))

        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, ev, time.time()) == 1
            await asyncio.wait_for(started.wait(), 3)

            async def foreground():
                assert UMO in stack.rt._inflight_extractions
                assert await schedule_extractions(stack.rt, ev, time.time()) == 0
                return 'ok'

            assert await budget.run('reply', foreground, provider_id=PID, acquire_timeout=1) == 'ok'
            await asyncio.wait_for(completed.wait(), 3)
            await asyncio.wait_for(llm._bg_q.join(), 3)
            assert len(calls) == 2 and calls[0] == calls[1] and count(stack) == 1
            assert not stack.rt._inflight_extractions and not stack.db.list_unextracted_evidence(UMO)
        finally:
            await llm.shutdown()

    asyncio.run(test())


def test_budget_error_before_attempt_releases_reservation(stack):
    add(stack)

    async def test():
        async def fail(*args, **kwargs):
            raise RuntimeError('unavailable')
        llm = stack.hub.llm
        llm.bind_budget(NS(run=fail))
        try:
            assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id='p'), time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 3)
            assert not stack.rt._inflight_extractions and len(stack.db.list_unextracted_evidence(UMO)) == 1
        finally:
            await llm.shutdown()

    asyncio.run(test())


def test_sweep_only_current_account_and_uses_evidence_identity(stack):
    add(stack, 2, umo='other:GroupMessage:one', age=6000, persona='other')
    add(stack, 2, umo='test:FriendMessage:rare', age=4000, persona='private')
    add(stack, 1, age=4)
    stack.p.config['extraction_min_turns'] = 6
    observed = []

    async def chat(prompt, **kw):
        observed.append(kw['umo'])
        return json.dumps(result([r['id'] for r in json.loads(prompt)['evidence']]))

    async def test():
        llm = stack.hub.llm
        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id='p'), time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 3)
            assert observed == ['test:FriendMessage:rare']
            assert stack.db.fetchone('SELECT persona_id,umo FROM memories')['persona_id'] == 'private'
            assert len(stack.db.list_unextracted_evidence('other:GroupMessage:one')) == 2
            assert len(stack.db.list_unextracted_evidence(UMO)) == 1
        finally:
            await llm.shutdown()

    asyncio.run(test())


@pytest.mark.parametrize('turns,busy,expected', [(38, False, 14), (38, True, 7), (21, False, 7)])
def test_only_short_backlog_batches_may_catch_up(stack, turns, busy, expected, monkeypatch):
    add(stack, turns)
    stack.p.config.update(extraction_min_turns=12, extraction_batch_size=7)
    seen = []

    async def chat(prompt, **kw):
        batch = json.loads(prompt)['evidence']
        seen.extend(row['id'] for row in batch)
        return '{"memories":[],"traits":[],"events":[],"culture":[]}'

    async def test():
        llm = stack.hub.llm
        llm.bind_chat(chat)
        monkeypatch.setattr(llm, 'stats', lambda: {'bg_pending': int(busy)})
        try:
            assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id='p'), time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 3)
            assert len(seen) == len(set(seen)) == expected
            assert len(stack.db.list_unextracted_evidence(UMO, limit=100)) == turns - expected
            assert not stack.rt._inflight_extractions
        finally:
            await llm.shutdown()
    asyncio.run(test())


class LocalRejection(Exception):
    def __init__(self, status=502, code='structured_output_failed'):
        self.status_code = status
        self.code = code
        super().__init__('rejected by local test adapter')


def test_local_structured_rejection_shrinks_without_discard(stack):
    turns = add(stack, 10)
    calls = []

    async def worker(prompt, **kw):
        ids = [item['id'] for item in json.loads(prompt)['evidence']]
        calls.append(ids)
        if len(calls) in (1, 2):
            raise LocalRejection()
        return json.dumps(result(ids))

    stack.hub.llm.bind_chat(worker)
    first = extract(stack, batch_size=7)
    second = extract(stack, batch_size=7)
    third = extract(stack, batch_size=7)
    assert [len(a) for a in calls] == [7, 3, 1]
    assert first['split'] and second['split'] and not first['poisoned']
    assert first['processed_turns'] == second['processed_turns'] == 0
    assert third['processed_turns'] == 1 and count(stack) == 1
    assert [t.id for t in stack.db.list_unextracted_evidence(UMO)] == [t.id for t in turns[1:]]
    assert extract(stack, batch_size=7)['processed_turns'] == 7
    assert extract(stack, batch_size=7)['processed_turns'] == 2
    assert [x for row in calls[2:] for x in row] == [t.id for t in turns]
    assert count(stack) == 3 and not stack.db.list_unextracted_evidence(UMO)


@pytest.mark.parametrize('cause', [LocalRejection(503), LocalRejection(502, 'service_busy'),
                                   TimeoutError(), ConnectionError(), RuntimeError('502 structured_output_failed')])
def test_local_outage_retains_whole_batch(stack, cause):
    turns = add(stack, 7)
    calls = []

    async def offline(prompt, **kw):
        calls.append(len(json.loads(prompt)['evidence']))
        raise cause

    stack.hub.llm.bind_chat(offline)
    for _ in range(3):
        status = extract(stack, batch_size=7)
        assert not status['split'] and not status['deferred'] and not status['poisoned']
    assert calls == [7, 7, 7] and count(stack) == 0 and not stack.service._poison_counts
    assert stack.db.list_unextracted_evidence(UMO) == turns


def test_rejected_single_waits_for_a_clean_retry(stack):
    first = add(stack)[0]

    async def reject(prompt, **kw):
        raise LocalRejection()

    stack.hub.llm.bind_chat(reject)
    assert not extract(stack)['deferred']
    assert extract(stack)['deferred'] and count(stack) == 0
    more = add(stack, 3, age=300)
    assert len(stack.db.list_unextracted_evidence(UMO)) == 4

    async def valid(prompt, **kw):
        return json.dumps(result([item['id'] for item in json.loads(prompt)['evidence']]))

    stack.hub.llm.bind_chat(valid)
    assert extract(stack)['processed_turns'] == len(more)
    assert [r.id for r in stack.db.list_unextracted_evidence(UMO)] == [first.id]
    stack.service._deferred_until[first.id] = time.monotonic() - 1
    assert extract(stack)['processed_turns'] == 1 and count(stack) == 2


def test_unrelated_provider_rejection_unchanged(stack):
    turns = add(stack, 7)
    stack.p.config['provider_settings_background_llm_provider_id'] = 'other'

    async def reject(prompt, **kw):
        raise LocalRejection()

    stack.hub.llm.bind_chat(reject)
    for _ in range(3):
        result = extract(stack, batch_size=7)
        assert not result['split'] and not result['poisoned']
    assert stack.db.list_unextracted_evidence(UMO) == turns


def test_local_structured_rejection_from_openai_client(stack):
    import httpx

    client = pytest.importorskip('openai')
    first = add(stack, 7)
    response = httpx.Response(502, request=httpx.Request('POST', 'http://127.0.0.1:8085/v1/chat/completions'))
    body = {'code': 'structured_output_failed', 'type': 'server_error', 'message': 'test'}
    error = client.InternalServerError('rejected', response=response, body=body)
    calls = []

    async def reply(prompt, **kw):
        calls.append([t['id'] for t in json.loads(prompt)['evidence']])
        if len(calls) == 1:
            raise error
        return json.dumps(result(calls[-1]))

    stack.hub.llm.bind_chat(reply)
    assert extract(stack, batch_size=7)['split']
    assert extract(stack, batch_size=7)['processed_turns'] == 3
    assert calls[1] == [t.id for t in first[:3]] and count(stack) == 1


def test_preempted_extraction_expiry_preserves_evidence_for_next_tick(stack, monkeypatch):
    from chat_dynamics.sdk import gateway
    from chat_dynamics.services import budget as budget_module

    turns = add(stack, 4)

    async def run():
        budget = AgentBudgetScheduler(capacity=1)
        llm = stack.hub.llm
        llm.bind_budget(budget)
        started, calls = asyncio.Event(), []
        event = NS(umo=UMO, persona_id='p')

        async def chat(prompt, **kw):
            calls.append([item['id'] for item in json.loads(prompt)['evidence']])
            if len(calls) == 1:
                started.set()
                await asyncio.Event().wait()
            return json.dumps(result(calls[-1]))

        async def foreground():
            # Advance past the original grace + admission deadline (45 + 110).
            clock = NS(monotonic=lambda: time.monotonic() + 156, perf_counter=time.perf_counter)
            monkeypatch.setattr(gateway, 'time', clock)
            monkeypatch.setattr(budget_module, 'time', clock)

        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, event, time.time()) == 1
            await asyncio.wait_for(started.wait(), 2)
            await budget.run('reply', foreground, provider_id=PID)
            await asyncio.wait_for(llm._bg_q.join(), 2)
            assert llm.stats()['bg_expired'] == 1 and llm.stats()['errors'] == 0
            assert not stack.rt._inflight_extractions and not stack.rt._extract_cooldown_until
            assert stack.db.list_unextracted_evidence(UMO) == turns and count(stack) == 0
            assert not stack.service._poison_counts and not stack.service.last_error
            assert await schedule_extractions(stack.rt, event, time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 2)
            assert len(calls) == 2 and calls[0] == calls[1]
            assert not stack.db.list_unextracted_evidence(UMO) and count(stack) == 1
        finally:
            await llm.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("size,expected", [(14, 7), (34, 7), (35, 14), (55, 14), (56, 28), (78, 28), (140, 28)])
def test_local_backlog_is_bounded_and_rejoins_the_queue(stack, size, expected):
    add(stack, size)
    stack.p.config.update(extraction_min_turns=12, extraction_batch_size=7)
    observed = []

    async def run():
        llm = stack.hub.llm
        budget = AgentBudgetScheduler(capacity=2, reply_reserve=1)
        llm.bind_budget(budget)

        async def chat(prompt, **kw):
            assert not budget.foreground_busy() and kw["provider_id"] == PID
            batch = json.loads(prompt)["evidence"]
            assert len(batch) == 7
            observed.extend(v["id"] for v in batch)
            return json.dumps({"memories": [], "traits": [], "events": [], "culture": []})

        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id="p"), time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 4)
            assert len(set(observed)) == len(observed) == expected
            assert llm.stats()["bg_queued"] == (3 if expected == 28 else 1)
            assert not stack.rt._inflight_extractions and not llm._bg_owner_counts
            assert len(stack.db.list_unextracted_evidence(UMO, limit=200)) == size - expected
        finally:
            await llm.shutdown()

    asyncio.run(run())


def test_peak_rotates_same_account_only_and_yields_to_other_plugins(stack):
    other = "test:GroupMessage:two"
    private = "test:FriendMessage:private"
    external = "other:GroupMessage:x"
    blocked = "test:GroupMessage:disabled"
    ids = {}
    for key, age in [(UMO, 3900), (other, 3600), (private, 3200), (external, 6000), (blocked, 7000)]:
        ids[key] = {t.id for t in add(stack, 60, umo=key, persona=key, age=age)}
    stack.p.config.update(extraction_min_turns=12, access_control_disabled_ids=[blocked])
    order = []

    async def test():
        llm = stack.hub.llm

        async def another():
            order.append("world")

        async def chat(prompt, **kw):
            key = kw["umo"]
            if not order:
                assert llm.submit_background(another, plugin_id="world")
            order.append(key)
            batch = json.loads(prompt)["evidence"]
            assert set(row["id"] for row in batch) <= ids[key]
            return json.dumps(result([row["id"] for row in batch]))

        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id="speaker"), time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 4)
            assert order == [UMO, "world", other, private]
            assert all(r["persona_id"] == r["umo"] for r in stack.db.fetchall("SELECT persona_id,umo FROM memories"))
            assert (
                not stack.rt._inflight_extractions
                and len(stack.db.list_unextracted_evidence(external, limit=100)) == 60
            )
            assert len(stack.db.list_unextracted_evidence(blocked, limit=100)) == 60
        finally:
            await llm.shutdown()

    asyncio.run(test())


@pytest.mark.parametrize(
    "interrupt", ["expire", "denied", "threshold", "provider", "cooldown", "cancel", "fewer", "local_failure", "slow"]
)
def test_peak_followup_rechecks_inputs_and_never_acknowledges_dropped_work(stack, interrupt, monkeypatch):
    from dynamics_memory.services import runtime_bg

    add(stack, 70)
    stack.p.config.update(extraction_min_turns=12, extraction_batch_size=7)
    observed = []

    async def test():
        llm = stack.hub.llm

        async def alter():
            assert UMO in stack.rt._inflight_extractions
            if interrupt == "expire":
                monkeypatch.setattr(runtime_bg, "time", NS(monotonic=lambda: time.monotonic() + 51, time=time.time))
            elif interrupt == "denied":
                stack.p.config["access_control_disabled_ids"] = [UMO]
            elif interrupt == "threshold":
                stack.p.config["extraction_min_turns"] = 15
            elif interrupt == "provider":
                stack.p.config["provider_settings_background_llm_provider_id"] = "elsewhere"
            elif interrupt == "cooldown":
                stack.rt._extract_cooldown_until[UMO] = time.time() + 60
            elif interrupt == "cancel":
                assert stack.rt.handle.llm.cancel_plugin() == 1
            elif interrupt == "fewer":
                stack.db.execute("UPDATE evidence SET hidden=1 WHERE id>35")

        async def chat(prompt, **kw):
            observed.extend(row["id"] for row in json.loads(prompt)["evidence"])
            if interrupt == "local_failure":
                raise LocalRejection()
            if interrupt == "slow":
                monkeypatch.setattr(runtime_bg, "time", NS(monotonic=lambda: time.monotonic() + 21, time=time.time))
            elif len(observed) == 7:
                assert llm.submit_background(alter, plugin_id="world")
            return json.dumps(result(observed))

        llm.bind_chat(chat)
        try:
            assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id="p"), time.time()) == 1
            await asyncio.wait_for(llm._bg_q.join(), 4)
            assert len(observed) == 7 and llm.stats()["errors"] == int(interrupt == "local_failure")
            assert stack.db.fetchone("SELECT count(*) AS n FROM evidence WHERE extracted=0")["n"] == (
                70 if interrupt == "local_failure" else 63
            )
            assert not stack.rt._inflight_extractions and not llm._bg_owner_counts
            if interrupt == "cooldown":
                assert stack.rt._extract_cooldown_until[UMO] > time.time()
            if interrupt == "local_failure":
                assert stack.rt._extract_cooldown_until[UMO] > time.time()
                retried = []

                async def valid(prompt, **kw):
                    retried.extend(row["id"] for row in json.loads(prompt)["evidence"])
                    return json.dumps(result(retried))

                llm.bind_chat(valid)
                assert await schedule_extractions(stack.rt, NS(umo=UMO, persona_id="p"), time.time() + 20) == 1
                await asyncio.wait_for(llm._bg_q.join(), 4)
                assert retried == observed[:3] and count(stack) == 1 and llm.stats()["errors"] == 1
                assert not stack.rt._inflight_extractions and not stack.rt._extract_cooldown_until
        finally:
            await llm.shutdown()

    asyncio.run(test())
