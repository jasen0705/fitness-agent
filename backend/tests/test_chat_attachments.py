"""真实附件解码与对话运行，外部模型由隔离夹具替代，不证明模型识别准确率。"""
import json
from copy import deepcopy
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient
from test_agents import ScriptedProvider, call
from test_personal_intakes import audio, png

from fitness_agent.api import create_app
from fitness_agent.chat_attachments import OUTPUT_TOKENS, media_path
from fitness_agent.config import Settings
from fitness_agent.providers import ProviderError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """保留实际路由、归一化、LangGraph和SQLite，只隔离收费网络边界。"""
    calls, providers = [], []

    class Perception:
        """记录真实发送意图；可模拟识别失败，绝不连接外部服务。"""
        fail = False
        record = False
        transcript = '合成语音：今天想了解划船动作'
        reading: ClassVar[dict] = {'summary': '合成绿色图片', 'observed_text': '', 'warnings': ['无文字，无法确定训练组次']}

        def __init__(self, settings, db):
            """夹具保留相同调用签名。"""

        def json_completion(self, prompt, schema, frames, key, max_tokens):
            """返回结构合法的合成观察，源文件必须是归一化图片。"""
            calls.append(('image', prompt, frames, key))
            assert frames[0]['path'].endswith('media.jpg') and max_tokens == OUTPUT_TOKENS
            if self.fail:
                raise ProviderError('不应公开的供应商内部错误')
            return deepcopy(self.reading)

        def transcribe(self, path, offset, duration, key):
            """一秒静音使用预设转写，只验证数据传递。"""
            calls.append(('audio', str(path), duration, key))
            return {'text': self.transcript}

        def close(self):
            """没有外部连接。"""

    monkeypatch.setattr('fitness_agent.chat_attachments.BailianProvider', Perception)
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token='chat-attachment-test',
        api_key='fake-only', chat_model='fake-chat', chat_input_per_million=1, chat_output_per_million=2,
        vision_input_per_million=1, vision_output_per_million=2, asr_per_minute=.1, chat_review_enabled=False)
    app = create_app(settings, run_workers=False)

    def factory(settings, db, body):
        """真实Agent读取附件快照；不把自动转写添加到用户原话授权集合。"""
        def receipt_answer(messages, tools):
            """固定决策脚本验证工具链，不把测试脚本当作语义识别质量证明。"""
            return {'role': 'assistant', 'content': db.get('chat_turns', body.request_id)['attachment_record_result']['card']['text']}
        provider = ScriptedProvider([
            call('load_tools', {'names': ['record_training_attachment']}),
            call('record_training_attachment', {'source_quote': body.text}), receipt_answer
        ] if Perception.record else [{'role': 'assistant', 'content': '附件识别尚待核对，训练组次未知。'}])
        provider.settings = settings
        provider.close = lambda: None
        providers.append(provider)
        return provider

    app.state.chat_provider_factory = factory
    with TestClient(app, headers={'X-Access-Token': settings.access_token}) as client:
        yield app, client, calls, providers, Perception, settings


def upload(client, filename='synthetic.png', content=None, request='upload-test-0001', **scope):
    """使用正式multipart上传，默认上下文为旧版普通对话。"""
    return client.post('/api/chat/attachments', data={'request_id': request, 'thread_id': 'legacy', **scope},
                       files={'file': (filename, png() if content is None else content)})


def approved(client, source, text='请解释图片', request='message-test-001', **scope):
    """报价与发送分开，返回可用于幂等重试的完整请求。"""
    context = {'thread_id': 'legacy', **scope}
    quote = client.post(f"/api/chat/attachments/{source['id']}/quote", json={'text': text, **context})
    assert quote.status_code == 200, quote.text
    return {'text': text, 'request_id': request, 'attachment_id': source['id'],
            'attachment_quote_id': quote.json()['quote_id'], **context}


def training_reading():
    """完整日期来自页头，重复组和0kg原值保留，缺重量仍可记录实际次数。"""
    items = []
    for index, weight in enumerate(('20', '20', '0', None), 1):
        items.append({'exercise': '卧推', 'date': '2026-10-14', 'set_label': f'第{index}组',
                      'weight': weight, 'reps': '10', 'unit': 'kg' if weight is not None else None,
                      'reps_unit': 'repetitions', 'status': 'completed', 'observed_text': f'第{index}组已完成'})
    items += [{**items[0], 'reps': '0', 'observed_text': '0次'}, {**items[0], 'status': 'planned'}]
    return {'summary': '已完成训练记录页', 'observed_text': '2026-10-14 训练', 'training': {'items': items}}


