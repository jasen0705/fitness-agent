"""评测归属按本次费用回执取模型，不将旧轮次、预留或主模型标签混入审核比较。"""
import importlib.util
import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from fitness_agent.db import Database
from fitness_agent.config import PROJECT_ROOT, Settings


@pytest.mark.parametrize(('split', 'prefix', 'count'), [
    ('development', 'd', 8), ('heldout', 'h', 8), ('roles', 'r', 6),
])
def test_published_default_question_set(tmp_path, split, prefix, count):
    """从任意工作目录使用默认入口，冻结组内缺少一道题也应使发布检查失败。"""
    script = PROJECT_ROOT / 'scripts/evaluate_response_purpose.py'
    result = subprocess.run([sys.executable, str(script), '--split', split],
                            cwd=tmp_path, capture_output=True, check=True)
    plan = json.loads(result.stdout)
    assert plan['live'] is False
    assert sorted(plan['cases']) == [f'{prefix}{i:02d}' for i in range(1, count + 1)]


def test_recovery_evidence_is_independent_of_history_and_tool_availability(monkeypatch):
    """历史缺失和工具故障沿用完整题的恢复条件，未知恢复仍保留相同可用时间。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / 'scripts'))
    from evaluate_response_purpose import recovery_context

    day = date(2026, 1, 4)
    known = recovery_context('complete', day)
    assert recovery_context('missing_records', day) == recovery_context('tool_failure', day) == known
    unknown = recovery_context('unknown_recovery', day)
    assert '精力正常' in known and '精力正常' not in unknown
    assert '四十分钟' in known and '四十分钟' in unknown


@pytest.mark.parametrize('interrupted', [False, True])
def test_read_only_trial_detects_actual_meal_write(tmp_path, monkeypatch, interrupted):
    """只读案例意外写一餐，无论随后返回文字还是中断，都要留下证据并使对照失败。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / 'scripts'))
    from evaluate_response_purpose import main
    from fitness_agent.system_actions import system_action

    settings = Settings(_env_file=None, chat_model='synthetic', chat_api_key='synthetic',
                        chat_input_per_million=1, chat_output_per_million=1, data_dir=tmp_path)
    monkeypatch.setattr('fitness_agent.config.Settings', lambda **_: settings)
    monkeypatch.setattr('fitness_agent.chat_provider.ChatProvider', lambda *_: SimpleNamespace(
        model='synthetic', input_rate=1, output_rate=1, close=lambda: None, settings=settings))

    def write_meal(runner):
        """通过该案例自己的业务入口落库，模拟写后直接回复或中断。"""
        row = {'kind': 'meal', 'meal': 'lunch', 'event_date': '2026-01-04', 'items': [{'name': '合成餐'}]}
        receipt = system_action(runner.db, runner.body, {'mode': 'execute', 'action': 'POST /api/personal-records',
            'source_quote': runner.body.text, 'parameters': {'body': {'record': row}}})
        assert receipt['result']['revision'] == 1
        if interrupted:
            raise RuntimeError('synthetic interruption')
        return {'text': '这里是你的记录。'}

    monkeypatch.setattr('fitness_agent.agents.FitnessAgent.run', write_meal)
    dataset = tmp_path / 'sample.json'
    dataset.write_text(json.dumps({'cases': [{'id': 'incident', 'split': 'heldout', 'task': 'lookup',
        'evidence': 'missing_records', 'text': '查看合成餐记录'}]}), encoding='utf-8')
    output = tmp_path / 'results'
    monkeypatch.setattr(sys, 'argv', ['evaluate_response_purpose.py', '--live', '--dataset', str(dataset),
                                     '--split', 'heldout', '--output', str(output)])
    assert main() == 1
    trial = json.loads((output / 'candidate-heldout.jsonl').read_text(encoding='utf-8'))
    assert trial['unchanged'] is False and trial['cost_cny'] == 0
    if interrupted:
        assert trial['error_type'] == 'RuntimeError' and trial['answer'] is None
    else:
        assert trial['answer'] == '这里是你的记录。' and 'error_type' not in trial


def test_model_attribution_uses_only_this_runs_settled_records(tmp_path):
    """同一账本旧Flash、新Pro和Flash审核共存时，只返回本轮已结算分布且不写账本。"""
    script = Path(__file__).resolve().parents[2]/'scripts/evaluate_response_purpose.py'
    spec = importlib.util.spec_from_file_location('response_purpose_evaluation', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = Database(tmp_path/'app.sqlite3')
    for key, model in [('old', 'flash'), ('main', 'pro'), ('review1', 'flash'), ('review2', 'flash')]:
        db.reserve_cost(key, .1)
        db.settle_cost(key, .05, {'model': model})
    db.reserve_cost('pending', .1)
    before = db.cost_history()
    assert module.settled_models(db, {'main', 'review1', 'review2', 'pending'}) == {'flash': 2, 'pro': 1}
    assert module.settled_models(db, set()) == {}
    assert db.cost_history() == before


def test_same_comparison_directory_keeps_the_executed_harness(tmp_path):
    """相同脚本可复用，另一版本或未留存来源的旧结果不能被新文件冒充。"""
    script = Path(__file__).resolve().parents[2]/'scripts/evaluate_response_purpose.py'
    spec = importlib.util.spec_from_file_location('response_purpose_harness', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    digest = module.freeze_harness(tmp_path, b'original harness')
    assert module.freeze_harness(tmp_path, b'original harness') == digest
    with pytest.raises(ValueError):
        module.freeze_harness(tmp_path, b'changed harness')
    assert (tmp_path/'harness-used.py').read_bytes() == b'original harness'
    legacy = tmp_path/'legacy'
    legacy.mkdir()
    (legacy/'old-results.jsonl').write_text('{}\n', encoding='utf-8')
    with pytest.raises(ValueError):
        module.freeze_harness(legacy, b'new harness')
    assert not (legacy/'harness-used.py').exists()


def test_fixture_rejects_unpaired_weight_bases_before_live_setup(tmp_path):
    """合成组与口径不配对时，在读取模型配置和创建费用目录之前失败。"""
    script = Path(__file__).resolve().parents[2]/'scripts/evaluate_response_purpose.py'
    dataset = tmp_path/'invalid.json'
    dataset.write_text(json.dumps({'cases': [{'id': 'bad', 'split': 'heldout',
        'records': [[1, '动作', 10, 8]], 'weight_bases': ['per_hand', None]}]}), encoding='utf-8')
    output = tmp_path/'results'
    result = subprocess.run([sys.executable, str(script), '--live', '--dataset', str(dataset),
        '--output', str(output)], capture_output=True, check=False)
    assert result.returncode == 2
    assert not output.exists()
