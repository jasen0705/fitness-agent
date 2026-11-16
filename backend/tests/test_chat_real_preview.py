"""真实模型预览启动不付费，数据、身份和预算仍隔离；不连接外部服务。"""
import importlib.util
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from fitness_agent.config import PROJECT_ROOT, Settings


@pytest.fixture
def preview(tmp_path, monkeypatch):
    """只替换环境配置，应用、鉴权及预算使用正式实现。"""
    spec = importlib.util.spec_from_file_location('real_chat_preview_test', PROJECT_ROOT/'scripts/serve_chat_preview.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    base = Settings(_env_file=None, api_key='fake-only', vision_input_per_million=.8, vision_output_per_million=2.7)
    monkeypatch.setattr(module, 'Settings', lambda: base)
    front = tmp_path/'frontend'
    (front/'assets').mkdir(parents=True)
    (front/'index.html').write_text('isolated preview', encoding='utf-8')
    directory = PROJECT_ROOT/'.cache/real-chat-preview-tests'/uuid4().hex
    return module, directory, front, base


def test_preview_uses_real_provider_path_with_separate_identity_and_budget(preview):
    """本机调试无需访问码，启动不付费；实际读写仍经过真实应用与来源检查。"""
    module, directory, front, base = preview
    app = module.make_app(directory, front, 1)
    assert app.state.settings.data_dir == directory and app.state.settings.monthly_budget == 1
    assert base.monthly_budget == 100 and app.state.settings.api_key == base.api_key
    assert not hasattr(app.state, 'chat_provider_factory')
    assert not app.state.db.cost_history() and not app.state.db.list('sets')
    assert not (directory/'access-token').exists()
    with TestClient(app) as client:
        status = client.get('/api/status').json()
        assert status['execution_mode'] == 'real_execution' and status['chat_configured']
        assert status['demo_tasks'] == [] and status['budget']['limit'] == 1
        assert client.get('/').text == 'isolated preview'
        assert client.get('/api/chat/threads').status_code == 200
        assert client.post('/api/chat/threads', json={'request_id': 'no-code-debug-001'}).status_code == 200
        blocked = client.post('/api/chat/threads', json={'request_id': 'no-code-debug-002'},
                              headers={'Origin': 'https://unrelated.example'})
        assert blocked.status_code == 403
        assert not app.state.db.cost_history()


def test_coach_preview_uses_gymcoach_without_altering_existing_configuration(preview):
    """启动教练入口实际选中GymCoach，原配置、月预算和训练数据不被修改。"""
    module, directory, front, base = preview
    app = module.make_app(directory, front, None, coach=True)
    assert app.state.settings.chat_coach_backend == 'gymcoach'
    assert not app.state.settings.chat_review_enabled
    assert base.chat_coach_backend == 'standard' and base.chat_review_enabled
    assert app.state.settings.monthly_budget == base.monthly_budget
    with TestClient(app) as client:
        assert client.get('/api/status').json()['chat_coach_backend'] == 'gymcoach'
    assert not app.state.db.cost_history() and not app.state.db.list('external_sets')


def test_preview_refuses_existing_or_business_directory_and_budget_increase(preview):
    """预览不得覆盖已有空间，或借预览提高现有供应商预算。"""
    module, directory, front, base = preview
    for invalid in (PROJECT_ROOT/'.data', directory.parent):
        with pytest.raises(ValueError, match='新目录'):
            module.make_app(invalid, front, 1)
    for amount in (0, float('inf'), base.monthly_budget+1):
        with pytest.raises(ValueError, match='预算'):
            module.make_app(directory, front, amount)
    assert not directory.exists()


def test_explicit_resume_preserves_saved_history_records_and_costs(preview):
    """真实应用重新加载同一SQLite，历史、实际组和账本不被重新创建或清空。"""
    module, directory, front, _ = preview
    app = module.make_app(directory, front, 1)
    db = app.state.db
    history = {'id': 'saved-turn', 'status': 'completed', 'text': '合成历史', 'thread_id': 'topic'}
    db.put('chat_turns', history['id'], history)
    db.put('external_sets', 'saved-set', {'id': 'saved-set', 'marker': 'synthetic'})
    db.reserve_cost('saved-cost', .1)
    db.settle_cost('saved-cost', .1, {'kind': 'synthetic'})
    costs = db.cost_history()
    resumed = module.make_app(directory, front, 1, resume=True)
    assert resumed.state.db.get('chat_turns', history['id']) == history
    assert resumed.state.db.get('external_sets', 'saved-set')['marker'] == 'synthetic'
    assert resumed.state.db.cost_history() == costs
    assert resumed.state.settings.monthly_budget == 1
    assert not hasattr(resumed.state, 'chat_provider_factory')


def test_resume_requires_existing_database_and_explicit_path(preview):
    """路径写错必须报错，不能把空目录冒充恢复成功。"""
    module, directory, front, _ = preview
    with pytest.raises(ValueError, match='已有数据库'):
        module.make_app(directory, front, 1, resume=True)
    with pytest.raises(SystemExit) as error:
        module.main(['--resume'])
    assert error.value.code == 2
    assert not directory.exists()


def test_daily_resume_uses_project_budget_without_resetting_spending(preview):
    """日常恢复不继承测试1元限额；原花费、提醒值与实际组保持不变。"""
    module, directory, front, base = preview
    base.warning_budget = 67
    preview_app = module.make_app(directory, front, 1)
    db = preview_app.state.db
    db.put('external_sets', 'saved-training-set', {'id': 'saved-training-set', 'marker': 'synthetic'})
    db.reserve_cost('already-spent', .89)
    db.settle_cost('already-spent', .89, {'kind': 'synthetic'})
    original_costs = db.cost_history()
    daily = module.make_app(directory, front, None, resume=True)
    assert daily.state.settings.monthly_budget == base.monthly_budget == 100
    assert daily.state.settings.warning_budget == base.warning_budget == 67
    assert daily.state.db.cost_history() == original_costs
    assert daily.state.db.get('external_sets', 'saved-training-set')['marker'] == 'synthetic'
    assert daily.state.db.reserve_cost('daily-reservation', .2)
    daily.state.db.release_cost('daily-reservation')
    with TestClient(daily) as client:
        status = client.get('/api/status').json()
        assert status['budget']['limit'] == 100 and status['budget']['spent'] == .89
    restored_test = module.make_app(directory, front, 1, resume=True)
    assert restored_test.state.settings.monthly_budget == 1
    from fitness_agent.db import BudgetExceeded

    with pytest.raises(BudgetExceeded):
        restored_test.state.db.reserve_cost('test-reservation', .2)


def test_cli_distinguishes_daily_from_explicit_and_default_test_limits(preview, monkeypatch):
    """检查实际CLI分支，普通测试不因日常修复变成无限额，日常也不能误带测试限额。"""
    module, directory, front, _ = preview
    launched = []
    ports = []
    monkeypatch.setattr(module, 'make_app', lambda data, frontend, budget, **kwargs: launched.append((data, budget, kwargs)))
    monkeypatch.setattr(module.uvicorn, 'run', lambda *args, **kwargs: ports.append(kwargs['port']))
    module.main(['--daily', '--data-dir', str(directory), '--frontend-dir', str(front), '--resume'])
    assert launched[-1] == (directory, None, {'resume': True, 'coach': False})
    assert ports[-1] == 8777
    module.main(['--data-dir', str(directory)])
    assert launched[-1][1] == 1
    assert ports[-1] == 8783
    module.main(['--budget', '3', '--data-dir', str(directory)])
    assert launched[-1][1] == 3
    module.main(['--daily', '--coach', '--data-dir', str(directory)])
    assert launched[-1] == (directory, None, {'resume': False, 'coach': True})
    for arguments in (['--daily', '--budget', '1'], ['--daily']):
        with pytest.raises(SystemExit) as error:
            module.main(arguments)
        assert error.value.code == 2
