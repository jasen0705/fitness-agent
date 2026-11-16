"""按需工具评测脚本的费用账本、恢复及同任务字段检查，全部离线。"""
import importlib.util
from pathlib import Path

import pytest

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.db import Database


def load_cli(monkeypatch):
    """从正式脚本加载，复用现有评测驱动，不在测试中复制指标实现。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT/'scripts'))
    spec = importlib.util.spec_from_file_location('tool_loading_evaluation', PROJECT_ROOT/'scripts/evaluate_tool_loading.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_offline_pair_keeps_same_business_outcome_and_reports_loading_cost(tmp_path, monkeypatch):
    """两个模式同任务同上限，元工具额外一次调用必须如实计入，不生成实际餐。"""
    cli = load_cli(monkeypatch)
    rows = []
    for mode in ('full', 'progressive'):
        settings = Settings(_env_file=None, data_dir=tmp_path/mode, chat_tool_mode=mode, monthly_budget=.25)
        rows.append(cli.run_case(mode, settings, False))
    assert all(row['business_field_matches'] and row['actual_lookup'] and row['actual_records_written'] == 0 for row in rows)
    assert rows[1]['runtime_model_attempts'] == rows[0]['runtime_model_attempts']+1
    assert rows[1]['model_inputs'][0]['tool_schema_estimated_tokens'] < rows[0]['model_inputs'][0]['tool_schema_estimated_tokens']
    assert all(row['budget']['spent'] == 0 and row['content_review'] == 'unverified' for row in rows)


def test_json_usage_and_completed_checkpoint_resume_do_not_repay(tmp_path, monkeypatch):
    """冻结真实报告失败：usage是JSON字符串；补报告从原检查点恢复，不能重新调用。"""
    cli = load_cli(monkeypatch)
    settings = Settings(_env_file=None, data_dir=tmp_path, chat_tool_mode='full', monthly_budget=.25)
    original = cli.run_case('full', settings, False)
    ledger = Database(settings.db_path, .25)
    ledger.reserve_cost('synthetic-record', .01)
    ledger.settle_cost('synthetic-record', .001, {'kind': 'offline-fixture', 'prompt_tokens': 20, 'completion_tokens': 3})

    def no_model(*_args, **_kwargs):
        """已完成检查点应直接返回，补统计不消费模型。"""
        raise AssertionError('恢复统计不应重新调用模型')

    monkeypatch.setattr(cli.ScriptedProvider, 'complete', no_model)
    restored = cli.run_case('full', settings, False)
    assert restored['recovered_checkpoint'] and restored['latency_ms'] is None
    assert restored['pending_proposals'][0]['id'] == original['pending_proposals'][0]['id']
    assert restored['reported_prompt_tokens'] == 20 and restored['reported_completion_tokens'] == 3
    assert restored['budget']['spent'] == .001


def test_resume_configuration_binds_cap_prices_and_prompt_without_keys(monkeypatch):
    """恢复模式、模型或额度不同不能当同条件对照，报告配置不包含凭据。"""
    cli = load_cli(monkeypatch)
    settings = Settings(_env_file=None, chat_api_key='TEST_NOT_REAL', data_dir=Path('.cache/unused-eval-config'))
    snapshot = cli.experiment_config(settings, True, .5)
    assert snapshot != cli.experiment_config(settings, False, .5)
    assert snapshot != cli.experiment_config(settings, True, .2)
    assert snapshot != cli.experiment_config(settings.model_copy(update={'chat_max_output_tokens': 8192}), True, .5)
    assert snapshot != cli.experiment_config(settings.model_copy(update={'vision_input_per_million': .2}), True, .5)
    assert 'TEST_NOT_REAL' not in str(snapshot) and cli.reduction(0, 10) is None and cli.reduction(10, 20) == -100


def test_runtime_upgrade_cannot_repay_an_old_completed_experiment(tmp_path, monkeypatch):
    """运行时升级后，旧目录不能作为没有检查点的新任务再次调用或付费。"""
    cli = load_cli(monkeypatch)
    settings = Settings(_env_file=None, data_dir=tmp_path, chat_tool_mode='full', monthly_budget=.25)
    original = cli.run_case('full', settings, False)
    snapshot = cli.experiment_config(settings, True, .5)
    monkeypatch.setattr(cli, 'RUNTIME_VERSION', cli.RUNTIME_VERSION+1)
    assert snapshot != cli.experiment_config(settings, True, .5)

    def no_model(*_args, **_kwargs):
        """版本不符应在构造真实供应商客户端之前阻断。"""
        raise AssertionError('版本不符不能重新请求模型')

    monkeypatch.setattr(cli, 'ChatProvider', no_model)
    with pytest.raises(ValueError, match='运行时版本不同'):
        cli.run_case('full', settings, True)
    assert Database(settings.db_path).list('personal_record_proposals')[0]['id'] == original['pending_proposals'][0]['id']
