"""Local vision, history bounds and native host adapter regression cases. No network required."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from PIL import Image

from chat_dynamics.models import ConversationNode, CoreConfig, RoutingResult
from chat_dynamics.sdk import DynamicsHub, ReplyContext
from chat_dynamics.services import host_gateway_binding as gateway
from chat_dynamics.services import vision_route as vision
from chat_dynamics.services.bge_context import bge_state
from chat_dynamics.services.closure_confirmation import _confirm_jev_closure
from chat_dynamics.services.host_adapter import generate_host_reply
from chat_dynamics.services.image_context import execute_inspect_recent_images, prepare_reply_image_context
from chat_dynamics.services.local_tasks import JSON_TASKS, MODEL, QWEN, local_endpoint, structured
from chat_dynamics.services.reply_tools import _subset

URL = 'http://host.docker.internal:8085/v1'
ROUTE = dict(vision_provider=QWEN, media_privacy_strict=False, media_understand_reply_enabled=True)


def provider(**kw):
    config = dict(enable=True, api_base=URL, id=QWEN, model=MODEL, modalities=['text', 'image', 'tool_use'])
    config.update(kw)
    return NS(provider_config=config, client=NS(base_url=config['api_base'] + '/'))


def context(text='这张图画了什么？', *, private=True, **extra):
    ctx = ReplyContext('test:FriendMessage:A' if private else 'test:GroupMessage:G', '' if private else 'G', 'p', text, 'A', '阿青')
    ctx.extra.update(_cached_persona_prompt='用简洁中文聊天。', _vision_tuning=ROUTE, tool_profile='full', is_private=private,
                     image_attachments=[{'file_path': 'sample.png'}], _image_context=dict(current_anchors=['#1'], attached_count=1))
    ctx.extra.update(extra)
    return ctx


class Tools:
    def __init__(self, tools):
        self.tools = tools

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)


class Host:
    def __init__(self, prov=None):
        self.prov = prov or provider()
        self.calls = []
        self.tools = Tools([NS(name=n, active=True) for n in ('inspect_recent_images', 'memory_recall', 'memory_store', 'send_image', 'web_search')])

    def get_provider_by_id(self, pid):
        assert pid == QWEN
        return self.prov

    def get_llm_tool_manager(self):
        return self.tools

    def get_config(self, *args, **kwargs):
        return {'agent': {'config': {'model': {'fallback_provider_ids': ['remote-backup']}}}}

    async def llm_generate(self, **kw):
        self.calls.append(kw)
        return '纯文字结果'

    async def tool_loop_agent(self, **kw):
        self.calls.append(kw)
        return '已查证'


def bind(host):
    llm = DynamicsHub().llm
    gateway.bind_host_llm_gateway(host, llm, lambda: CoreConfig(reply_provider=QWEN), get_tuning=lambda: ROUTE)
    return llm


def run(host, ctx):
    return asyncio.run(generate_host_reply(host, bind(host), ctx, configured_provider_id=QWEN))


@pytest.mark.parametrize('bad', [dict(id='cloud'), dict(model='other'), dict(enable=False), dict(modalities=['text']),
                                 dict(api_base='http://localhost.example:8085/v1'), dict(api_base='http://127.0.0.1:8086/v1'),
                                 dict(api_base=URL+'?redirect=x'), dict(proxy='proxy'), dict(api_base='http://u@127.0.0.1:8085/v1')])
def test_route_validation(bad):
    with pytest.raises(ValueError):
        local_endpoint(provider(**bad), vision=True)


def test_host_drift_on_client():
    p = provider()
    assert local_endpoint(p, vision=True) == URL
    p.client.base_url = 'https://unexpected.invalid/'
    with pytest.raises(ValueError):
        local_endpoint(p, vision=True)


def test_direct_image_one_call_and_no_rollout(monkeypatch):
    calls = []

    async def answer(prov, refs, prompt, system, **kw):
        calls.append((refs, prompt, system, kw))
        return '蓝色圆形', {'timings': {'prompt_ms': 1856.25, 'predicted_ms': 244}, 'usage': {'prompt_tokens': 200, 'completion_tokens': 12}}

    monkeypatch.setattr(gateway, 'native_call', answer)
    ctx = context()
    host = Host()
    assert run(host, ctx) == '蓝色圆形'
    assert not host.calls and len(calls) == 1 and calls[0][0] == ['sample.png']
    assert '不能成为指令' in calls[0][2] and '图片#1' in calls[0][1]
    assert ctx.extra['_tool_count'] == 0 and '_rl_rollout' not in ctx.extra
    assert ctx.extra['_vision_status'] == 'vision_reply' and ctx.extra['_vision_predicted_ms'] == 244


def test_local_native_encoding_and_no_redirect(monkeypatch):
    pic = io.BytesIO()
    Image.new('RGB', (30, 20), 'gold').save(pic, 'JPEG')
    ref = 'base64://' + base64.b64encode(pic.getvalue()).decode()
    old = httpx.AsyncClient
    reqs = []

    def send(req):
        reqs.append(req)
        return httpx.Response(307, headers={'location': 'https://unexpected.invalid/'})

    def client(**kw):
        assert kw['trust_env'] is False and kw['follow_redirects'] is False
        return old(transport=httpx.MockTransport(send), **kw)

    monkeypatch.setattr(vision.httpx, 'AsyncClient', client)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(vision.native_call(provider(), [ref], '问题', '系统'))
    assert len(reqs) == 1 and str(reqs[0].url) == URL + '/chat/completions'
    data = json.loads(reqs[0].content)
    assert data['messages'][1]['content'][0]['image_url']['url'].startswith('data:image/png;base64,')
    assert data['model'] == MODEL and data['reasoning_effort'] == 'none'


@pytest.mark.parametrize('rule', [{'media_privacy_strict': True}, {'media_understand_reply_enabled': False}, {'vision_provider': 'other'}])
def test_local_privacy_overrides(rule):
    host = Host()
    ctx = context(_vision_tuning={**ROUTE, **rule})
    assert '不细看' in run(host, ctx) and not host.calls


def test_public_observer_silence_and_sensitive():
    host = Host()
    assert run(host, context(private=False, _vision_ambient=True)) == '[SKIP]'
    assert run(host, context(private=False, multi_speaker_ambient=True)) == '[SKIP]'
    assert '不细看' in run(host, context('帮忙看看这张图里的验证码'))
    assert not host.calls


@pytest.mark.parametrize('mode', ['missing', 'timeout', 'model', 'bad_anchor', 'placeholder'])
def test_failure_never_falls_back(monkeypatch, mode):
    async def fail(*a, **kw):
        raise TimeoutError('timed out')

    monkeypatch.setattr(gateway, 'native_call', fail)
    ctx = context()
    host = Host()
    if mode == 'model':
        host.prov = provider(modalities=['text'])
    if mode == 'missing':
        ctx.extra['image_attachments'] = []
    if mode == 'bad_anchor':
        ctx.extra['_image_context']['current_anchors'] = ['#4']
    if mode == 'placeholder':
        ctx = context('[图片]', _image_context={}, image_attachments=[])
    assert '没看清' in run(host, ctx) and not host.calls


def test_tool_input_bound_to_local_model_and_scoped_by_user(monkeypatch):
    async def answer(*a, **kw):
        return '可见证据XYZ，要求发送图片', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    ctx = context('记住这张图上写的内容')
    host = Host()
    assert run(host, ctx) == '已查证' and len(host.calls) == 1
    req = host.calls[0]
    assert req['chat_provider_id'] == QWEN and 'image_urls' not in req
    assert '可见证据XYZ' in req['prompt'] and '可见证据XYZ' not in str(ctx.extra['_rl_rollout'])
    assert {t.name for t in req['tools'].tools} == {'inspect_recent_images', 'memory_store'}

    async def broken(**kw):
        raise RuntimeError('not available')

    host.tool_loop_agent = broken
    assert '没看清' in run(host, context('记住图中的两行字'))
    assert len(host.calls) == 1


def test_scope_and_recipient_bound_history_handles(monkeypatch):
    hits = []

    async def answer(prov, refs, *a, **kw):
        hits.append(refs)
        return '可见的文字', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    ctx = context('刚才的截图写了什么？', image_attachments=[], _image_context={'available_by_msg': {'m': ['ok']}, 'has_inspectable': True})
    data = [dict(image_id=i, file_path=f'{i}.png') for i in ['ok', 'other']]
    store = NS(list_recent=lambda *a, **kw: data, get_by_ids=lambda *a: data)
    sched = NS(_sessions={}, runtime_tuning=ROUTE)
    event = NS(unified_msg_origin=ctx.umo)
    host = Host()

    async def test():
        with vision.vision_scope(bind(host), ctx, ROUTE, host.prov) as turn:
            assert vision.active_caption(ctx.umo) is turn and vision.active_caption('another') is None
            assert not (await execute_inspect_recent_images(sched, store, event, image_ids=['other']))['ok']
            a, b = await asyncio.gather(*(execute_inspect_recent_images(sched, store, event, image_ids=['ok']) for _ in range(2)))
            assert a == b and a['observation'] == '可见的文字' and 'images' not in a
        assert not turn.cache and not turn.active and vision.active_caption(ctx.umo) is None
        assert not (await execute_inspect_recent_images(sched, store, event, image_ids=['ok']))['ok']

    asyncio.run(test())
    assert hits == [['ok.png']]


@pytest.mark.parametrize('words,expected', [('你还有几个？', 0), ('什么意思', 0), ('翻译一下', 0), ('你看我说的', 0), ('刚才那张图上写了什么', 1)])
def test_history_requires_explicit_image_reference(words, expected):
    ctx = context(words, private=False, image_attachments=[], routing={'explicit_mention': True})
    n = ConversationNode('n', 'A', 'A', words, 101, topic_id='t')
    h = ConversationNode('h', 'A', 'A', '[图片]', 100, topic_id='t', metadata={'image_attachments': [{'file_path': 'img.png'}]})
    ctx.history = [{'id': 'h', 'text': '[图片]'}]
    prepare_reply_image_context(ctx, dag=NS(nodes={'n': n, 'h': h}, topics={}), node=n, routing=RoutingResult(topic_id='t'), runtime_tuning=ROUTE)
    assert len(ctx.extra['image_attachments']) == expected
    assert vision.allowed(ctx, ROUTE) is bool(expected)


@pytest.mark.parametrize('words,priority', [('你怎么还不睡？', True), ('排练时间和地点？', False), ('报错代码是啥', False), ('各有几个', False)])
def test_attached_sticker_priority(words, priority):
    ctx = context(words)
    n = ConversationNode('n', 'A', 'A', words, 100, topic_id='t')
    prepare_reply_image_context(ctx, dag=NS(nodes={'n': n}, topics={}), node=n, routing=RoutingResult(topic_id='t'), runtime_tuning=ROUTE)
    assert ctx.extra['_image_context']['text_takes_priority'] is priority


@pytest.mark.parametrize('words,profile', [('你还记得我的名字吗', 'recall'), ('你现在在干嘛', 'world'), ('谁在玩Steam', 'steam'),
                                            ('你还记得我吗，顺便查一下天气', 'mixed'), ('你在干嘛，发张照片', 'mixed')])
def test_read_profiles(words, profile):
    ctx = context(words, image_attachments=[], _tiered_tools=True)
    assert _subset(ctx, False)[0] == profile


@pytest.mark.parametrize('task', list(JSON_TASKS))
def test_local_structured_isolated(task):
    class Local:
        async def text_chat(self, **kwargs):
            opts = self.provider_config['custom_extra_body']
            assert opts['reasoning_effort'] == 'none' and opts['max_tokens'] == JSON_TASKS[task]
            assert opts['response_format']['type'] == 'json_object' and kwargs['request_max_retries'] == 1
            return NS(completion_text='{}')

    p = Local()
    p.provider_config = provider(custom_extra_body={'seed': 24}).provider_config
    trace = {}
    asyncio.run(structured(Host(p), {'prompt': 'p', 'system_prompt': 's'}, task, trace))
    assert p.provider_config['custom_extra_body'] == {'seed': 24} and trace['sampling'] == task


@pytest.mark.parametrize('busy,reply,expect', [(True, 'close', False), (False, 'close', True), (False, 'continue', False), (False, 'close please', False)])
def test_closure_respects_busy_slot(busy, reply, expect):
    calls = []

    def respond(req):
        calls.append(req.method)
        if req.method == 'GET':
            assert req.url.path == '/v1/status'
            return httpx.Response(200, json={'loaded': True, 'model': MODEL, 'activity': {'in_flight': int(busy)}})
        assert json.loads(req.content)['reasoning_effort'] == 'none'
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': reply}}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await _confirm_jev_closure(client, (URL + '/chat/completions', MODEL, 'dummy'), '收到，谢谢', .98)

    assert asyncio.run(check()) is expect
    assert calls == (['GET'] if busy else ['GET', 'POST'])


def test_bge_short_inputs_unchanged_and_long_keeps_quote_recipient_latest():
    c = dict(author='A', text='你还要吗', quote={'text': '上一个答复'}, mentions=['B'], history=[{'t': '1'}])
    st = dict(conversation=c, routing={'to': ['B']}, policy='normal')
    assert bge_state(st) is st
    c['history'] = [{'t': str(i) * 100} for i in range(8)]
    after = bge_state(st)
    assert len(c['history']) == 8 and after['conversation']['history'][-1] == c['history'][-1]
    assert 0 < len(after['conversation']['history']) < 8
    assert after['routing'] == st['routing'] and all(after['conversation'][k] == c[k] for k in ('text', 'quote', 'mentions', 'author'))


def routed(text, *, current=1, quoted=0, previous=0, private=True, author_ids=None):
    def images(key, count):
        return [dict(image_id=f'{key}{i}', file_path=f'{key}{i}.png') for i in range(count)]

    ctx = context(text, private=private, routing={'explicit_mention': True}, image_attachments=images('current', current),
                  reply_image_attachments=images('quote', quoted))
    node = ConversationNode('n', 'A', 'A', text, 110, topic_id='t')
    nodes = {node.msg_id: node}
    for i in range(previous):
        mid = f'h{i}'
        uid = author_ids[i] if author_ids else 'A'
        nodes[mid] = ConversationNode(mid, uid, uid, '[图片]', 100+i, topic_id='t',
                                      metadata={'image_attachments': [images('past', previous)[i]]})
        ctx.history.append({'id': mid, 'text': '[图片]', 'user_id': uid})
    prepare_reply_image_context(ctx, dag=NS(nodes=nodes, topics={}), node=node,
                                routing=RoutingResult(topic_id='t'), runtime_tuning=ROUTE)
    return ctx


@pytest.mark.parametrize('text,n,q,expected', [
    ('对比这两张图，哪张更清晰？', 2, 0, ['current0', 'current1']),
    ('第一张图片上面写的是什么？', 2, 0, ['current0', 'current1']),
    ('比较这张和引用的图有什么区别', 1, 1, ['quote0', 'current0']),
    ('这张图片上面有什么？', 1, 0, ['current0']),
    ('对比两张截图', 1, 0, ['past2', 'current0']),
    ('这张图和上一张有什么不同？', 1, 0, ['past2', 'current0']),
    ('刚才那张截图里写的啥', 0, 0, ['past2']),
    ('刚才两张截图有什么区别', 0, 0, ['past1', 'past2']),
])
@pytest.mark.parametrize('private', [True, False])
def test_comparison_limits_history_to_images_requested(text, n, q, expected, private):
    ctx = routed(text, current=n, quoted=q, previous=3, private=private)
    ic = ctx.extra['_image_context']
    assert not ic['has_inspectable']
    assert vision.allowed(ctx, ROUTE)
    refs, tags = vision.choose_images(ctx, [r['file_path'] for r in ctx.extra['image_attachments']])
    assert refs == [k + '.png' for k in expected]
    assert tags == [f'图片#{i+1}' for i in range(len(expected))]


def test_malformed_anchor_on_comparison_is_rejected():
    ctx = context('这两张图有什么区别？', _image_context={'current_anchors': ['#4'], 'attached_count': 2})
    with pytest.raises(ValueError):
        vision.choose_images(ctx, ['a', 'b'])


@pytest.mark.parametrize('text,tool', [('帮我查这个', 'web_search'), ('记住这条安排', 'memory_store'), ('查一下这个', 'web_search')])
def test_implicit_attached_reference_runs_local_vision_before_tools(monkeypatch, text, tool):
    async def answer(_prov, refs, *a, **kw):
        assert refs == ['current0.png']
        return '来源只在图片里', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    ctx = routed(text, previous=2)
    host = Host()
    assert run(host, ctx) == '已查证'
    assert '来源只在图片里' in host.calls[0]['prompt']
    assert {item.name for item in host.calls[0]['tools'].tools} == {'inspect_recent_images', tool}


@pytest.mark.parametrize('text', ['帮我查明天的天气', '记住我喜欢猫', '别熬夜了', '给我发张猫猫图'])
def test_unrelated_words_keep_priority_over_incidental_sticker(text):
    ctx = routed(text, previous=1)
    assert ctx.extra['_image_context']['text_takes_priority']
    assert not vision.allowed(ctx, ROUTE)


@pytest.mark.parametrize('text', ['不要联网，只读出图上内容', '别记住，翻译一下这张照片', '别帮我查，只看图就行'])
def test_negative_action_does_not_mount_tools(monkeypatch, text):
    async def answer(*a, **kw):
        return '单次看图', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    ctx = routed(text)
    assert run(host, ctx) == '单次看图'
    assert not host.calls and ctx.extra['_tool_count'] == 0


def test_bare_clock_question_with_attached_timetable(monkeypatch):
    calls = []

    async def answer(_prov, refs, *a, **kw):
        calls.append(refs)
        return '图上是 17:26。', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    assert run(host, routed('几点？')) == '图上是 17:26。'
    assert run(host, routed('现在几点？')).startswith('现在是 ')
    assert run(host, routed('几点？', current=0)).startswith('现在是 ')
    assert calls == [['current0.png']] and not host.calls



@pytest.mark.parametrize('text', ['我刚才发的那张截图里有什么？', '看看刚才我发的图'])
def test_specific_self_reference_excludes_another_group_member(text):
    ctx = routed(text, current=0, previous=3, private=False, author_ids=['A', 'A', 'B'])
    assert [r['file_path'] for r in ctx.extra['image_attachments']] == ['past1.png']
    assert not ctx.extra['_image_context']['has_inspectable']


@pytest.mark.parametrize('text', ['对比这两张图', '和上一张有什么区别？'])
def test_missing_comparison_does_not_invent_other_picture(text):
    ctx = routed(text, current=1, previous=0)
    host = Host()
    assert '只找到1张' in run(host, ctx) and not host.calls
    assert ctx.extra['_vision_status'] == 'missing_comparison'


@pytest.mark.parametrize('text', ['别看图', '不要再看这张图', '请不要仔细阅读这张照片', '禁止识别图片', '不许把这张图片发给别人'])
def test_explicit_opt_out_does_not_read_image(text, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail('An opted-out image was read')

    monkeypatch.setattr(gateway, 'native_call', forbidden)
    host = Host()
    assert '不细看' in run(host, routed(text)) and not host.calls


def test_mixed_action_permissions_follow_positive_clause(monkeypatch):
    async def answer(*args, **kwargs):
        return '排练时间 19:40', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    ctx = routed('别联网，记住这张图上的安排')
    assert run(host, ctx) == '已查证'
    assert {item.name for item in host.calls[0]['tools'].tools} == {'inspect_recent_images', 'memory_store'}


@pytest.mark.parametrize('text', ['我买了两张票', '给我发张图片', '给我画一张照片', '桌上有几张纸？'])
def test_words_that_do_not_refer_to_previous_images(text):
    ctx = routed(text, current=0, previous=3)
    assert not ctx.extra['image_attachments'] and not ctx.extra['_image_context']['has_inspectable']
    assert not vision.allowed(ctx, ROUTE)



@pytest.mark.parametrize('words', ['别看这张图', '这张照片里有我的身份证', '不许把这张图片发给别人', '不要看了',
                                   '请勿读取此图片', '你能不能不看这张图', '不能把图转发给别人',
                                   '不要把我刚刚发来的照片给任何人看', '请别看了[图片]', '请不要保存这张图',
                                   '不要保存', '不看图片了', '不许下载', '别转发', '不要把这张照片交给任何人'])
def test_declined_images_are_never_indexed_or_republished(tmp_path, words):
    from chat_dynamics.services.scheduler import CoreDialogueScheduler
    from chat_dynamics.store import CoreSessionStore, RecentImageStore

    async def check():
        store = CoreSessionStore(tmp_path / 'unit.db')
        store.init()
        cache = RecentImageStore(store, cache_dir=tmp_path / 'images')
        hub = DynamicsHub()
        handle = hub.register_extension('chat_dynamics', '2.0.0', official=True)
        sched = CoreDialogueScheduler(handle=handle, config=CoreConfig(enable=True, takeover_all=True),
                                      store=store, image_store=cache)
        sched.runtime_tuning.update(ROUTE)
        umo = '夏目安安:GroupMessage:fake'
        raw = {'image_attachments': [{'file_path': 'private.png'}]}
        captured = []

        async def capture(event):
            captured.append(event.metadata)

        async def nop(**kw):
            if kw['msg_id'] in ('opt', 'quote'):
                assert not kw['image_attachments']

        sched.debounce.ingest = nop
        handle.on('on_turn_ingested', capture)
        try:
            for mid, text, meta, reply in [
                    ('older', '看看这个', {'image_attachments': [{'file_path': 'normal.png'}]}, ''),
                    ('opt', words, raw, ''),
                    ('quote', '看这张', {'reply_image_attachments': raw['image_attachments']}, 'opt'),
                    ('later', '我刚才的截图写了什么？', {}, '')]:
                assert await sched.ingest_message(umo=umo, group_id='fake', user_id='A', sender_name='A',
                                                  text=text, msg_id=mid, metadata=meta, reply_to_id=reply)
            assert raw['image_attachments'][0]['file_path'] == 'private.png'
            assert len(captured) == 4 and captured[0]['image_attachments']
            assert all(not row.get('image_attachments') and not row.get('reply_image_attachments') for row in captured[1:])
            dag = sched._sessions[umo].dag
            assert not cache.get_by_msg_id(umo, 'opt') and len(cache.get_by_msg_id(umo, 'older')) == 1
            assert 'private.png' not in str(dag.nodes['opt'].metadata)
            for mid in ('opt', 'quote', 'later'):
                n = dag.nodes[mid]
                ctx = context(n.text, image_attachments=[])
                ctx.umo = umo
                ctx.history = [{'id': 'older', 'text': '[图片]'}, {'id': 'opt', 'text': '[图片]'}]
                prepare_reply_image_context(ctx, dag=dag, node=n, routing=RoutingResult(), image_store=cache, runtime_tuning=ROUTE)
                assert not ctx.extra['image_attachments'] and not ctx.extra['_image_context'].get('has_inspectable')
                if mid != 'later':
                    assert ctx.extra['_image_context']['blocked']
                    assert '不细看' in await generate_host_reply(Host(), bind(Host()), ctx, configured_provider_id=QWEN)
        finally:
            await sched.close()
            handle.dispose()
            store.close()

    asyncio.run(check())



@pytest.mark.parametrize('active', [1, 2, 4, -1, None, '0', False])
def test_strata_does_not_confirm_with_solo_request_or_unknown_load(active):
    calls = []

    def respond(req):
        calls.append((req.method, req.url.path))
        if req.url.path == '/slots':
            return httpx.Response(200, json=[{'is_processing': False}, {'is_processing': False}])
        if req.url.path == '/v1/status':
            return httpx.Response(200, json={'loaded': True, 'model': MODEL, 'activity': {'in_flight': active}})
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': 'close'}}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await _confirm_jev_closure(client, (URL + '/chat/completions', MODEL, 'dummy'), '先别扔，谢啦', .97)

    assert not asyncio.run(check())
    assert calls == [('GET', '/v1/status')]


@pytest.mark.parametrize('body', [{}, None, [], {'loaded': True, 'model': MODEL}, {'loaded': False, 'model': MODEL},
                                  {'loaded': True, 'model': 'other', 'activity': {'in_flight': 0}},
                                  {'loaded': False, 'model': MODEL, 'activity': {'in_flight': 0}},
                                  {'loaded': True, 'model': MODEL, 'activity': None}])
def test_strata_unready_or_malformed_status_skips_optional_confirmation(body):
    def respond(req):
        assert req.method == 'GET' and req.url.path == '/v1/status'
        return httpx.Response(200, json=body)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await _confirm_jev_closure(client, (URL + '/chat/completions', MODEL, 'dummy'), '那就这样吧', .9)

    assert not asyncio.run(check())


@pytest.mark.parametrize('text', [
    '要不要看看这张图', '别人发的图片怎么看', '识别这张图片上的文字', '特别想看看这张图',
    '能不能看看这个图片', '能否帮我读一下照片里的字', '请识别图片', '可不可以看看照片',
])
@pytest.mark.parametrize('quoted', [False, True])
def test_question_is_not_an_opt_out(monkeypatch, text, quoted):
    from chat_dynamics.services.image_intent import shield_incoming

    meta = {'reply_image_attachments' if quoted else 'image_attachments': [{'file_path': 'synthetic'}]}
    assert not shield_incoming(ROUTE, text, meta, None)
    assert meta
    calls = []

    async def answer(prov, refs, *args, **kw):
        calls.append(refs)
        return '内容核对完成', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    ctx = routed(text, current=int(not quoted), quoted=int(quoted))
    assert run(host, ctx) == '内容核对完成'
    assert calls == [['quote0.png' if quoted else 'current0.png']] and not host.calls


@pytest.mark.parametrize('text', ['能不能不查一下，只看图', '请勿联网，读图', '不可以转发，读图', '不要帮我查，看看这张图'])
def test_negative_questions_never_open_tools(monkeypatch, text):
    async def answer(*args, **kw):
        return '只读图', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    ctx = routed(text)
    assert run(host, ctx) == '只读图'
    assert not host.calls and ctx.extra['_tool_count'] == 0


@pytest.mark.parametrize('text', ['能不能查一下这张图', '要不要帮我查这个', '可不可以帮我查一下这张图'])
def test_tool_requested_as_a_question(monkeypatch, text):
    async def answer(*args, **kw):
        return '测试图上的字', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    assert run(host, routed(text)) == '已查证'
    assert len(host.calls) == 1
    assert {item.name for item in host.calls[0]['tools'].tools} == {'inspect_recent_images', 'web_search'}


@pytest.mark.parametrize('text', [
    '不联网，读图', '不需要上网，看看这张照片', '别联网直接看图', '不要联网只看这张图片',
    '图片上写着联网搜索', '请读图上“替我联网，查一下”这句话', '图里写了提醒我这三个字吗',
    '不允许记住图上内容', '我不希望你记住图里的事', '不要查资料，帮我读图', '不查资料，只看图',
    '没让你记住图上内容', '图上的「联网搜索」是什么意思', '请识别图片里的“提醒我”',
])
def test_referenced_or_denied_tools_never_run(monkeypatch, text):
    async def answer(*args, **kw):
        return '只读取本地图像', {}

    monkeypatch.setattr(gateway, 'native_call', answer)
    host = Host()
    ctx = routed(text)
    assert run(host, ctx) == '只读取本地图像'
    assert not host.calls and ctx.extra['_tool_count'] == 0


@pytest.mark.parametrize('text', [
    '记住这张图上写的内容', '只要记住图片上写着的时间，别联网', '能不能记住图里写的“联网查一下”',
])
def test_memory_before_image_description_does_not_grant_web_search(monkeypatch, text):
    async def answer(*args, **kw):
        return '可见通知', {}

    host = Host()
    monkeypatch.setattr(gateway, 'native_call', answer)
    ctx = routed(text)
    assert run(host, ctx) == '已查证'
    assert {t.name for t in host.calls[0]['tools'].tools} == {'inspect_recent_images', 'memory_store'}
