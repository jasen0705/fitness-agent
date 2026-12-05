"""模型分段计时的真实图、失败续接、预算分支、隐私和旧报告兼容验收。"""
import json
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from test_agents import ScriptedProvider, call, run
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import Settings
from fitness_agent.db import BudgetExceeded
from fitness_agent.model_observations import observe_model_call, summarize_model_attempts
from fitness_agent.providers import ProviderError

app = conversation_app
client = conversation_client


def answer(text='公开回答'):
    """构造公开模型输出，计时器不能把正文作为观测属性记录。"""
    return {'role': 'assistant', 'content': text}


def verdict(status='pass'):
    """复用正式审核协议，只用固定合成判断驱动真实运行图。"""
    return answer(json.dumps({'status': status, 'issues': [] if status == 'pass' else [
        {'claim': '合成说明', 'reason': '请保留缺项', 'evidence_id': None}]}))


@pytest.fixture
def clock(monkeypatch):
    """每次读取相差125毫秒，不靠睡眠或系统日历断言计时正确。"""
    values = iter(index/8 for index in range(1000))
    monkeypatch.setattr('fitness_agent.model_observations.perf_counter', lambda: next(values))


def test_real_graph_distinguishes_roles_review_and_revision_without_content(app, clock):
    """覆盖协调、子角色、复查与修订；返回状态不等于整个任务独立验证通过。"""
    provider = ScriptedProvider([call('delegate', {'agent': 'training', 'task': '仅解释'}),
        answer('子任务回答'), answer('待核对说明'), verdict('revise'), answer('缺项保持未知。'), verdict()])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(app.state.db, provider, text='PRIVATE_USER_DATA', request_id='private-request-sentinel')
    rows = card['context_manifest']['model_attempts']
    assert len(rows) == 6 and [row['ordinal'] for row in rows] == list(range(1, 7))
    assert [row['duration_ms'] for row in rows] == [125]*6
    assert [(row['agent'], row['stage']) for row in rows] == [
        ('coordinator', 'generation'), ('training', 'generation'), ('coordinator', 'generation'),
        ('reviewer', 'review'), ('coordinator', 'revision'), ('reviewer', 'review')]
    assert all(row['status'] == 'returned' for row in rows)
    encoded = json.dumps(rows)
    assert not any(value in encoded for value in ('PRIVATE_USER_DATA', 'private-request-sentinel', '子任务回答', '缺项'))
    assert 'model_attempts_version' not in json.dumps(provider.seen)
    summary = summarize_model_attempts([{'card': card}])
    assert summary['complete'] and summary['attempts'] == summary['returned'] == 6
    assert summary['duration_ms'] == 750 and summary['errors'] == 0
    assert card['quality']['status'] == 'revised' and card['agent_usage']['model_calls'] == 6
    assert not app.state.db.list('chat_turns')


def test_budget_refusal_and_readonly_fallback_are_distinct_attempts(app, clock):
    """实际Provider尝试多于旧逻辑计数时不能漏记，预留拒绝也不是HTTP失败证明。"""
    def reject(messages, tools):
        """抛出真实预算异常，原有只读收尾逻辑继续负责恢复。"""
        raise BudgetExceeded('PRIVATE_BUDGET_MESSAGE')

    provider = ScriptedProvider([call('get_profile', {'fields': ['goal']}), reject,
        answer('资料已读，未执行变更。'), verdict()])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(app.state.db, provider)
    rows = card['context_manifest']['model_attempts']
    assert [row['stage'] for row in rows] == ['generation', 'generation', 'budget_final', 'review']
    assert rows[1]['error_type'] == 'BudgetExceeded' and rows[1]['status'] == 'error'
    assert rows[1]['call_index'] == rows[2]['call_index']
    assert len(provider.seen) == 4 and card['agent_usage']['model_calls'] == 3
    assert 'PRIVATE_BUDGET_MESSAGE' not in json.dumps(rows)
    assert summarize_model_attempts([{'card': card}])['errors'] == 1


def test_context_precheck_records_known_zero_without_provider_invocation(app, clock):
    """上下文预算在Provider之前拒绝时是已知零次尝试，不能伪造一条调用。"""
    provider = ScriptedProvider([])
    provider.settings = provider.settings.model_copy(update={'chat_context_budget_tokens': 1})
    card, _, _ = run(app.state.db, provider)
    assert provider.seen == [] and card['context_manifest']['model_attempts'] == []
    summary = summarize_model_attempts([{'card': card}])
    assert summary['complete'] and summary['attempts'] == summary['duration_ms'] == 0


def test_returned_malformed_review_is_not_a_passed_answer(app, clock):
    """审核Provider返回了文本，只代表返回成功，JSON协议无效仍必须未核验。"""
    provider = ScriptedProvider([answer('候选说明'), answer('不是有效审核JSON')])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(app.state.db, provider)
    summary = summarize_model_attempts([{'card': card}])
    assert summary['returned'] == 2 and summary['errors'] == 0
    assert card['quality']['status'] == 'unverified'


