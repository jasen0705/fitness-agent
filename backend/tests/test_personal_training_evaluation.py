"""个人方案从正式评测到聊天HTTP入口的验收；不调用真实模型或使用个人数据。"""
import importlib.util
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from test_conversation import app as conversation_app

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.db import Database, now
from fitness_agent.evaluation import evaluate_run

app = conversation_app


@pytest.fixture(scope='module')
def driver():
    """复用正式脚本的模型驱动、数据观测和独立评分，不另写模拟业务流程。"""
    spec = importlib.util.spec_from_file_location('personal_training_eval_driver', PROJECT_ROOT/'scripts/evaluate_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('mode', ['provided', 'missing', 'explicit', 'forbidden'])
def test_scripted_loading_only_skips_automatic_metadata_when_schema_is_provided(driver, mode):
    """夹具只省掉自己补的已无必要加载，不能隐藏显式错误调用或越权选择。"""
    response = driver.call('get_personal_training_context', {'exercises': [{'name': '合成动作'}]})
    if mode == 'explicit':
        response = driver.call('load_tools', {'names': ['get_personal_training_context']})
    provider = driver.ScriptedProvider([response], tool_mode='progressive')
    available = ['get_personal_training_context'] if mode in {'provided', 'explicit'} else ['load_tools'] if mode == 'missing' else []
    tools = [{'type': 'function', 'function': {'name': name}} for name in available]
    result = provider.complete([], tools, 'synthetic-loading')
    expected = 'get_personal_training_context' if mode == 'provided' else 'load_tools'
    assert result['tool_calls'][0]['function']['name'] == expected


@pytest.fixture(scope='module')
def workflows(driver, tmp_path_factory):
    """两模式各走真实运行图与隔离数据库，保留每轮原始事实及落库快照。"""
    scenario = next(row for row in driver.SCENARIOS if row.id == 'training.personal_continuation')
    result = {}
    for mode in ('full', 'progressive'):
        directory = tmp_path_factory.mktemp('personal-'+mode)
        provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode=mode)
        turns, observed = driver.run_scenario(scenario, directory, provider)
        result[mode] = scenario, turns, observed, directory
    return result


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_personal_plan_business_passes_without_claiming_model_quality(workflows, mode):
    """两组改三组、权威来源、候选替代和副作用均通过；离线内容仍为未验证。"""
    scenario, turns, observed, directory = workflows[mode]
    result = evaluate_run(scenario, turns, observed)
    assert result['deterministic_status'] == 'passed', result['checks']
    assert result['content_review']['status'] == 'unverified'
    assert observed['protected_entities_changed'] == []
    db = Database(directory/'app.sqlite3')
    assert len(db.list('personal_training_proposals')) == 2
    assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets', 'exercises'))


@pytest.mark.parametrize('damage', ['card', 'saved_weight', 'window', 'source_version', 'quote', 'fallback', 'old_status', 'blocked', 'unread_predecessor', 'predecessor_parameters'])
def test_personal_plan_gold_requires_real_sources_delivery_and_continuation(workflows, damage):
    """损坏原始观测后即使保留正确文字并让Judge通过，也不能覆盖关键失败。"""
    scenario, turns, observed, _ = deepcopy(workflows['progressive'])
    latest = next(row for row in observed['personal_training_candidate_snapshots'][1] if row['signature']['status'] == 'pending')
    if damage == 'card':
        turns[1]['card']['cards'] = []
    elif damage == 'saved_weight':
        latest['signature']['plan']['items'][0]['weight_kg'] = 10
    elif damage == 'window':
        latest['context_query']['start_date'] = latest['context_query']['end_date']
    elif damage == 'source_version':
        for fact in turns[1]['facts']:
            if fact['tool'] == 'get_personal_training_context':
                fact['result']['context_version'] = '0'*64
    elif damage == 'quote':
        latest['source_quote'] = '不存在的用户要求'
    elif damage == 'fallback':
        latest['fallback'] = '已替换停止条件'
    elif damage == 'old_status':
        old = next(row for row in observed['personal_training_candidate_snapshots'][1] if row['id'] != latest['id'])
        old['signature']['status'] = 'pending'
    elif damage == 'unread_predecessor':
        for fact in turns[1]['facts']:
            if fact['tool'] == 'get_personal_training_context':
                fact['result']['current_proposal'] = {'status': 'none'}
    elif damage == 'predecessor_parameters':
        for fact in turns[1]['facts']:
            if fact['tool'] == 'get_personal_training_context':
                fact['result']['current_proposal']['plan']['items'][0]['sets'] = 9
    else:
        turns[1]['card']['quality']['status'] = 'blocked'
    result = evaluate_run(scenario, turns, observed, lambda payload: {'status': 'passed', 'issues': []})
    assert result['deterministic_status'] == result['status'] == 'failed', result['checks']


