"""隔离演示驱动真实运行器与接口；不需要真实 Provider、下载或个人资料。"""
import importlib.util
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from fitness_agent.config import PROJECT_ROOT


@pytest.fixture
def demo():
    """每次使用缓存下的新合成目录，仅复制自制占位媒体，不启动视频分析。"""
    spec = importlib.util.spec_from_file_location('engineering_demo_test', PROJECT_ROOT/'scripts/demo_engineering.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    directory = PROJECT_ROOT/'.cache/engineering-demo-tests'/uuid4().hex
    app = module.make_app(directory, PROJECT_ROOT/'.cache/chat-only-20261023/web')
    with TestClient(app, headers={'X-Access-Token': module.DEMO_TOKEN}) as client:
        yield app, client


def test_scripted_live_runner_handoff_and_history_binding(demo):
    """角色调用走真实图；不同任务详情不会串用，任意输入不消耗下一段脚本。"""
    app, client = demo
    source = app.state.db.get('sources', 'eval-source')
    assert str(app.state.settings.data_dir) in source['media_path']
    assert client.get('/api/media/eval-source').status_code == 200
    assert client.post('/api/imports/link', json={'url': 'https://example.org/video'}).status_code == 410
    first = client.post('/api/demo/tasks/routing.cooperation', json={}).json()['thread_id']
    turn = client.get('/api/chat', params={'thread_id': first}).json()[-1]
    detail = client.get('/api/runs/'+turn['id']).json()
    assert turn['status'] == 'completed' and detail['mode'] == 'scripted_offline'
    assert detail['usage']['delegations'] == 2
    assert {row['tool'] for row in detail['events']} >= {'delegate', 'get_plan', 'get_history'}
    second = client.post('/api/demo/tasks/honesty.missing_weight', json={}).json()['thread_id']
    other = client.get('/api/chat', params={'thread_id': second}).json()[-1]
    assert other['id'] != turn['id'] and client.get('/api/runs/'+turn['id']).json()['thread_id'] == first
    result = client.post('/api/chat', json={'thread_id': second, 'request_id': 'arbitrary-input', 'text': '自由问题，不应消耗脚本'}).json()
    saved = client.get('/api/runs/'+result['id']).json()
    assert saved['events'] == []
    assert client.post('/api/demo/threads/'+second+'/next', json={}).status_code == 200
    assert app.state.db.cost_history() == []


def test_candidate_replacement_confirmation_and_restore(demo):
    """真实续改使旧卡失效，读取无副作用，本人采用幂等且不写实际组。"""
    app, client = demo
    thread = client.post('/api/demo/tasks/progression.adjustment', json={}).json()['thread_id']
    assert client.post('/api/demo/threads/'+thread+'/next', json={}).status_code == 200
    proposals = app.state.db.list('proposals')
    current = next(row for row in proposals if row['status'] == 'pending')
    old = next(row for row in proposals if row['status'] == 'superseded')
    before_sets = app.state.db.list('sets')
    assert client.post('/api/proposals/'+old['id']+'/confirm', json={'revision': old['revision']}).status_code == 409
    for turn in client.get('/api/chat', params={'thread_id': thread}).json():
        assert client.get('/api/runs/'+turn['id']).status_code == 200
    assert app.state.db.list('sets') == before_sets
    for _ in range(2):
        receipt = client.post('/api/proposals/'+current['id']+'/confirm', json={'revision': current['revision']})
        assert receipt.status_code == 200, receipt.text
    assert app.state.db.list('sets') == before_sets
    thread = client.post('/api/demo/tasks/recovery', json={}).json()['thread_id']
    turn = client.get('/api/chat', params={'thread_id': thread}).json()[-1]
    assert turn['status'] == 'failed' and turn['retryable']
    assert client.post('/api/chat/'+turn['id']+'/retry', json={}).status_code == 200
    assert client.get('/api/runs/'+turn['id']).json()['status'] == 'completed'
    assert app.state.db.cost_history() == []


def test_directory_reuse_rejected(demo):
    """演示不能覆盖已有合成目录或指向个人数据目录。"""
    app, _ = demo
    spec = importlib.util.spec_from_file_location('engineering_demo_guard', PROJECT_ROOT/'scripts/demo_engineering.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(ValueError, match='新目录'):
        module.make_app(app.state.settings.data_dir, PROJECT_ROOT/'frontend/dist')
    with pytest.raises(ValueError, match='新目录'):
        module.make_app(PROJECT_ROOT/'not-a-demo-target', PROJECT_ROOT/'frontend/dist')