def test_review_context_refusal_is_not_a_provider_attempt(app, clock, monkeypatch):
    """审核预检占用了旧逻辑槽位，但没有调用Provider时不能记录为调用尝试。"""
    from fitness_agent.agent_runtime import AgentRuntime

    original = AgentRuntime.context_allowed

    def allow(self, agent, *args, **kwargs):
        """只拒绝审核上下文，主模型仍走原边界判断。"""
        return False if agent == 'reviewer' else original(self, agent, *args, **kwargs)

    monkeypatch.setattr(AgentRuntime, 'context_allowed', allow)
    provider = ScriptedProvider([answer('待核对回答')])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(app.state.db, provider)
    assert card['quality']['status'] == 'unverified' and card['agent_usage']['model_calls'] == 2
    assert summarize_model_attempts([{'card': card}])['attempts'] == len(provider.seen) == 1


def test_main_failure_survives_checkpoint_retry_without_repaying_completed_request(app, clock):
    """正常聊天记录保留失败尝试；检查点重试只补新尝试，完成后复用不追加。"""
    identity = 'timing-checkpoint-retry'
    app.state.db.put('chat_turns', identity, {'id': identity, 'text': '测试问题', 'status': 'running'})

    def fail(messages, tools):
        """异常正文不能进入调用观测。"""
        raise ProviderError('Bearer PRIVATE_API_KEY')

    first = ScriptedProvider([fail])
    with pytest.raises(ProviderError):
        run(app.state.db, first, request_id=identity)
    saved = app.state.db.get('chat_turns', identity)['model_attempts']
    assert len(saved) == 1 and saved[0]['status'] == 'error'
    assert 'PRIVATE_API_KEY' not in json.dumps(saved)
    second = ScriptedProvider([answer('恢复后的公开回答')])
    card, _, _ = run(app.state.db, second, request_id=identity)
    rows = card['context_manifest']['model_attempts']
    assert [row['ordinal'] for row in rows] == [1, 2]
    assert [row['status'] for row in rows] == ['error', 'returned']
    assert rows[0]['call_index'] == rows[1]['call_index']
    third = ScriptedProvider([])
    reused, _, _ = run(app.state.db, third, request_id=identity)
    assert not third.seen and reused == card
    assert app.state.db.get('chat_turns', identity)['model_attempts'] == rows


@pytest.mark.parametrize('primary_error', [False, True])
def test_observation_storage_error_does_not_mask_primary_result(app, clock, monkeypatch, primary_error):
    """磁盘观测失败只降低完整性，不把业务返回变失败，也不替换原Provider异常。"""
    @contextmanager
    def broken():
        """只破坏观测使用的短事务，不制造网络或正式数据写入。"""
        raise sqlite3.OperationalError('PRIVATE_STORAGE_TEXT')
        yield  # pragma: no cover

    monkeypatch.setattr(app.state.db, 'transaction', broken)
    runner = SimpleNamespace(db=app.state.db, calls=1, body=SimpleNamespace(request_id='storage-failure'), context_manifest={})
    error = ProviderError('PRIVATE_PROVIDER_TEXT')
    if primary_error:
        with pytest.raises(ProviderError) as caught, observe_model_call(runner, 'coordinator', 'generation'):
            raise error
        assert caught.value is error
    else:
        with observe_model_call(runner, 'coordinator', 'generation'):
            pass
    assert runner.context_manifest['model_attempts_complete'] is False
    rows = runner.context_manifest['model_attempts']
    assert len(rows) == 1 and rows[0]['duration_ms'] == 125
    assert 'PRIVATE_' not in json.dumps(rows)
    assert not summarize_model_attempts([{'card': {'context_manifest': runner.context_manifest}}])['complete']


def manifest(rows):
    """构造新协议观测包，不从测试标签生成模型输出。"""
    return {'card': {'context_manifest': {'model_attempts_version': 1, 'model_attempts': rows}}}


def test_old_and_partial_reports_never_invent_zero_measurements():
    """旧报告不补零；新旧混合只报告实际覆盖范围。"""
    assert summarize_model_attempts([{'card': {}}]) is None
    partial = summarize_model_attempts([manifest([]), {'card': {}}])
    assert not partial['complete'] and partial['covered_turns'] == 1 and partial['total_turns'] == 2


def test_boolean_protocol_version_cannot_claim_observation_coverage():
    """布尔值不是版本号，不能因True等于1就伪装成新观测协议。"""
    value = manifest([])
    value['card']['context_manifest']['model_attempts_version'] = True
    assert summarize_model_attempts([value]) is None