@pytest.mark.parametrize(('page_kind', 'footer', 'accepted'), [
    ('unknown', '我在 训记 APP 记录日常训练\n长按扫码，查看本次记录吧！', 4),
    ('record', '', 4),
    ('plan', '', 0),
    ('unknown', '', 0),
])
def test_training_page_context_applies_without_per_set_checkmarks(setup, page_kind, footer, accepted):
    """同样的数字只在已识别的实际记录页可直接入账，旧版分享页页脚也能提供依据。"""
    app, client, _, providers, perception, _ = setup
    reading = training_reading()
    reading['observed_text'] += '\n' + footer
    reading['training']['page_kind'] = page_kind
    for index, item in enumerate(reading['training']['items'][:5], 1):
        item.update(status='unknown', observed_text=f'{index} 重量 × {item["reps"]}次')
    reading['training']['items'][-1]['status'] = 'incomplete'
    perception.reading, perception.record = reading, True
    source = upload(client).json()
    body = approved(client, source, text='记录这张图')
    assert client.post('/api/chat', json=body).status_code == 200
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    assert turn['attachment_record_result']['imported_sets'] == accepted
    assert len(app.state.db.list('external_sets')) == accepted
    assert any('0次' in row['reason'] for row in turn['attachment_record_result']['excluded_details'])
    packet = next(json.loads(row['content'])['current_state']['attachment'] for row in providers[0].seen[0][0]
                  if row['role'] == 'user' and 'current_state' in row['content'])
    assert packet['observation']['training']['items'][0]['status'] == ('completed' if accepted else 'unknown')
    if accepted:
        assert any(row['weight'] == 0 for row in app.state.db.list('external_sets'))
        again = approved(client, source, text='再试一下', request='retry-share-page')
        assert client.post('/api/chat', json=again).status_code == 200
        assert len(app.state.db.list('external_sets')) == accepted


def test_explicit_record_saves_clear_sets_before_feedback_without_redundant_questions(setup):
    """先可靠记账再让主Agent组织反馈，不因0kg或缺重量反复追问；重发不重复写组。"""
    app, client, calls, providers, perception, _ = setup
    perception.reading = training_reading()
    perception.record = True
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    assert turn['attachment_record_result']['imported_sets'] == 4
    assert len(app.state.db.list('external_sets')) == 4
    values = app.state.db.list('external_sets')
    assert sum(row['weight'] == 20 for row in values) == 2
    assert any(row['weight'] == 0 for row in values) and any(row['weight'] is None for row in values)
    assert len(providers) == 1 and turn['run_usage']['model_calls'] == 3
    assert turn['attachment_record_result']['write_status'] == 'saved'
    assert len(turn['attachment_record_result']['saved_sets']) == 4
    receipt_text = turn['attachment_record_result']['card']['text']
    assert '| 动作 | 重量 × 次数 | 组数 |' in receipt_text
    assert '20 kg × 10 次；0 kg × 10 次；重量未记录 × 10 次' in receipt_text
    assert '2 + 1 + 1 组' in receipt_text
    packet = next(json.loads(row['content'])['current_state']['attachment'] for row in providers[0].seen[0][0]
                  if row['role'] == 'user' and 'current_state' in row['content'])
    assert packet['record_result'] is None
    result = json.loads(next(row['content'] for row in reversed(providers[0].seen[-1][0]) if row['role'] == 'tool'))
    assert result['record_ids'] == turn['attachment_record_result']['record_ids']
    assert '最多一个主动追问' in providers[0].seen[0][0][0]['content']
    assert '待核对' not in turn['card']['text'] and '请确认' not in turn['card']['text']
    again = approved(client, source, text='记录一下', request='message-record-again')
    client.post('/api/chat', json=again)
    assert len(app.state.db.list('external_sets')) == 4
    assert app.state.db.get('chat_turns', again['request_id'])['attachment_record_result']['skipped_sets'] == 4
    assert len(calls) == 1


def test_saved_record_feedback_can_read_actual_history(setup):
    """本次写入和历史数据同时到达真实Agent，历史查询不触发额外识图。"""
    app, client, calls, _, perception, settings = setup
    perception.reading = training_reading()
    draft = client.post('/api/external-records/preview', json={
        'source_name': '合成历史', 'format': 'csv',
        'content': '日期,动作,重量,次数,单位\n2026-10-10,卧推,20,8,kg'}).json()
    assert client.post('/api/external-records/confirm', json={
        'preview_id': draft['preview_id'], 'accepted_row_ids': [row['row_id'] for row in draft['rows']]}).status_code == 200

    history_results = []

    def answer(messages, tools):
        """脚本只检验实际数据，不能当作真实模型语言质量证明。"""
        evidence = json.loads(next(row['content'] for row in reversed(messages) if row['role'] == 'tool'))
        history_results.append(evidence)
        return {'role': 'assistant', 'content': '这次4组已经记好。历史里还有10月10日的记录，但重量口径未注明，先不判断是否进步。最后一组大概还剩几次余力？'}

    provider = ScriptedProvider([call('load_tools', {'names': ['record_training_attachment', 'get_history']}),
                                call('record_training_attachment', {'source_quote': '记录一下'}),
                                call('get_history', {'query': '卧推'}), answer])
    provider.settings, provider.close = settings, lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    assert history_results and 'performances' in history_results[0], history_results
    assert {row['date'] for row in history_results[0]['performances']} == {'2026-10-10', '2026-10-14'}
    assert history_results[0]['summary']['recorded_sets_count'] == 5
    assert turn['run_usage']['model_calls'] == 4 and len(calls) == 1
    assert turn['card']['text'].count('？') == 1
    assert not any(child.get('performances') for child in turn['card']['cards'])


