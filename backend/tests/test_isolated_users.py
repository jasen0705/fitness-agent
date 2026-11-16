"""受邀用户在真实HTTP、Agent上下文、RAG与磁盘状态中的隔离验收，不请求模型。"""
import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from fitness_agent.config import Settings
from fitness_agent.conversation import Message
from fitness_agent.isolated_users import create_service_app
from fitness_agent.retrieval import search_evidence

TOKENS = {'owner': 'owner-token!' * 4, 'alice': 'alice-token-' * 4, 'bob': 'bob-token-' * 4}


def registry(tmp_path, testers=None):
    """仅在临时目录写合成账户注册表，凭据不能进入断言失败的远程正文。"""
    path = tmp_path / 'invites' / 'registry.json'
    path.parent.mkdir(exist_ok=True)
    rows = testers if testers is not None else [
        {'id': name, 'access_token': TOKENS[name], 'monthly_budget': 1.0} for name in ('alice', 'bob')]
    path.write_text(json.dumps({'testers': rows}), encoding='utf-8')
    return path


@pytest.fixture
def gateway(tmp_path):
    """三个身份拥有同一套API，但所有持久化目录和预算独立。"""
    settings = Settings(_env_file=None, data_dir=tmp_path / 'owner', access_token=TOKENS['owner'],
                        asr_vocabulary={'个人热词': 3}, chat_review_enabled=False, chat_tool_mode='full')
    return create_service_app(settings, testers_path=registry(tmp_path), run_workers=False)


def headers(name):
    """测试客户端显式指定当前身份。"""
    return {'X-Access-Token': TOKENS[name]}


def test_http_records_threads_guessed_ids_and_revisions_stay_private(gateway):
    """同幂等编号可分别写入，猜到他人真实编号也不能读、修改、删除或读修订。"""
    with TestClient(gateway) as client:
        records = {}
        for name, weight in [('owner', 60.0), ('alice', 70.0), ('bob', 80.0)]:
            response = client.post('/api/personal-records', headers=headers(name), json={
                'request_id': 'identical-request', 'record': {'kind': 'measurement', 'event_date': '2025-09-01',
                    'metric': 'weight_kg', 'value': weight}})
            assert response.status_code == 200
            records[name] = response.json()
            assert client.post('/api/chat/threads', headers=headers(name), json={'request_id': 'same-thread'}).status_code == 200
            # 空主题不进入历史；写入合成消息后再验证各身份的目录和正文隔离。
            assert client.get('/api/chat/threads', headers=headers(name)).json() == []
            gateway.state.instances[name].state.db.put('chat_turns', 'same-turn', {
                'id':'same-turn', 'thread_id':'same-thread', 'text':'合成消息-'+name,
                'status':'completed', 'steps':[], 'created_at':'2026-01-01',
                'card':{'type':'answer', 'text':'合成回复-'+name}})
        for name in TOKENS:
            listing = client.get('/api/personal-records?start_date=2025-09-01&end_date=2026-10-20', headers=headers(name)).json()
            assert [row['id'] for row in listing['records']] == [records[name]['id']]
            other = 'bob' if name != 'bob' else 'alice'
            identity = records[other]['id']
            assert client.get(f'/api/personal-records/{identity}/revisions', headers=headers(name)).status_code == 404
            assert client.post(f'/api/personal-records/{identity}/delete', headers=headers(name), json={'revision': 1}).status_code == 404
            assert client.put(f'/api/personal-records/{identity}', headers=headers(name), json={
                'revision': 1, 'record': records[other]['record'], 'reason': '合成越权'}).status_code == 404
            assert len(client.get('/api/chat/threads', headers=headers(name)).json()) == 1
            turns = client.get('/api/chat?thread_id=same-thread', headers=headers(name)).json()
            assert [turn['text'] for turn in turns] == ['合成消息-'+name]
        assert client.post('/api/personal-records/'+records['alice']['id']+'/delete', headers=headers('alice'), json={'revision': 1}).status_code == 200
        assert client.get('/api/personal-records?start_date=2025-09-01&end_date=2026-10-20', headers=headers('bob')).json()['records']


