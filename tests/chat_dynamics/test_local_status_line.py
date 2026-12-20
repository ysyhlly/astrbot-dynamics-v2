"""Only a validated, local, single-line comment can reach the status card."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services.local_tasks import JSON_TASKS, MODEL, QWEN, status_note


class NoteProvider:
    def __init__(self, value, finish):
        self.value = value
        self.finish = finish
        self.calls = []
        self.provider_config = dict(enable=True, model=MODEL, id=QWEN, api_base='http://127.0.0.1:8085/v1',
                                    custom_extra_body=dict(seed=7, response_format={'type': 'json_object'}))

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs['request_max_retries'] == 1 and '只返回' not in kwargs['prompt']
        assert self.provider_config['custom_extra_body'] == dict(seed=7, temperature=0, top_p=0.85,
                                                               reasoning_effort='none', max_tokens=128)
        return NS(completion_text=self.value, raw_completion={'choices': [{'finish_reason': self.finish}]})


def make_note(provider):
    ctx = NS(get_provider_by_id=lambda pid: provider if pid == QWEN else None)
    prompt = '- 今天下午一起练琴吧。\n只返回 {"note":"一句短评"}。'
    return asyncio.run(status_note(ctx, prompt, '测试人设'))


def test_one_local_request_with_programmatic_escaping():
    provider = NoteProvider('琴声像是"猫"在唱。', 'stop')
    _, result = make_note(provider)
    assert json.loads(result) == {'note': provider.value}
    assert len(provider.calls) == 1 and provider.provider_config['custom_extra_body']['response_format']
    assert 'status_note' not in JSON_TASKS and 'status_pool' in JSON_TASKS


@pytest.mark.parametrize('value,finish', [
    ('', 'stop'), ('文字', 'length'), ('短评\n解释', 'stop'), ('https://example.invalid', 'stop'),
    ('@成员', 'stop'), ('编号123456', 'stop'), ('今天下午一起练琴吧。', 'stop'), ('字' * 41, 'stop'),
    ('{"note": "意外格式"}', 'stop'), ('<think>内部信息', 'stop'), ('GroupMessage', 'stop'),
])
def test_no_retries_or_partial_text(value, finish):
    provider = NoteProvider(value, finish)
    with pytest.raises(ValueError):
        make_note(provider)
    assert len(provider.calls) == 1