def test_two_large_histories_fit_generation_and_review_after_recording(setup):
    """两份大历史仍可供生成和复查，原记录不被当作回执卡片重复展示。"""
    from fitness_agent.context_management import estimate_tokens

    app, client, _calls, _providers, perception, settings = setup
    perception.reading = training_reading()
    rows = [{'date': '2026-10-10', 'exercise': exercise, 'weight': 20, 'reps': 8, 'unit': 'kg',
             '备注': '合成训练备注' * 80} for exercise in ('卧推', '器械推胸') for _ in range(30)]
    draft = client.post('/api/external-records/preview', json={
        'source_name': '合成长历史', 'format': 'json', 'content': json.dumps(rows, ensure_ascii=False)}).json()
    assert client.post('/api/external-records/confirm', json={
        'preview_id': draft['preview_id'], 'accepted_row_ids': [row['row_id'] for row in draft['rows']]}).status_code == 200

    def answer(messages, tools):
        """检查实际工具消息预算，不靠固定回复掩盖上下文溢出。"""
        assert estimate_tokens(messages, tools) + settings.chat_max_output_tokens <= settings.chat_context_budget_tokens
        return {'role': 'assistant', 'content': '本次4组已经保存。已查询实际历史，重量口径未注明，先不判断进步。'}

    def review(messages, tools):
        """两份训练历史都通过有界证据传给复查，不重复放进公开卡片。"""
        assert estimate_tokens(messages, tools) + settings.chat_max_output_tokens <= settings.chat_context_budget_tokens
        packet = json.loads(messages[-1]['content'])
        history_evidence = [row['result'] for row in packet['evidence'] if row['tool'] == 'get_history']
        assert len(history_evidence) == 2
        assert all(result['model_projection']['source_sets'] > 0 for result in history_evidence)
        assert not any(card.get('performances') for card in packet['cards'])
        return {'role': 'assistant', 'content': '{"status":"pass","issues":[]}'}

    provider = ScriptedProvider([
        call('load_tools', {'names': ['record_training_attachment', 'get_history']}),
        call('record_training_attachment', {'source_quote': '帮我存进训练历史，顺便说说表现'}),
        call('get_history', {'query': '卧推'}), call('get_history', {}), answer, review,
    ])
    provider.settings, provider.close = settings.model_copy(update={'chat_review_enabled': True, 'chat_review_mode': 'always'}), lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    body = approved(client, upload(client).json(), text='帮我存进训练历史，顺便说说表现')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed' and turn['card']['quality']['status'] == 'passed', turn.get('error')
    assert len(app.state.db.list('external_sets')) == 64
    assert not any(child.get('performances') for child in turn['card']['cards'])


def test_feedback_failure_preserves_successful_record_and_receipt(setup):
    """保存成功而分析服务失败时保留真实回执，同来源重试不会再加组。"""
    app, client, calls, _, perception, settings = setup
    perception.reading = training_reading()

    def unavailable(messages, tools):
        """模拟发生在记账之后的服务故障。"""
        assert len(app.state.db.list('external_sets')) == 4
        raise ProviderError('synthetic unavailable')

    provider = ScriptedProvider([call('load_tools', {'names': ['record_training_attachment']}),
                                call('record_training_attachment', {'source_quote': '记录一下'}), unavailable])
    provider.settings, provider.close = settings, lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed' and turn['feedback_status'] == 'unavailable'
    assert '已记录' in turn['card']['text'] and '分析这次暂时没生成' in turn['card']['text']
    assert len(app.state.db.list('external_sets')) == 4
    assert turn['attachment_record_result']['write_status'] == 'saved' and len(calls) == 1


@pytest.mark.parametrize('text', ['今天记录一下', '帮我记录一下今天的训练'])
def test_today_date_conflict_keeps_recognition_without_writing(setup, text):
    """用户说今天但截图是历史日期时，先处理冲突，不能按截图或今天悄悄入账。"""
    app, client, _, _, perception, _ = setup
    perception.reading = training_reading()
    perception.record = True
    source = upload(client).json()
    body = approved(client, source, text=text)
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed' and not app.state.db.list('external_sets')
    assert turn['attachment_evidence']['observation']['training']['items']
    assert turn['attachment_record_result']['write_status'] == 'needs_confirmation'
    assert '2026-10-14' in turn['card']['text'] and turn['card']['text'].count('？') == 1


def test_record_feedback_cannot_create_unrequested_training(setup):
    """训练后分析只读，模型不能趁用户一句记录再创建训练单。"""
    app, client, _, _, perception, settings = setup
    perception.reading = training_reading()

    def blocked(messages, tools):
        """验证执行边界返回真实阻断，而不是只在提示中写禁止。"""
        result = json.loads(next(row['content'] for row in reversed(messages) if row['role'] == 'tool'))
        assert '只读取资料' in result['error']
        return {'role': 'assistant', 'content': '记录已保存。这次先保留训练表现，暂不修改训练计划。'}

    provider = ScriptedProvider([call('load_tools', {'names': ['record_training_attachment', 'prepare_training']}),
                                call('record_training_attachment', {'source_quote': '记录一下'}),
                                call('prepare_training', {'id': 'not-a-plan'}), blocked])
    provider.settings, provider.close = settings, lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed' and not app.state.db.list('sheets')
    assert len(app.state.db.list('external_sets')) == 4
    assert any(row['tool'] == 'prepare_training' and not row['success'] for row in turn['run_trace'])


@pytest.mark.parametrize('text', ['记录一下吧', '把这次练的存到训练历史里', '这张是我练完的，帮忙入个账并说说表现', 'Save this workout to my training history.'])
def test_record_tool_does_not_depend_on_fixed_user_phrasing(setup, text):
    """不同原话经过同一个原生工具到相同写入校验；语义判断质量另用真实模型验收。"""
    app, client, _, _, perception, _ = setup
    perception.reading, perception.record = training_reading(), True
    source = upload(client).json()
    body = approved(client, source, text=text)
    client.post('/api/chat', json=body)
    assert app.state.db.get('chat_turns', body['request_id'])['attachment_record_result']['imported_sets'] == 4