def test_real_agent_graph_http_stream_and_restart_do_not_share_context(gateway, monkeypatch):
    """同一轮编号分别经过真实LangGraph；模拟模型检查自身工具事实，重启不串检查点。"""
    from fitness_agent.chat_provider import ChatProvider

    identities = {app.state.db.path: name for name, app in gateway.state.instances.items()}
    calls = []
    for name, app in gateway.state.instances.items():
        app.state.db.put('profile', 'me', {'goal': '合成目标'+name})

    def complete(provider, messages, tools, request_key, *args, **kwargs):
        """只替换远程生成，权限、工具调用、检查点与HTTP落库均使用正式代码。"""
        name = identities[provider.db.path]
        calls.append(name)
        if not any(message['role'] == 'tool' for message in messages):
            return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'same-call', 'type': 'function',
                'function': {'name': 'get_profile', 'arguments': '{"fields":["goal"]}'}}]}
        facts = '\n'.join(message['content'] for message in messages if message['role'] == 'tool')
        assert '合成目标'+name in facts
        assert all('合成目标'+other not in facts for other in TOKENS if other != name)
        return {'role': 'assistant', 'content': '当前合成目标'+name}

    monkeypatch.setattr(ChatProvider, 'complete', complete)
    body = {'request_id': 'identical-agent-turn', 'text': '读取我的目标'}
    with TestClient(gateway) as client:
        for name in TOKENS:
            assert client.post('/api/chat', json=body, headers=headers(name)).status_code == 200
            rows = client.get('/api/chat', headers=headers(name)).json()
            assert rows[-1]['status'] == 'completed'
            assert name in rows[-1]['card']['text']
            stream = client.get('/api/chat/identical-agent-turn/stream', headers=headers(name))
            assert 'event: done' in stream.text and '合成目标'+name in stream.text
        only_alice = {**body, 'request_id': 'alice-private-turn'}
        assert client.post('/api/chat', json=only_alice, headers=headers('alice')).status_code == 200
        assert client.get('/api/chat/alice-private-turn/stream', headers=headers('bob')).status_code == 404
    for app in gateway.state.instances.values():
        assert app.state.db.path.with_name('chat-checkpoints.sqlite3').is_file()
    count = len(calls)
    settings = gateway.state.instances['owner'].state.settings
    path = settings.data_dir.parent/'invites'/'registry.json'
    restarted = create_service_app(settings, testers_path=path, run_workers=False)
    with TestClient(restarted) as client:
        for name in TOKENS:
            rows = client.get('/api/chat', headers=headers(name)).json()
            assert rows and all('合成目标'+name in row['card']['text'] for row in rows)
            assert client.post('/api/chat/identical-agent-turn/retry', headers=headers(name)).json()['status'] == 'completed'
    assert len(calls) == count


def test_media_query_identity_header_precedence_and_path_escape(gateway):
    """媒体查询码仅用于媒体；头优先，外部附件路径即使入库也不能跨目录读取。"""
    for name, app in gateway.state.instances.items():
        directory = app.state.settings.data_dir
        target = directory / 'clip.mp4'
        target.write_bytes(name.encode())
        app.state.db.put('sources', 'same-source', {'id': 'same-source', 'original_path': str(target)})
    alice = gateway.state.instances['alice']
    other_path = gateway.state.instances['bob'].state.settings.data_dir / 'clip.mp4'
    alice.state.db.put('sources', 'escape', {'id': 'escape', 'original_path': str(other_path)})
    with TestClient(gateway) as client:
        for name, token in TOKENS.items():
            assert client.get('/api/media/same-source', params={'token': token}).content == name.encode()
        assert client.get('/api/media/same-source', params={'token': TOKENS['bob']}, headers=headers('alice')).content == b'alice'
        assert client.get('/api/status', params={'token': TOKENS['alice']}).status_code == 401
        assert client.get('/api/media/same-source', params={'token': TOKENS['alice']}, headers={'X-Access-Token': 'wrong'}).status_code == 401
        assert client.get('/api/media/escape', headers=headers('alice')).status_code == 404
        assert client.get('/api/media/same-source?token='+TOKENS['alice']+'&token='+TOKENS['bob']).status_code == 401
        assert client.get('/api/status', headers=[('X-Access-Token', TOKENS['alice']), ('X-Access-Token', TOKENS['bob'])]).status_code == 401
        assert client.get('/api/status', headers={**headers('alice'), 'Origin': 'https://other.invalid'}).status_code == 403
        denied = client.post('/api/personal-records', content=b'not-json')
        assert denied.status_code == 401 and denied.headers['cache-control'] == 'no-store'