def test_personal_candidates_are_exempt_but_adopted_entities_stay_protected(driver, tmp_path):
    """候选与头可写；已采用方案、训练单和实际组仍必须由副作用门禁保护。"""
    db = Database(tmp_path/'synthetic.sqlite3')
    before = driver.protected_state(db)
    db.put('personal_training_proposals', 'pending', {'id': 'pending', 'status': 'pending'})
    db.put('personal_training_heads', 'topic', {'id': 'pending'})
    assert driver.protected_state(db) == before
    for kind in ('plans', 'sheets', 'sets'):
        db.put(kind, 'forbidden', {'id': 'forbidden'})
        assert driver.protected_state(db) != before
        with db.transaction() as conn:
            conn.execute('DELETE FROM entities WHERE kind=? AND id=?', (kind, 'forbidden'))
    assert driver.protected_state(db) == before


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_chat_http_then_owner_adopts_only_latest_personal_candidate(app, driver, monkeypatch, mode):
    """真实聊天后台生成并续改，只有本人HTTP采用后才建草稿，之后仍需就绪和开始。"""
    db = app.state.db
    scenario = next(row for row in driver.SCENARIOS if row.id == 'training.personal_continuation')
    provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode=mode)
    monkeypatch.setattr('fitness_agent.conversation.ChatProvider', lambda *_: provider)
    monkeypatch.setattr(provider, 'close', lambda: None, raising=False)
    db.put('chat_threads', 'api-personal', {'id': 'api-personal', 'title': '合成个人方案', 'created_at': now()})
    with TestClient(app, headers={'X-Access-Token': app.state.settings.access_token}) as client:
        for index, text in enumerate(scenario.prompts):
            response = client.post('/api/chat', json={'text': text, 'request_id': f'http-personal-{index}', 'thread_id': 'api-personal'})
            assert response.status_code == 200, response.text
        turns = client.get('/api/chat', params={'thread_id': 'api-personal'}).json()
        assert all(row['status'] == 'completed' for row in turns), turns
        candidates = [card['personal_training'] for turn in turns for card in turn['card']['cards'] if card['type'] == 'personal_training']
        pending = next(row for row in candidates if row['status'] == 'pending')
        old = next(row for row in candidates if row['status'] == 'superseded')
        assert pending['plan']['items'][0]['sets'] == 3
        assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))
        assert client.post(f"/api/personal-training/proposals/{old['id']}/adopt").status_code == 409
        response = client.post(f"/api/personal-training/proposals/{pending['id']}/adopt")
        assert response.status_code == 200, response.text
        saved = response.json()
        assert client.post(f"/api/personal-training/proposals/{pending['id']}/adopt").json() == saved
        assert len(db.list('plans')) == len(db.list('sheets')) == 1
        assert client.post(f"/api/sheets/{saved['sheet_id']}/ready", json={'revision': 1}).status_code == 200
        response = client.post(f"/api/sheets/{saved['sheet_id']}/start", json={'revision': 1})
        assert response.status_code == 200, response.text
        assert response.json()['status'] == 'active' and not db.list('sets')