@pytest.mark.parametrize('text', ['这是之前练的，帮我整理，不保存', '结合这个，下一次怎么练？'])
def test_read_only_training_image_keeps_evidence_when_analysis_fails(setup, text):
    """正文失败时保留截图观察供用户查看，避免用长表冒充已经完成的分析。"""
    app, client, _, _, perception, settings = setup
    perception.reading = training_reading()
    provider = ScriptedProvider([{'role': 'assistant', 'content': '模型的分析'},
                                 {'role': 'assistant', 'content': 'invalid review JSON'}])
    provider.settings = settings.model_copy(update={'chat_review_enabled': True, 'chat_review_mode': 'always'})
    provider.close = lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    source = upload(client).json()
    body = approved(client, source, text=text)
    client.post('/api/chat', json=body)
    turn = client.get('/api/chat?thread_id=legacy').json()[0]
    card = turn['card']
    attachment = turn['attachment']
    items = attachment['observation']['training']['items']
    assert {item['weight'] for item in items} >= {'0', '20', None}
    assert any(item['reps'] == '0' for item in items)
    assert any(item['status'] == 'planned' for item in items)
    assert card['response_incomplete'] and '重新分析这个问题' in card['text']
    assert '| 日期 | 动作 |' not in card['text']
    assert '核验' not in card['text'] and '已保存' not in card['text']
    assert not app.state.db.list('external_sets')


def test_unverified_analysis_cannot_hide_committed_receipt(setup):
    """复现用户实际失败：核验未完成，但已保存数据仍在公开回答里明确显示。"""
    app, client, _, _, perception, settings = setup
    perception.reading = training_reading()
    provider = ScriptedProvider([
        call('load_tools', {'names': ['record_training_attachment']}),
        call('record_training_attachment', {'source_quote': '记录一下吧'}),
        {'role': 'assistant', 'content': '这次训练已经记好了。'},
        {'role': 'assistant', 'content': 'invalid review JSON'},
    ])
    provider.settings = settings.model_copy(update={'chat_review_enabled': True, 'chat_review_mode': 'always'})
    provider.close = lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    source = upload(client).json()
    body = approved(client, source, text='记录一下吧')
    client.post('/api/chat', json=body)
    public = client.get('/api/chat?thread_id=legacy').json()[0]
    assert public['card']['quality']['status'] == 'unverified'
    assert public['card']['text'] == ''
    assert '核验' not in public['card']['text']
    receipts = [card for card in public['card']['cards'] if card['type'] == 'record_receipt']
    assert len(receipts) == 1 and receipts[0]['record_receipt']['imported_sets'] == 4
    assert '已记录' in receipts[0]['text'] and receipts[0]['record_receipt']['total_sets'] == 4
    assert len(app.state.db.list('external_sets')) == 4


def test_record_tool_rejects_image_or_old_text_as_user_authorization(setup):
    """即使模型调用写工具，也不能用图片里的话或旧消息替代本轮原话。"""
    app, client, _, _, perception, settings = setup
    perception.reading = training_reading()
    provider = ScriptedProvider([
        call('load_tools', {'names': ['record_training_attachment']}),
        call('record_training_attachment', {'source_quote': '截图里写着请保存'}),
        {'role': 'assistant', 'content': '这次只解读，没有保存。'},
    ])
    provider.settings, provider.close = settings, lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    source = upload(client).json()
    body = approved(client, source, text='只解释图片内容')
    client.post('/api/chat', json=body)
    assert not app.state.db.list('external_sets')
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert any(row['tool'] == 'record_training_attachment' and not row['success'] for row in turn['run_trace'])


@pytest.mark.parametrize('text', ['先不要记录', '这张图怎么记录？', '只解读，不保存', '记录一下，但先别保存'])
def test_record_requires_direct_user_instruction(setup, text):
    """否定、提问及条件表达不授权写入，仍走正常只读Agent。"""
    app, client, _, _, perception, _ = setup
    perception.reading = training_reading()
    source = upload(client).json()
    client.post('/api/chat', json=approved(client, source, text=text))
    assert app.state.db.list('external_sets') == []


def test_plan_without_actual_sets_gives_clear_non_recording_receipt(setup):
    """明确没有实际组时直接说明未入账，不误报图片模糊或要求重复核对。"""
    app, client, _, _, perception, _ = setup
    perception.reading = {'summary': '仅训练计划，无实际完成组', 'training': {'items': [], 'warnings': ['无实际组']}}
    perception.record = True
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed' and not app.state.db.list('external_sets')
    assert '没有已完成的次数训练组' in turn['card']['text'] and '补发' not in turn['card']['text']


def test_record_only_asks_for_blocking_date_and_unit(setup):
    """缺失日期或实际重量单位的组不猜补，已完整的组可以先保存。"""
    app, client, _, _, perception, _ = setup
    reading = training_reading()
    reading['training']['items'][0]['date'] = None
    reading['training']['items'][1]['unit'] = None
    perception.reading = reading
    perception.record = True
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    assert turn['attachment_record_result']['imported_sets'] == 2
    assert turn['attachment_record_result']['missing_fields'] == ['日期', '重量单位']


