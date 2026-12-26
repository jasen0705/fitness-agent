"""工作台公开边界与离线执行的行为测试，数据全部在临时目录。"""
import json
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.engineering import EVALUATION_LOCK, public_card, report_view


@pytest.fixture
def workspace(tmp_path):
    """新建无密钥、无工作线程的隔离身份。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token='workbench-test', api_key='hidden-provider-value'), run_workers=False)
    with TestClient(app, headers={'X-Access-Token': 'workbench-test'}) as client:
        yield app, client


def test_benchmark_summary_private_projection(workspace, tmp_path):
    """只读快照需登录，缺失时可导入，接口不透传未知字段或本机答卷。"""
    app, client = workspace
    url = '/api/evaluations/benchmark/summary'
    assert client.get(url).json() == {}
    row = dict(id='synthetic', variant='workspace', category='training_records', difficulty='easy',
               human=False, execution='completed', mode='unchanged', tool=None, state='passed',
               behavior='passed', strict='passed', failures=[], pending=0, judge='graded',
               calls=0, ok=0, delivery='unobserved', ttft=None, elapsed=250, answer='hidden')
    report = dict(schema='lianji-dashboard-v1', run='a'*64, day='2026-01-01', model='test', judge='test',
                  mode='recorded', dataset='synthetic', upper=None, limit=None, rows=[row], question='hidden')
    path = tmp_path / 'evaluation-summary.json'
    path.write_text(json.dumps({'baseline': report, 'reviews': 'hidden'}), encoding='utf-8')
    assert client.get(url, headers={'X-Access-Token': 'invalid'}).status_code == 401
    response = client.get(url)
    assert response.headers['cache-control'] == 'no-store'
    assert 'hidden' not in response.text and set(response.json()) == {'baseline'}
    result = response.json()['baseline']
    assert result['schema'] == report['schema'] and 'rescore' not in result
    assert result['rows'][0]['ttft'] is None and result['rows'][0]['elapsed'] == 250
    path.write_text(json.dumps({'baseline': report,
        'retrieval': {'day': '2026-01-02', 'samples': 4, 'at_1': .25, 'at_3': .5, 'texts': 'hidden'},
        'intent': {'day': '2026-01-03', 'samples': 3, 'tp': 2, 'fp': 1, 'fn': 1, 'exact': 1, 'labels': 'hidden'},
    }), encoding='utf-8')
    metrics = client.get(url)
    assert metrics.json()['retrieval']['at_3'] == .5 and 'hidden' not in metrics.text
    assert metrics.json()['intent']['day'] == '2026-01-03'
    assert client.put(url, json={}).status_code == 405
    path.write_text('{"baseline": "hidden"}', encoding='utf-8')
    bad = client.get(url)
    assert bad.status_code == 503 and 'hidden' not in bad.text


def test_run_projection_history_and_unknowns(workspace):
    """请求各自定位，不把旧观测补零，任意内部字段不会进入新视图或原历史卡。"""
    app, client = workspace
    turn = {'id': 'run-one', 'text': '合成任务', 'status': 'completed', 'thread_id': 'legacy', 'steps': [],
        'model_messages': [{'role': 'system', 'content': 'private-system'}],
        'card': {'type': 'answer', 'text': '公开结果', 'trace': [{'agent': 'training', 'tool': 'get_history',
            'args': {'query': '划船', 'api_key': 'hidden-provider-value', 'messages': ['private-system']},
            'success': False, 'error': '合成阻断 hidden-provider-value'}],
            'context_manifest': {'selected': [{'id': 'old', 'source_version': 'v1', 'messages': ['private-system']}],
                'raw_context': 'private-system'}, 'cards': [{'type': 'answer', 'text': '子卡', 'trace': ['private-system']}]}}
    app.state.db.put('chat_turns', turn['id'], turn)
    app.state.db.put('chat_turns', 'run-two', {'id': 'run-two', 'status': 'failed', 'steps': [], 'thread_id': 'legacy'})
    one = client.get('/api/runs/run-one').json()
    assert one['id'] == 'run-one' and one['events'][0]['arguments'] == {'query': '划船'}
    assert one['events'][0]['duration_ms'] is None and one['usage']['model_calls'] is None
    assert 'hidden-provider-value' not in json.dumps(one) and 'private-system' not in json.dumps(one)
    assert one['context']['selected'][0]['id'] == 'old'
    two = client.get('/api/runs/run-two').json()
    assert two['id'] == 'run-two' and two['events'] is None and two['model_attempts'] is None
    history = next(row for row in client.get('/api/chat?thread_id=legacy').json() if row['id'] == 'run-one')
    assert 'trace' not in history['card'] and 'context_manifest' not in history['card']
    assert 'trace' not in history['card']['cards'][0]
    assert app.state.db.get('chat_turns', 'run-one')['card']['trace'] == turn['card']['trace']
    assert client.get('/api/runs/no-such-run').status_code == 404


def test_authentication_and_separate_identity(workspace, tmp_path):
    """访问码不匹配先拒绝，相同请求编号也不能越过身份分库。"""
    app, client = workspace
    app.state.db.put('chat_turns', 'private-run', {'id': 'private-run', 'status': 'completed'})
    for path in ('/api/runs/private-run', '/api/architecture', '/api/evaluations'):
        assert client.get(path, headers={'X-Access-Token': 'wrong'}).status_code == 401
    other = create_app(Settings(_env_file=None, data_dir=tmp_path/'other', access_token='other-identity'), run_workers=False)
    with TestClient(other, headers={'X-Access-Token': 'other-identity'}) as second:
        assert second.get('/api/runs/private-run').status_code == 404
        assert second.get('/api/evaluations/private-report').status_code == 404
    assert app.state.db.list('sets') == []


def test_run_context_exposes_all_bounded_candidates_without_private_messages(workspace):
    """扩大候选窗口后详情不能仍截成20轮或公开内部历史文本。"""
    app, client = workspace
    selected = [{'id': f'turn-{index}', 'source_version': 'v1', 'messages': ['private-history']}
                for index in range(40)]
    app.state.db.put('chat_turns', 'long-run', {'id': 'long-run', 'status': 'completed',
        'card': {'context_manifest': {'selected': selected, 'candidate_count': 40, 'candidate_limit': 40}}})
    result = client.get('/api/runs/long-run').json()
    assert len(result['context']['selected']) == result['context']['candidate_count'] == result['context']['candidate_limit'] == 40
    assert 'private-history' not in json.dumps(result)


def test_report_projection_keeps_failures_and_unknowns():
    """报告保留输入、断言、失败与未验证维度；源码、路径和原始观测被剥离。"""
    raw = {'schema_version': 2, 'mode': 'offline', 'data_dir': 'secret-path',
        'configuration': {'controls': {'fixture_version': 'fixture-1', 'api_key': 'secret-value'}, 'source': 'source-snapshot'},
        'results': [{'scenario_id': 'failure', 'deterministic_status': 'failed', 'observations': {'private': 'secret-value'},
            'checks': [{'id': 'confirmation', 'status': 'failed', 'detail': '没有确认就写入'}],
            'turns': [{'prompt': '合成请求', 'status': 'failed', 'facts': ['secret-value'],
                'card': {'text': '合成回答', 'context_manifest': {'messages': ['secret-value']},
                    'cards': [{'type': 'evidence', 'evidence': {'value': '合成视频原文', 'source_id': 'synthetic-source',
                        'start_seconds': 10, 'end_seconds': 18, 'kind': 'explicit', 'api_key': 'secret-value'}}]},
                'steps': [{'agent': 'training', 'tool': 'propose_record', 'success': False}]}]}]}
    result = report_view(raw)
    assert result['sample_count'] == 1 and result['results'][0]['checks'][0]['name'] == 'confirmation'
    assert result['results'][0]['deterministic_status'] == 'failed'
    assert result['results'][0]['turns'][0]['events'][0]['success'] is False
    assert result['results'][0]['turns'][0]['evidence'][0]['start_seconds'] == 10
    assert result['results'][0]['content_review']['status'] is None
    assert result['cost_cny'] is None and result['comparison'] is None
    assert not any(value in json.dumps(result) for value in ('secret-path', 'secret-value', 'source-snapshot'))
    assert public_card({'cards': [{'context_manifest': {'secret': True}, 'text': '保留'}]}) == {'cards': [{'text': '保留'}]}


def test_offline_fixed_command_no_overwrite_and_paid_options_rejected(workspace, monkeypatch):
    """客户端不能改变脚本或启动付费选项，每次输出独立报告；浏览不会执行。"""
    app, client = workspace
    calls = []
    def run(command, **kwargs):
        """仅模拟子进程边界，验证真实命令参数与输出路径。"""
        from pathlib import Path
        calls.append((command, kwargs))
        output = Path(command[command.index('--output')+1])
        assert output.is_relative_to(app.state.settings.data_dir)
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps({'schema_version': 2, 'mode': 'offline', 'results': []}), encoding='utf-8')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('fitness_agent.engineering.subprocess.run', run)
    monkeypatch.setenv('FITNESS_API_KEY', 'not-for-child')
    assert client.get('/api/evaluations').status_code == 200 and not calls
    assert client.post('/api/evaluations/offline', json={'live': True}).status_code == 422
    assert client.post('/api/evaluations/offline', json={'path': '../report.json'}).status_code == 422
    first = client.post('/api/evaluations/offline', json={}).json()
    second = client.post('/api/evaluations/offline', json={}).json()
    assert first['id'] != second['id'] and len(calls) == 2
    command, kwargs = calls[0]
    assert '--live' not in command and '--judge' not in command and command.count('--scenario') == 5
    assert 'context.long_history' in command
    assert 'FITNESS_API_KEY' not in kwargs['env'] and kwargs['timeout'] == 180
    assert client.get('/api/evaluations/'+first['id']).json()['mode'] == 'offline'
    assert client.get('/api/evaluations/'+second['id']).status_code == 200
    EVALUATION_LOCK.acquire()
    try:
        assert client.post('/api/evaluations/offline', json={}).status_code == 409
    finally:
        EVALUATION_LOCK.release()


def test_offline_failure_releases_lock(workspace, monkeypatch):
    """超时状态可见，不泄露子进程日志且允许之后重新运行。"""
    app, client = workspace
    def timeout(*args, **kwargs):
        """注入确定的子进程超时。"""
        raise subprocess.TimeoutExpired('hidden-command', 180, stderr='private-output')
    monkeypatch.setattr('fitness_agent.engineering.subprocess.run', timeout)
    job = client.post('/api/evaluations/offline', json={}).json()
    stored = app.state.db.get('engineering_evaluations', job['id'])
    assert stored['status'] == 'failed' and 'private-output' not in stored['error']
    assert client.get('/api/evaluations/'+job['id']).status_code == 409
    assert EVALUATION_LOCK.acquire(blocking=False)
    EVALUATION_LOCK.release()


def test_evaluation_catalog_suites_and_actual_summary(workspace, monkeypatch):
    """固定套件目录约束执行范围，指标分母来自报告逐题结果而不是页面常量。"""
    from pathlib import Path

    app, client = workspace
    catalog = client.get('/api/evaluations/catalog').json()['suites']
    assert {row['id'] for row in catalog} == {'smoke', 'knowledge', 'context', 'full'}
    assert all(row['scenario_count'] == len(row['scenarios']) for row in catalog)
    assert next(row for row in catalog if row['id'] == 'knowledge')['scenarios'][0]['id'] == 'knowledge.lifecycle'
    calls = []
    def run(command, **kwargs):
        """只替代子进程，验证真正传递给既有脚本的题集。"""
        calls.append(command)
        path = Path(command[command.index('--output')+1])
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'results': [{'scenario_id': 'one', 'deterministic_status': 'passed'},
            {'scenario_id': 'two', 'deterministic_status': 'failed'}, {'scenario_id': 'three'}]}), encoding='utf-8')
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr('fitness_agent.engineering.subprocess.run', run)
    job = client.post('/api/evaluations/offline', json={'suite_id': 'knowledge'}).json()
    assert job['suite_id'] == 'knowledge' and job['scenario_count'] == 1
    assert calls[0].count('--scenario') == 1 and calls[0][-1] == 'knowledge.lifecycle'
    detail = client.get('/api/evaluations/'+job['id']).json()
    assert detail['metrics'] == {'passed': 1, 'failed': 1, 'unverified': 1, 'total': 3, 'pass_rate': 1/3}
    assert detail['configuration']['controls']['runtime_version'] is None
    assert client.get('/api/evaluations').json()[-1]['suite_id'] == 'knowledge'
    for body in ({'suite_id': 'arbitrary'}, {'suite_id': 'full', 'live': True}, {'scenarios': ['anything']}):
        assert client.post('/api/evaluations/offline', json=body).status_code == 422
    assert app.state.db.list('sets') == []


def test_saved_report_exposes_knowledge_quote_version_without_raw_facts(workspace):
    """实际报告接口可回查知识引用，额外私密字段、原始事实及内部消息均不公开。"""
    app, client = workspace
    identity = 'c'*32
    path = app.state.settings.data_dir/'engineering-evaluations'/identity/'report.json'
    path.parent.mkdir(parents=True)
    item = {'id': 'chunk-id', 'source_id': 'knowledge:synthetic', 'source_version': 'revision-hash',
            'collection': 'knowledge', 'quote': '合成记录规则：缺失重量保持未知。', 'title': '合成记录规则',
            'metadata': {'private': 'not-public'}, 'raw_messages': ['not-public']}
    report = {'results': [{'scenario_id': 'knowledge.lifecycle', 'turns': [
        {'card': {'cards': [{'type': 'retrieval', 'retrieval': {'items': [item]}}]}, 'facts': [{'private': 'not-public'}]},
        {'card': {'cards': [{'type': 'retrieval', 'retrieval': {'items': []}}]}},
        {'card': {'text': '旧报告未采集来源卡'}}]}]}
    path.write_text(json.dumps(report), encoding='utf-8')
    app.state.db.put('engineering_evaluations', identity, {'id': identity, 'status': 'completed', 'mode': 'offline'})
    response = client.get('/api/evaluations/'+identity)
    assert response.status_code == 200
    turns = response.json()['results'][0]['turns']
    assert turns[0]['retrieval_evidence'] == [{key: item[key] for key in (
        'id', 'source_id', 'source_version', 'collection', 'quote', 'title')}]
    assert turns[1]['retrieval_evidence'] == [] and turns[2]['retrieval_evidence'] is None
    assert 'not-public' not in response.text and 'raw_messages' not in response.text and '"facts"' not in response.text


def test_search_scope_and_architecture_are_actual_permissions(workspace):
    """本地检索显式校验主题；架构权限复用实际执行器。"""
    from fitness_agent.agent_harness import AgentHarness
    from fitness_agent.engineering import public_event
    _, client = workspace
    architecture = client.get('/api/architecture').json()
    assert architecture['kind'] == 'architecture'
    for role in architecture['roles']:
        assert set(role['tools']) == AgentHarness.allowed_tools(role['id'])
        assert 'confirm_record' not in role['tools']
    assert client.post('/api/evidence/search', json={'thread_id': 'unknown', 'evidence': {'query': '划船'}}).status_code == 404
    result = client.post('/api/evidence/search', json={'thread_id': 'legacy', 'evidence': {'query': '划船'}})
    assert result.status_code == 200 and result.json()['items'] == []
    loaded = public_event({'agent': 'coordinator', 'tool': 'load_tools', 'success': True,
        'args': {'names': ['get_history'], 'internal_context': 'not-public'}}, 1)
    assert loaded['arguments'] == {'names': ['get_history']}


def test_latest_observations_and_invalid_payload_are_consistent(workspace):
    """详情与历史使用同一最新观测；畸形字段及非有限耗时不进入浏览器。"""
    app, client = workspace
    value = {'id': 'latest-attempts', 'status': 'completed', 'thread_id': 'legacy', 'steps': [],
        'model_attempts_version': 1, 'model_attempts_complete': True, 'model_attempts': [{'internal': 'hidden-value'}],
        'card': {'type': 'answer', 'text': '合成回答', 'context_manifest': {
            'model_attempts_version': 1, 'model_attempts_complete': False, 'model_attempts': []}}}
    app.state.db.put('chat_turns', value['id'], value)
    detail = client.get('/api/runs/'+value['id']).json()
    assert detail['model_attempts'] == [] and detail['model_attempts_complete'] is False
    value['card']['context_manifest']['model_attempts'] = [{'internal': 'hidden-value'}]
    app.state.db.put('chat_turns', value['id'], value)
    detail = client.get('/api/runs/'+value['id']).json()
    assert detail['model_attempts'] is None and 'hidden-value' not in json.dumps(detail)