def test_invalid_observation_container_is_rejected_without_echo():
    """已声明新协议却传入错误容器时拒绝统计，不把它当旧报告跳过。"""
    with pytest.raises(TypeError) as caught:
        summarize_model_attempts([manifest({'private': 'PRIVATE_CONTAINER'})])
    assert 'PRIVATE_CONTAINER' not in str(caught.value)


@pytest.mark.parametrize('damage', ['negative', 'boolean', 'nan', 'duplicate', 'contradiction', 'extra'])
def test_corrupt_observations_cannot_generate_performance_metrics(damage):
    """负值、非有限数、重复序号和混入内容均拒绝，不能静默丢掉错误行。"""
    rows = [{'ordinal': 1, 'call_index': 1, 'agent': 'coordinator', 'stage': 'generation',
             'duration_ms': 5, 'status': 'returned', 'error_type': None}]
    if damage == 'negative': rows[0]['duration_ms'] = -1
    elif damage == 'boolean': rows[0]['duration_ms'] = True
    elif damage == 'nan': rows[0]['duration_ms'] = float('nan')
    elif damage == 'duplicate': rows.append(deepcopy(rows[0]))
    elif damage == 'contradiction': rows[0]['error_type'] = 'ProviderError'
    else: rows[0]['prompt'] = 'PRIVATE_CONTENT'
    with pytest.raises(ValueError) as caught:
        summarize_model_attempts([manifest(rows)])
    assert 'PRIVATE_CONTENT' not in str(caught.value)


def test_bounded_review_and_cache_hit_count_provider_attempts_not_http_requests(app, clock):
    """真实适配器嵌套方法不重复计时；命中本地缓存仍算一次Provider调用尝试。"""
    requests = []

    def respond(request):
        """隔离HTTP适配器，不向外部服务发送内容或消耗真实费用。"""
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'OK'},
            'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 5, 'completion_tokens': 1}})

    settings = Settings(_env_file=None, chat_api_base_url='https://example.invalid', chat_api_key='PRIVATE_API_KEY',
        chat_model='synthetic', chat_input_per_million=1, chat_output_per_million=1)
    runner = SimpleNamespace(db=app.state.db, calls=1, body=SimpleNamespace(request_id='cache-observation'), context_manifest={})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = ChatProvider(settings, app.state.db, client)
        for index in [1, 2]:
            runner.calls = index
            with observe_model_call(runner, 'reviewer', 'review'):
                assert provider.complete_review_bounded([{'role': 'user', 'content': 'PRIVATE_PROMPT'}], 'same-cache-key', 16)['content'] == 'OK'
    rows = runner.context_manifest['model_attempts']
    assert len(rows) == 2 and len(requests) == 1
    assert requests[0]['max_tokens'] == 16 and requests[0]['response_format'] == {'type': 'json_object'}
    assert 'PRIVATE_' not in json.dumps(rows)
    assert summarize_model_attempts([{'card': {'context_manifest': runner.context_manifest}}])['attempts'] == 2


def test_failed_chat_http_exposes_only_safe_attempt_metadata(client, app, monkeypatch, clock):
    """模型失败后仍可鉴权回读观测，公开响应不包含内部模型消息。"""
    def fail(messages, tools):
        """只模拟现有安全Provider错误，不调用外部模型。"""
        raise ProviderError('合成模型服务失败')

    provider = ScriptedProvider([fail])
    monkeypatch.setattr('fitness_agent.conversation.ChatProvider', lambda *_: provider)
    monkeypatch.setattr(provider, 'close', lambda: None, raising=False)
    result = client.post('/api/chat', json={'text': '测试问题', 'request_id': 'http-attempt-failure'})
    assert result.status_code == 200
    turn = next(row for row in client.get('/api/chat').json() if row['id'] == 'http-attempt-failure')
    assert turn['status'] == 'failed' and turn['model_attempts_version'] == 1
    assert turn['model_attempts'][0]['error_type'] == 'ProviderError'
    assert 'model_messages' not in turn and turn['model_attempts'][0]['duration_ms'] == 125


def test_public_turn_prefers_latest_card_observations_after_storage_warning(app):
    """最后一次观测落盘失败但正文保存成功时，公开接口不能回报旧的完整状态。"""
    from fitness_agent.conversation import public_turn

    latest = {'model_attempts_version': 1, 'model_attempts_complete': False, 'model_attempts': []}
    turn = {'id': 'public-timing-warning', 'status': 'completed', 'model_attempts_version': 1,
        'model_attempts_complete': True, 'model_attempts': [{'old': 'unavailable'}],
        'card': {'type': 'answer', 'text': '公开回答', 'cards': [], 'context_manifest': latest}}
    result = public_turn(app.state.db, turn)
    assert result['model_attempts'] == [] and result['model_attempts_complete'] is False