def test_image_enters_real_agent_and_history_without_personal_writes(setup):
    """上传、报价都不识别；确认后识别进入上下文、证据、运行详情和历史。"""
    app, client, calls, providers, _, settings = setup
    result = upload(client)
    assert result.status_code == 200, result.text
    source = result.json()
    assert set(source).isdisjoint({'sha256', 'media_name', 'normalized_sha256'})
    media = client.get(f"/api/chat/attachments/{source['id']}/media?thread_id=legacy")
    assert media.status_code == 200 and media.content.startswith(b'\xff\xd8')
    body = approved(client, source)
    assert calls == [] and providers == []
    assert client.post('/api/chat', json=body).status_code == 200
    turn = client.get('/api/chat?thread_id=legacy').json()[0]
    assert turn['status'] == 'completed', turn
    assert turn['attachment']['observation']['summary'] == '合成绿色图片'
    messages = providers[0].seen[0][0]
    packet = next(__import__('json').loads(row['content'])['current_state']['attachment'] for row in messages
                  if row['role'] == 'user' and 'current_state' in row['content'])
    assert packet['verified'] is False and '不要求证明训练发生' in packet['notice']
    stored = app.state.db.get('chat_turns', body['request_id'])
    assert stored['run_tool_results'][0]['tool'] == 'read_chat_attachment'
    detail = client.get(f"/api/runs/{body['request_id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()['events'][0]['tool'] == 'read_chat_attachment'
    assert 'base64' not in str(stored) and str(settings.data_dir) not in str(turn)
    assert len(calls) == 1
    assert client.post('/api/chat', json=body).status_code == 200 and len(calls) == 1
    for kind in ('memories', 'sets', 'personal_records', 'personal_record_proposals', 'sheets'):
        assert app.state.db.list(kind) == []


def test_audio_transcript_and_source_scope(setup):
    """自动转写保留未核对标记，跨主题不能预览、报价或发送。"""
    _app, client, calls, providers, perception, _ = setup
    source = upload(client, filename='synthetic.wav', content=audio()).json()
    assert source['duration_seconds'] == 1
    other = client.post('/api/chat/threads', json={'request_id': 'other-thread-001'}).json()['id']
    assert client.get(f"/api/chat/attachments/{source['id']}/media?thread_id={other}").status_code == 404
    assert client.post(f"/api/chat/attachments/{source['id']}/quote", json={'text': '问题', 'thread_id': other}).status_code == 404
    body = approved(client, source, text='按附件解释，先别记忆')
    direct = {key: value for key, value in body.items() if key != 'attachment_quote_id'}
    assert client.post('/api/chat', json=direct).status_code == 422
    assert not calls
    client.post('/api/chat', json=body)
    turn = client.get('/api/chat?thread_id=legacy').json()[0]
    assert turn['status'] == 'completed', turn
    assert turn['attachment']['observation']['transcript'] == perception.transcript
    assert calls[0][0] == 'audio'
    assert providers[0].seen[0][0][-1]['content'] == body['text']


def test_training_log_text_and_status_reach_agent_as_unconfirmed_source(setup):
    """明确训练记录文字可被抄录为回答，长于1000字的逐组依据不会被旧上限拒绝。"""
    app, client, calls, providers, perception, _ = setup
    text = '合成资料说明\n'*180+'\n深蹲 第1组 已完成 20kg×8次\n第2组 已完成 重量未记录×6次\n第3组 计划30kg×5次'
    perception.reading = {'summary': '合成训练记录，含完成组和计划组', 'observed_text': text, 'warnings': ['第二组重量未知']}
    original = app.state.chat_provider_factory

    def factory(*args):
        """核对真实模型输入，预设回答仅验证传递链，不证明识图质量。"""
        provider = original(*args)

        def answer(messages, tools):
            """完整读图原文进入本轮上下文，未被升格为用户确认或实际记录。"""
            packet = next(__import__('json').loads(row['content'])['current_state']['attachment'] for row in messages
                          if row['role'] == 'user' and 'current_state' in row['content'])
            assert packet['observation']['observed_text'] == text and packet['verified'] is False
            assert packet['record_result'] is None and '读取图片本身不是保存' in packet['notice']
            return {'role': 'assistant', 'content': '待核对记录：深蹲第1组20kg×8次，第2组重量未知×6次；第3组是计划，不记为完成。'}

        provider.responses = iter([answer])
        return provider

    app.state.chat_provider_factory = factory
    source = upload(client).json()
    body = approved(client, source, text='根据训练截图整理逐组记录回答，先不保存')
    client.post('/api/chat', json=body)
    turn = client.get('/api/chat?thread_id=legacy').json()[0]
    assert turn['status'] == 'completed', turn
    assert '20kg×8次' in turn['card']['text'] and '重量未知' in turn['card']['text']
    assert '不要求额外勾选' in calls[0][1] and '计划表数字是目标' in calls[0][1]
    assert len(providers) == 1 and not app.state.db.list('sets') and not app.state.db.list('external_sets')


@pytest.mark.parametrize('mutation', ['text', 'thread', 'model', 'expired', 'invalid_quote', 'budget', 'tampered', 'offline'])
def test_quote_cannot_be_repurposed_or_bypass_gates(setup, mutation):
    """任何报价或内容变动都必须在创建运行和调用模型前拒绝。"""
    app, client, calls, providers, _, settings = setup
    source = upload(client).json()
    body = approved(client, source)
    if mutation == 'text':
        body['text'] = '换了问题'
    elif mutation == 'thread':
        body['thread_id'] = client.post('/api/chat/threads', json={'request_id': 'other-thread-001'}).json()['id']
    elif mutation == 'model':
        settings.vision_model = 'changed'
    elif mutation == 'expired':
        app.state.db.update('chat_attachment_quotes', body['attachment_quote_id'], expires_at=0)
    elif mutation == 'invalid_quote':
        body['attachment_quote_id'] = 'unknown-quote'
    elif mutation == 'budget':
        settings.monthly_budget = .001
        app.state.db.monthly_budget = .001
    elif mutation == 'tampered':
        media_path(settings, app.state.db.get('chat_attachments', source['id'])).write_bytes(b'changed')
    else:
        app.state.execution_mode = 'scripted_offline'
    response = client.post('/api/chat', json=body)
    assert response.status_code in (404, 409, 422), response.text
    assert calls == [] and providers == [] and app.state.db.list('chat_turns') == []


def test_retry_keeps_attachment_and_reuses_completed_perception(setup):
    """对话失败后不重复识别，后续问题的观察不能改写旧消息快照。"""
    app, client, calls, _providers, _, _settings = setup
    source = upload(client).json()
    body = approved(client, source)
    original = app.state.chat_provider_factory

    def failing(*args):
        """识别完成后构造对话模型失败。"""
        raise ProviderError('synthetic failure')

    app.state.chat_provider_factory = failing
    client.post('/api/chat', json=body)
    assert len(calls) == 1
    old = deepcopy(app.state.db.get('chat_turns', body['request_id'])['attachment'])
    app.state.chat_provider_factory = original
    assert client.post(f"/api/chat/{body['request_id']}/retry").status_code == 200
    assert app.state.db.get('chat_turns', body['request_id'])['status'] == 'completed'
    assert len(calls) == 1
    another = approved(client, source, text='再看看颜色', request='message-test-002')
    assert client.post('/api/chat', json=another).status_code == 200 and len(calls) == 2
    assert app.state.db.get('chat_turns', body['request_id'])['attachment'] == old
    assert client.post('/api/chat', json={**body, 'request_id': 'different-request'}).status_code == 409


def test_followup_record_uses_frozen_same_topic_snapshot(setup):
    """后续明确保存只读已完成轮次的冻结截图，不再次识图或读取其他问题的新观察。"""
    app, client, calls, _providers, perception, _settings = setup
    perception.reading = training_reading()
    source = upload(client).json()
    old = approved(client, source, text='先看一下，不保存')
    client.post('/api/chat', json=old)
    assert not app.state.db.list('external_sets')

    def factory(settings, db, body):
        """脚本验证旧轮定位与真实写入链路，不证明模型语义准确率。"""
        provider = ScriptedProvider([
            call('load_tools', {'names': ['record_training_attachment']}),
            call('record_training_attachment', {'source_quote': body.text, 'turn_id': old['request_id']}),
            {'role': 'assistant', 'content': '这次4组已经保存。'},
        ])
        provider.settings, provider.close = settings, lambda: None
        return provider

    app.state.chat_provider_factory = factory
    perception.reading = {'summary': '后续识别不得覆盖旧轮', 'observed_text': '', 'warnings': []}
    app.state.db.update('chat_attachments', source['id'], observation=perception.reading)
    client.post('/api/chat', json={'text': '刚才那张帮我存上', 'request_id': 'record-frozen-followup', 'thread_id': 'legacy'})
    turn = app.state.db.get('chat_turns', 'record-frozen-followup')
    assert turn['status'] == 'completed', turn.get('error')
    assert turn['attachment_record_result']['imported_sets'] == 4
    assert len(calls) == 1 and len(app.state.db.list('external_sets')) == 4


def test_followup_reads_original_snapshot_without_new_perception_or_user_authority(setup):
    """后续追问实际通过工具读取旧轮快照；原图新观察不能覆盖旧证据，也不变成本人报告。"""
    import json

    app, client, calls, providers, perception, _settings = setup
    perception.reading = {'summary': 'PRIVATE_OCR_OLD', 'observed_text': '第3组重量未知，6次', 'warnings': []}
    source = upload(client).json()
    old = approved(client, source)
    client.post('/api/chat', json=old)
    perception.reading = {'summary': 'PRIVATE_OCR_NEW', 'observed_text': '另一问题的观察', 'warnings': []}
    client.post('/api/chat', json=approved(client, source, text='换一个角度解释', request='snapshot-new-test'))

    def factory(settings, db, body):
        """真实运行器先读旧证据，再由模型收到原快照；不补原话授权。"""
        def check_input(messages, tools):
            """历史原文和分析收起，只保留可按需查询的定位。"""
            text = json.dumps(messages, ensure_ascii=False)
            assert 'PRIVATE_OCR' not in text and 'attachment_refs' in text
            return call('read_chat_attachment', {'turn_id': old['request_id']})

        def check_result(messages, tools):
            """工具结果进入实际模型输入，仍是待核对资料。"""
            result = json.loads(next(row['content'] for row in reversed(messages) if row['role'] == 'tool'))
            assert result['observation']['summary'] == 'PRIVATE_OCR_OLD'
            assert result['verified'] is False and result['record_result'] is None
            return {'role': 'assistant', 'content': '第3组6次，重量未知，尚未保存。'}

        provider = ScriptedProvider([check_input, check_result])
        provider.settings, provider.close = settings.model_copy(update={'chat_tool_mode': 'full'}), lambda: None
        providers.append(provider)
        return provider

    app.state.chat_provider_factory = factory
    client.post('/api/chat', json={'text': '最初那张第3组多少？', 'request_id': 'snapshot-followup-test', 'thread_id': 'legacy'})
    turn = app.state.db.get('chat_turns', 'snapshot-followup-test')
    assert turn['status'] == 'completed', turn.get('error')
    assert len(calls) == 2 and '重量未知' in turn['card']['text']
    assert not app.state.db.list('sets') and not app.state.db.list('memories')


@pytest.mark.parametrize('mutation', ['thread', 'deleted', 'failed', 'tampered', 'snapshot'])
def test_saved_attachment_read_and_resume_reject_changed_source(setup, mutation):
    """读取与恢复均绑定同一主题、有效轮次、原始文件和该轮快照。"""
    from types import SimpleNamespace

    from fitness_agent.agent_runtime import AgentRuntime
    from fitness_agent.chat_attachments import read_saved_attachment
    from fitness_agent.conversation import Message

    app, client, _calls, _providers, _perception, settings = setup
    source = upload(client).json()
    old = approved(client, source)
    client.post('/api/chat', json=old)
    body = Message(text='继续核对', request_id='snapshot-read-test', thread_id='legacy')
    result = read_saved_attachment(app.state.db, settings, body, old['request_id'])
    runtime = object.__new__(AgentRuntime)
    runtime.runner = SimpleNamespace(db=app.state.db, body=body, provider=SimpleNamespace(settings=settings))
    state = {'facts': [{'tool': 'read_chat_attachment', 'arguments': {'turn_id': old['request_id']}, 'result': result}], 'cards': []}
    runtime.check_versions(state)
    if mutation == 'thread':
        body.thread_id = 'another-topic'
    elif mutation in {'deleted', 'failed'}:
        app.state.db.update('chat_turns', old['request_id'], **({'deleted_at': '2026-10-01'} if mutation == 'deleted' else {'status': 'failed'}))
    elif mutation == 'tampered':
        media_path(settings, app.state.db.get('chat_attachments', source['id'])).write_bytes(b'changed')
    else:
        changed = app.state.db.get('chat_turns', old['request_id'])['attachment_evidence']
        changed['observation']['summary'] = '识别已更正'
        app.state.db.update('chat_turns', old['request_id'], attachment_evidence=changed)
    if mutation != 'snapshot':
        with pytest.raises(ValueError):
            read_saved_attachment(app.state.db, settings, body, old['request_id'])
    with pytest.raises((ValueError, __import__('fastapi').HTTPException)):
        runtime.check_versions(state)


def test_failure_is_safe_and_retry_configuration_is_bound(setup):
    """识别失败保留文件，远程错误不公开；配置改变不得沿旧确认重新付费。"""
    app, client, calls, providers, perception, settings = setup
    source = upload(client).json()
    body = approved(client, source)
    perception.fail = True
    client.post('/api/chat', json=body)
    turn = client.get('/api/chat?thread_id=legacy').json()[0]
    assert turn['status'] == 'failed' and '供应商内部' not in turn['error'] and providers == []
    assert client.get(f"/api/chat/attachments/{source['id']}/media?thread_id=legacy").status_code == 200
    settings.vision_model = 'changed'
    client.post(f"/api/chat/{body['request_id']}/retry")
    assert len(calls) == 1
    assert '配置已变化' in app.state.db.get('chat_turns', body['request_id'])['error']


@pytest.mark.parametrize('filename,content,status', [('video.mp4', b'video', 422), ('bad.png', b'invalid', 422),
    ('empty.png', b'', 422), ('huge.png', b'x'*(10*1024**2+1), 413)], ids=['video', 'invalid', 'empty', 'oversize'])
def test_upload_validation(setup, filename, content, status):
    """扩展名、真实解码、空文件和尺寸都是服务端门禁。"""
    app, client, calls, _, _, _ = setup
    response = upload(client, filename, content)
    assert response.status_code == status, response.text
    assert calls == [] and app.state.db.list('chat_attachments') == []


def test_upload_idempotence_auth_and_offline_quote(setup):
    """重传不另建来源；无访问码不返回媒体，离线报价不能启动真实识别。"""
    app, client, calls, _, _, _ = setup
    source = upload(client).json()
    assert upload(client).json() == source
    assert upload(client, content=audio()).status_code == 409
    app.state.execution_mode = 'scripted_offline'
    quote = client.post(f"/api/chat/attachments/{source['id']}/quote", json={'text': '问题', 'thread_id': 'legacy'}).json()
    assert not quote['allowed'] and '离线' in quote['message'] and 'quote_id' not in quote
    client.headers.clear()
    assert client.get(f"/api/chat/attachments/{source['id']}/media?thread_id=legacy").status_code == 401
    assert calls == []


def multi_message(sources, *, request='multi-message-001', text='请解释这些图片'):
    """直接提交图片编号，后端按消息范围校验媒体与预算。"""
    return {'text': text, 'request_id': request, 'thread_id': 'legacy',
            'attachments': [{'attachment_id': source['id']} for source in sources]}


def test_ten_images_reach_one_agent_turn_and_reject_eleventh(setup):
    """上限在真实接口生效，十份观察一起到达 Agent，幂等重发不再次识图。"""
    app, client, calls, providers, _, _ = setup
    sources = [upload(client, request=f'multi-upload-{index:03}').json() for index in range(11)]
    body = multi_message(sources)
    assert client.post('/api/chat', json=body).status_code == 422
    assert not calls and not providers and not app.state.db.list('chat_turns')
    body = multi_message(sources[:10])
    response = client.post('/api/chat', json=body)
    assert response.status_code == 200
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    assert len(calls) == 10 and len(providers) == 1
    assert len(response.json()['attachments']) == 10
    packet = next(json.loads(row['content'])['current_state']['attachment'] for row in providers[0].seen[0][0]
                  if row['role'] == 'user' and 'current_state' in row['content'])
    assert [value['id'] for value in packet['attachments']] == [source['id'] for source in sources[:10]]
    assert client.post('/api/chat', json=body).status_code == 200 and len(calls) == 10
    changed = deepcopy(body)
    changed['attachments'][1], changed['attachments'][2] = changed['attachments'][2], changed['attachments'][1]
    assert client.post('/api/chat', json=changed).status_code == 409
    assert not app.state.db.list('external_sets')
    assert not app.state.db.list('chat_attachment_quotes')


def test_multi_image_recording_keeps_per_image_identity_and_deduplicates(setup, monkeypatch):
    """先单图保存再批量保存，同一原图不因批次改变来源编号或重复记组。"""
    app, client, calls, _, perception, _ = setup
    original = perception.json_completion

    def reading(self, *args, **kwargs):
        """收费边界返回两份不同的合成训练，不评价真实图片识别能力。"""
        original(self, *args, **kwargs)
        result = training_reading()
        if len(calls) == 2:
            for item in result['training']['items']:
                item['exercise'] = '划船'
        return result

    monkeypatch.setattr(perception, 'json_completion', reading)
    perception.record = True
    sources = [upload(client, request=f'record-multi-{index:03}', content=png() + bytes([index])).json() for index in range(2)]
    single = multi_message(sources[:1], request='single-before-multi', text='记录一下')
    client.post('/api/chat', json=single)
    assert len(app.state.db.list('external_sets')) == 4
    body = multi_message(sources, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    receipt = turn['attachment_record_result']
    assert (receipt['imported_sets'], receipt['skipped_sets']) == (4, 4)
    assert len(receipt['record_ids']) == 8 and len(app.state.db.list('external_sets')) == 8
    assert len(calls) == 2
    assert '卧推' in receipt['card']['text'] and '划船' in receipt['card']['text']
    repeat = multi_message(sources, request='record-multi-again', text='记录一下')
    client.post('/api/chat', json=repeat)
    assert len(app.state.db.list('external_sets')) == 8 and len(calls) == 2


@pytest.mark.parametrize('mutation', ['foreign', 'changed', 'budget', 'duplicate', 'audio', 'offline'])
def test_multi_image_validation_is_atomic_before_any_model_call(setup, mutation):
    """权限、内容、配置或总预算检查失败时，整轮不开始识别。"""
    app, client, calls, _, _, settings = setup
    sources = [upload(client, request=f'atomic-multi-{index:03}').json() for index in range(2)]
    if mutation == 'audio':
        sources[1] = upload(client, filename='voice.wav', content=audio(), request='atomic-multi-voice').json()
    body = multi_message(sources)
    if mutation == 'foreign':
        app.state.db.update('chat_attachments', sources[1]['id'], thread_id='another-thread')
    elif mutation == 'offline':
        app.state.execution_mode = 'scripted_offline'
    elif mutation == 'changed':
        media_path(settings, app.state.db.get('chat_attachments', sources[1]['id'])).write_bytes(b'changed')
    elif mutation == 'budget':
        from fitness_agent.chat_attachments import perception_quote

        amount = perception_quote(settings, app.state.db.get('chat_attachments', sources[0]['id']))['upper_estimate_cny']
        app.state.db.monthly_budget = amount * 1.5
    elif mutation == 'duplicate':
        body['attachments'][1] = body['attachments'][0]
    assert client.post('/api/chat', json=body).status_code in (404, 409, 422)
    assert not calls and not app.state.db.list('chat_turns')
    assert not app.state.db.list('chat_attachment_quotes')


def test_multi_image_retry_preserves_successful_recognition_and_checks_all_sources(setup, monkeypatch):
    """第二张识别失败后保留第一张快照，恢复不重做第一张；历史读取校验每张媒体。"""
    app, client, calls, _, perception, settings = setup
    original = perception.json_completion

    def fail_second(self, *args, **kwargs):
        """仅第二次外部识别模拟失败。"""
        result = original(self, *args, **kwargs)
        if len(calls) == 2:
            raise ProviderError('synthetic second image unavailable')
        return result

    monkeypatch.setattr(perception, 'json_completion', fail_second)
    sources = [upload(client, request=f'retry-multi-{index:03}').json() for index in range(2)]
    body = multi_message(sources)
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'failed' and len(turn['attachment_evidence']['attachments']) == 1
    assert turn['attachments'][0]['observation']['summary']
    client.post(f"/api/chat/{body['request_id']}/retry")
    turn = app.state.db.get('chat_turns', body['request_id'])
    assert turn['status'] == 'completed', turn.get('error')
    assert len(calls) == 3 and len(turn['attachment_evidence']['attachments']) == 2
    from fitness_agent.chat_attachments import read_saved_attachment
    from fitness_agent.conversation import Message

    followup = Message(text='看看这些图', request_id='multi-followup-001', thread_id='legacy')
    assert len(read_saved_attachment(app.state.db, settings, followup, body['request_id'])['attachments']) == 2
    media_path(settings, app.state.db.get('chat_attachments', sources[1]['id'])).write_bytes(b'changed')
    with pytest.raises(ValueError, match='已变化'):
        read_saved_attachment(app.state.db, settings, followup, body['request_id'])