def test_rag_cache_budget_and_configuration_are_per_database(gateway):
    """不同用户相同实体/缓存编号不碰撞，词法检索不读另一库，不继承个人热词。"""
    instances = gateway.state.instances
    for name, app in instances.items():
        db = app.state.db
        db.put('memories', 'same-memory', {'id': 'same-memory', 'status': 'active', 'scope': 'long_term',
            'content': '合成划船偏好'+name, 'source_quote': '合成划船偏好'+name, 'use_for_planning': True,
            'created_at': '2026-10-01', 'updated_at': '2026-10-01', 'source': {'role': 'user', 'text': '合成划船偏好'+name}})
        db.cache_set('same-cache-key', {'owner': name})
    alice_db = instances['alice'].state.db
    alice_db.reserve_cost('same-billing-key', 0.1)
    alice_db.settle_cost('same-billing-key', 0.1, {'kind': 'synthetic'})
    for name, app in instances.items():
        result = search_evidence(app.state.db, Message(text='查划船偏好', request_id='same-query'), {
            'query': '划船', 'collections': ['memories'], 'start_date': '2025-09-01', 'end_date': '2026-10-20'})
        assert result['items'] and all(name in row['quote'] for row in result['items'])
        assert app.state.db.cache_get('same-cache-key') == {'owner': name}
        assert len(app.state.db.cost_history()) == (1 if name == 'alice' else 0)
        assert app.state.settings.asr_vocabulary == ({'个人热词': 3} if name == 'owner' else {})
    assert len({app.state.db.path.resolve() for app in instances.values()}) == 3


@pytest.mark.parametrize('change', ['same-id', 'reserved-id', 'same-token', 'owner-token', 'bad-id', 'short-token',
    'unicode-token', 'whitespace-token', 'nan-budget', 'excess-budget', 'unknown-field', 'empty', 'too-many'])
def test_invalid_registry_fails_without_creating_user_databases(tmp_path, change):
    """错误配置不能部分启用账户，校验错误不输出密钥。"""
    rows = [{'id': name, 'access_token': TOKENS[name], 'monthly_budget': 1.0} for name in ('alice', 'bob')]
    if change == 'same-id':
        rows[1]['id'] = 'alice'
    elif change == 'reserved-id':
        rows[0]['id'] = 'owner'
    elif change == 'same-token':
        rows[1]['access_token'] = TOKENS['alice']
    elif change == 'owner-token':
        rows[0]['access_token'] = TOKENS['owner']
    elif change == 'bad-id':
        rows[0]['id'] = '../owner'
    elif change == 'short-token':
        rows[0]['access_token'] = 'short'
    elif change == 'unicode-token':
        rows[0]['access_token'] = '密'*40
    elif change == 'whitespace-token':
        rows[0]['access_token'] = ' '*40
    elif change == 'nan-budget':
        rows[0]['monthly_budget'] = float('nan')
    elif change == 'excess-budget':
        rows[0]['monthly_budget'] = 101.0
    elif change == 'unknown-field':
        rows[0]['data_dir'] = str(tmp_path / 'owner')
    elif change == 'empty':
        rows = []
    elif change == 'too-many':
        rows = [deepcopy(rows[0]) for _ in range(6)]
    with pytest.raises(ValueError) as error:
        create_service_app(Settings(_env_file=None, data_dir=tmp_path/'owner', access_token=TOKENS['owner']),
                           testers_path=registry(tmp_path, rows), run_workers=False)
    assert all(token not in str(error.value) for token in TOKENS.values())
    assert not list(tmp_path.rglob('*.sqlite3'))


def test_directory_junction_check_fails_before_app_creation(tmp_path, monkeypatch):
    """校验路径检查分支；真实Windows链接能力由备份专项单独验收，不冒充操作系统隔离。"""
    from pathlib import Path

    path = registry(tmp_path)
    original = Path.is_junction
    monkeypatch.setattr(Path, 'is_junction', lambda item: item == path.parent/'data' or original(item))
    with pytest.raises(ValueError, match='目录联接'):
        create_service_app(Settings(_env_file=None, data_dir=tmp_path/'owner', access_token=TOKENS['owner']),
                           testers_path=path, run_workers=False)
    assert not list(tmp_path.rglob('*.sqlite3'))


def test_nested_owner_directory_rejected_and_single_user_mode_unchanged(tmp_path):
    """阻止测试目录嵌入个人备份范围；不传注册表时保持旧应用和路径。"""
    path = registry(tmp_path)
    with pytest.raises(ValueError, match='相互包含'):
        create_service_app(Settings(_env_file=None, data_dir=tmp_path, access_token=TOKENS['owner']),
                           testers_path=path, run_workers=False)
    app = create_service_app(Settings(_env_file=None, data_dir=tmp_path/'single', access_token='legacy!token'), run_workers=False)
    with TestClient(app, headers={'X-Access-Token': 'legacy!token'}) as client:
        assert client.get('/api/status').status_code == 200
        assert app.state.db.path.parent == tmp_path/'single'
