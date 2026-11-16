"""知识文档实际 API、检索版本和撤回边界，全部使用临时合成数据。"""
import importlib.util
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.evaluation import SCENARIOS, evaluate_run
from fitness_agent.retrieval import read_evidence, search_evidence
from fitness_agent.semantic_retrieval import ensure_semantic_schema


@pytest.fixture
def workspace(tmp_path):
    """独立身份无密钥，不启动后台索引或模型。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token='knowledge-test'), run_workers=False)
    with TestClient(app, headers={'X-Access-Token': 'knowledge-test'}) as client:
        yield app, client


def test_document_lifecycle_search_versions_and_conflicts(workspace):
    """文档进入 Agent 同一知识检索，修订原文、旧页冲突及撤回立即生效。"""
    app, client = workspace
    body = {'request_id': 'document-test-001', 'title': '划船记录', 'content': '划船重量没写时保持未知。',
            'source': '本人学习笔记', 'category': 'recording'}
    response = client.post('/api/knowledge', json=body)
    assert response.status_code == 201
    original = response.json()
    identity = original['id']
    assert identity.startswith('knowledge:') and original['revision'] == 1 and original['verified'] is False
    assert original['chunks'] == [{'start': 0, 'end': len(body['content']), 'text': body['content'], 'indexed': True}]
    assert client.post('/api/knowledge', json=body).json()['id'] == identity
    assert client.post('/api/knowledge', json={**body, 'content': '其他内容'}).status_code == 409
    page = client.get('/api/knowledge?query=划船&category=recording&limit=1').json()
    assert page['total'] == 1 and page['items'][0]['chunk_count'] == 1 and not page['has_more']
    assert 'content' not in page['items'][0]
    context = SimpleNamespace(thread_id='legacy', session_id=None)
    first = search_evidence(app.state.db, context, {'query': '划船', 'collections': ['knowledge']})['items'][0]
    assert first['quote'] == body['content'] and first['source_version'] == original['source_version']
    assert first['metadata']['verified'] is False
    edit = {key: value for key, value in body.items() if key != 'request_id'}
    second = client.put('/api/knowledge/'+identity, json={**edit, 'content': '划船计划组不等于完成组。', 'revision': 1}).json()
    assert second['revision'] == 2 and second['source_version'] != original['source_version']
    latest = read_evidence(app.state.db, context, {'id': first['id']})
    assert latest['quote'] == second['content'] and latest['source_version'] == second['source_version']
    assert client.put('/api/knowledge/'+identity, json={**edit, 'revision': 1}).status_code == 409
    assert client.request('DELETE', '/api/knowledge/'+identity, json={'revision': 1}).status_code == 409
    assert client.request('DELETE', '/api/knowledge/'+identity, json={'revision': 2}).status_code == 200
    assert client.get('/api/knowledge/'+identity).status_code == 404
    assert client.post('/api/knowledge', json=body).status_code == 409
    assert client.get('/api/knowledge').json()['total'] == 0
    assert search_evidence(app.state.db, context, {'query': '划船', 'collections': ['knowledge']})['items'] == []
    assert app.state.db.list('sets') == app.state.db.list('external_sets') == []
    assert app.state.db.cost_history() == []


def test_validation_identity_and_unindexed_long_sentence(workspace, tmp_path):
    """文档不能自报核实状态，鉴权与身份隔离不因新入口改变。"""
    _, client = workspace
    payload = {'request_id': 'document-long-001', 'title': '合成超长资料', 'content': '长'*1600+'。\n短句。'}
    row = client.post('/api/knowledge', json=payload).json()
    assert row['chunk_count'] == 1 and not row['chunks'][0]['indexed'] and row['chunks'][1]['indexed']
    assert ''.join(segment['text'] for segment in row['chunks']) == payload['content']
    app, _ = workspace
    hits = search_evidence(app.state.db, SimpleNamespace(thread_id='legacy', session_id=None),
                           {'query': '超长资料', 'collections': ['knowledge']})['items']
    assert len(hits) == 1 and hits[0]['quote'] == '短句。'
    for changes in ({'verified': True}, {'title': ' '}, {'content': ' '}, {'category': 'personal'}, {'content': 'x'*20001}):
        assert client.post('/api/knowledge', json={**payload, **changes}).status_code == 422
    assert client.get('/api/knowledge?category=unknown').status_code == 422
    assert client.get('/api/knowledge?limit=51').status_code == 422
    assert client.get('/api/knowledge', headers={'X-Access-Token': 'wrong'}).status_code == 401
    other = create_app(Settings(_env_file=None, data_dir=tmp_path/'other', access_token='other'), run_workers=False)
    with TestClient(other, headers={'X-Access-Token': 'other'}) as second:
        assert second.get('/api/knowledge').json()['total'] == 0
        assert second.get('/api/knowledge/'+row['id']).status_code == 404


def test_document_revision_and_revoke_clear_semantic_derivatives(workspace):
    """已安装的语义派生缓存不会在知识更正后保留旧资料引用。"""
    app, client = workspace
    db = app.state.db
    body = {'request_id': 'document-vector-001', 'title': '合成知识', 'content': '合成知识原文。'}
    row = client.post('/api/knowledge', json=body).json()
    with db.transaction() as conn:
        ensure_semantic_schema(conn)
        chunk = conn.execute('SELECT id,source_version FROM retrieval_documents').fetchone()
        conn.execute('INSERT INTO retrieval_vectors VALUES(?,?,?)', ('synthetic', 'old-hash', '[1,0]'))
        conn.execute('INSERT INTO retrieval_vector_links VALUES(?,?,?,?)', (chunk['id'], 'synthetic', 'old-hash', chunk['source_version']))
        conn.execute('INSERT INTO retrieval_rank_cache VALUES(?,?,?)', ('synthetic', '{}', '2026-01-01'))
    assert client.put('/api/knowledge/'+row['id'], json={'revision': 1, 'title': row['title'], 'content': '合成知识修订。'}).status_code == 200
    with db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM retrieval_vector_links').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM retrieval_vectors').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM retrieval_rank_cache').fetchone()[0] == 0


@pytest.mark.parametrize('tool_mode', ['full', 'progressive'])
def test_knowledge_lifecycle_scenario_and_regression_detection(tmp_path, tool_mode):
    """固定回答仍须取得真实知识工具事实，破坏撤回命中会让评测失败。"""
    spec = importlib.util.spec_from_file_location('knowledge_evaluation_cli', PROJECT_ROOT/'scripts/evaluate_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scenario = next(row for row in SCENARIOS if row.id == 'knowledge.lifecycle')
    provider = module.ScriptedProvider(module.scripted_responses(scenario.id), tool_mode=tool_mode)
    turns, observations = module.run_scenario(scenario, tmp_path/tool_mode, provider)
    result = evaluate_run(scenario, turns, observations)
    assert result['deterministic_status'] == 'passed', json.dumps(result, ensure_ascii=False)
    assert result['status'] == result['content_review']['status'] == 'unverified'
    observations['knowledge_lifecycle'] = ['created']
    assert evaluate_run(scenario, turns, observations)['deterministic_status'] == 'failed'
