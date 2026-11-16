"""评测归属按本次费用回执取模型，不将旧轮次、预留或主模型标签混入审核比较。"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fitness_agent.db import Database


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
