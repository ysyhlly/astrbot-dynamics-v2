from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import UtteranceFeedback

QWEN = 'localhost/gemma-4-12b-it-qat'
UMO = 'test:GroupMessage:a'


@pytest.fixture
def plugin(tmp_path):
    hub = DynamicsHub()
    p = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={'feedback_distill_min_cases': 2})
    p.config.update(feedback_eval_provider_id=QWEN, feedback_distill_min_cases=2, provider_settings_background_llm_provider_id=QWEN)
    try:
        yield p
    finally:
        p.dispose()


def seed(p, n=2, *, umo=UMO, persona='anan', one=False, excluded=False):
    return [p.store.feedback.create_pending_utterance(UtteranceFeedback(
        umo=umo, persona_id=persona, replied_at=1000 + i * 3600, is_private=':FriendMessage:' in umo, target_member_id='u1' if one else f'u{i}',
        trigger_text=f'今天没睡好{i}', reply_text='先把闹钟关了吧。', window_status='evaluated', signal_type='explicit_positive',
        target_member_name='小陈', verdict='positive', confidence=.9, reward=.6, rl_excluded=excluded)) for i in range(n)]


def example(cases, *, cross=False):
    result = {'group_lessons': [], 'persona_global_lessons': []}
    result['persona_global_lessons' if cross else 'group_lessons'].append(dict(
        lesson_key='calm_reply', kind='tone', situation='对方表示累', guidance='接住困意，少作追问。', confidence=.9,
        source_feedback_ids=[c.id for c in cases]))
    return result


def run(p, reply, *, umo=UMO, force=False, hook=None):
    async def chat(prompt, **kwargs):
        assert kwargs['group_sampling'] == 'feedback_distill' and kwargs['provider_id'] == QWEN
        if hook:
            hook(json.loads(prompt))
        return json.dumps(reply, ensure_ascii=False)
    calls = []
    p.handle.hub.llm.set_usage_listener(calls.append)
    p.handle.hub.llm.bind_chat(chat)
    outcome = asyncio.run(p.runtime.feedback_distill.distill_lessons(umo, force=force))
    assert len(calls) == 1 and calls[0].call_type == 'feedback_distill' and calls[0].ok
    return outcome


def pending(p, umo=UMO):
    return p.store.feedback.list_undistilled_cases(umo, limit=120)


@pytest.mark.parametrize('bad', ['empty', 'missing_bucket', 'missing_ids', 'unknown_id', 'unknown_member', 'kind'])
def test_invalid_unattributed_reply_remains_pending(plugin, bad):
    cases = seed(plugin)
    payload = example(cases)
    row = payload['group_lessons'][0]
    if bad == 'empty':
        payload = {}
    elif bad == 'missing_bucket':
        del payload['persona_global_lessons']
    elif bad == 'missing_ids':
        del row['source_feedback_ids']
    elif bad == 'unknown_id':
        row['source_feedback_ids'].append(99999)
    elif bad == 'unknown_member':
        row['member_id'] = 'elsewhere'
    else:
        row['kind'] = 'bad'
    result = run(plugin, payload)
    assert result['distilled_cases'] == 0 and 'error' in result and len(pending(plugin)) == 2


@pytest.mark.parametrize('private,single,global_count', [(True, False, 0), (False, True, 0), (False, False, 1)])
def test_private_or_single_member_lessons_cannot_transfer(plugin, private, single, global_count):
    origin = 'test:FriendMessage:xx' if private else UMO
    cases = seed(plugin, umo=origin, one=single)
    result = run(plugin, example(cases, cross=True), umo=origin)
    assert result['global_lessons'] == 0 and result['group_lessons'] == 1 - global_count
    assert result['queued_reviews'] == global_count
    if global_count:
        pending_review, = plugin.store.list_reviews(origin)["items"]
        result = plugin.runtime.extraction_service.approve_review(pending_review["id"])
        assert result["lesson"]["scope_type"] == "persona_global"
    assert not pending(plugin, origin)


def test_status_changed_in_flight(plugin):
    cases = seed(plugin)

    def revise(_data):
        plugin.store.execute("UPDATE utterance_feedback SET human_verdict='negative' WHERE id=?", (cases[0].id,))
    result = run(plugin, example(cases), hook=revise)
    assert result['skipped_reason'] == 'write_error' and len(pending(plugin)) == 2
    assert not plugin.store.feedback.list_active_lessons(UMO, persona_id='anan', include_global=True)


def test_failed_ack_rolls_back_lesson(plugin, monkeypatch):
    cases = seed(plugin)
    orig = plugin.store.feedback.mark_cases_distilled

    def fail(ids):
        orig(ids)
        raise sqlite3.OperationalError('interrupted')
    monkeypatch.setattr(plugin.store.feedback, 'mark_cases_distilled', fail)
    result = run(plugin, example(cases))
    assert result['skipped_reason'] == 'write_error' and len(pending(plugin)) == 2
    assert not plugin.store.feedback.list_active_lessons(UMO, persona_id='anan', include_global=True)


def test_eligible_distillation_bounded_and_persona_separated(plugin):
    seed(plugin, 2, excluded=True)
    seed(plugin, 2, persona='other')
    cases = seed(plugin, 17)
    batches = []
    reply = example(cases[:2])
    out = run(plugin, reply, hook=lambda d: batches.append([row['id'] for row in d['cases']]))
    assert out['distilled_cases'] == 12 and batches == [[c.id for c in cases[:12]]]
    assert len(pending(plugin)) == 9


def test_impression_uses_local_task(plugin):
    async def chat(prompt, **kw):
        assert kw['group_sampling'] == 'member_impression'
        return '{"summary":"平静"}'
    plugin.handle.hub.llm.bind_chat(chat)
    assert '平静' in asyncio.run(plugin.runtime.impression_service._invoke_llm(UMO, 'system', 'data'))
