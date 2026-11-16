"""冻结评测重评分：完整性、原结论隔离、无模型/业务访问和文件保护。"""
import importlib.util
import json
import sys
from copy import deepcopy
from dataclasses import asdict

import httpx
import pytest

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.db import Database
from fitness_agent.evaluation import Scenario, build_report, evaluate_run


@pytest.fixture
def scorer(monkeypatch):
    """加载正式重评分入口；测试不创建任何模型客户端或配置实例。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT/'scripts'))
    spec = importlib.util.spec_from_file_location('agent_rescore_cli', PROJECT_ROOT/'scripts/score_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def frozen():
    """原报告含一次已有内容通过和非零费用，重评分不能继承为本轮支出或质量结论。"""
    case = Scenario('frozen.general', '冻结问题', ('解释RM',), no_tools=True)
    turn = {'prompt': '解释RM', 'status': 'completed', 'card': {'text': '原回答', 'cards': [],
        'agent_usage': {'model_calls': 2, 'tool_calls': 0, 'delegations': 0}}, 'facts': [], 'steps': [],
        'latency_ms': 500, 'cost_cny': 0.25}
    result = evaluate_run(case, [turn], {'protected_entities_changed': []},
                          lambda payload: {'status': 'passed', 'issues': []})
    report = build_report([result], 'live', configuration={'controls': {'fixture': 'frozen'}})
    report['cost_cny'] = 0.25
    return report, [asdict(case)]


def test_rescore_never_reads_config_database_or_network_and_keeps_old_metrics(scorer, frozen, monkeypatch):
    """真实评分器在禁止配置、数据库、网络访问时仍可运行；原输入不变。"""
    source, cases = frozen
    source['results'][0]['metrics']['api_key'] = 'PRIVATE_METRIC_SECRET'
    original = deepcopy(frozen)

    def forbidden(*args, **kwargs):
        """任何意外访问立即失败，不能以离线标签代替验证。"""
        raise AssertionError('unexpected external access')

    monkeypatch.setattr(Settings, '__init__', forbidden)
    monkeypatch.setattr(Database, '__init__', forbidden)
    monkeypatch.setattr(httpx.Client, 'send', forbidden)
    report = scorer.rescore(source, cases, source_sha256='source', cases_sha256='cases')
    run = report['results'][0]
    assert report['mode'] == 'rescore' and report['coverage_complete'] is True
    assert run['deterministic_status'] == 'passed' and run['content_review']['status'] == 'unverified'
    assert run['source_content_review_status'] == 'passed'
    assert run['recorded_execution_metrics']['model_calls'] == 2
    assert run['recorded_execution_metrics']['cost_cny'] == report['source_recorded_cost_cny'] == 0.25
    assert run['metrics']['model_calls'] == run['metrics']['tool_calls'] == report['cost_cny'] == 0
    assert 'latency_ms' not in run['metrics'] and run['metrics']['scoring_latency_ms'] >= 0
    assert report['formal_business_integrity'] == 'not_accessed'
    assert 'PRIVATE_METRIC_SECRET' not in json.dumps(report)
    assert frozen == original


@pytest.mark.parametrize('damage', ['missing', 'duplicate_case', 'duplicate_result', 'fingerprint', 'request',
                                  'observations', 'extra_field', 'dropped_check', 'duplicate_check', 'recursive'])
def test_rescore_rejects_incomplete_or_changed_frozen_inputs(scorer, frozen, damage):
    """不能补齐缺题、改题、换金标或默默删除旧检查后再宣称改善。"""
    source, cases = deepcopy(frozen)
    if damage == 'missing':
        source['results'] = []
    elif damage == 'duplicate_case':
        cases += deepcopy(cases)
    elif damage == 'duplicate_result':
        source['results'] += deepcopy(source['results'])
    elif damage == 'fingerprint':
        cases[0]['title'] = '已改题'
    elif damage == 'request':
        source['results'][0]['turns'][0]['prompt'] = '不同请求'
    elif damage == 'observations':
        source['results'][0].pop('observations')
    elif damage == 'extra_field':
        cases[0]['execute_python'] = 'must never run'
    elif damage == 'dropped_check':
        source['results'][0]['checks'].append({'id': 'custom_assertion', 'status': 'passed'})
    elif damage == 'duplicate_check':
        source['results'][0]['checks'] += source['results'][0]['checks'][:1]
    else:
        source['mode'] = 'rescore'
    with pytest.raises(ValueError):
        scorer.rescore(source, cases, source_sha256='source', cases_sha256='cases')


def test_cli_writes_failures_and_refuses_to_overwrite_any_existing_file(scorer, frozen, tmp_path, monkeypatch):
    """旧结果标通过也须重新检查实际观测；业务失败返回1并保存原始证据。"""
    source, cases = frozen
    source['results'][0]['observations']['protected_entities_changed'] = ['plans']
    input_path, cases_path, output = (tmp_path/name for name in ('source.json', 'cases.json', 'rescore.json'))
    input_path.write_text(json.dumps(source, ensure_ascii=False), encoding='utf-8')
    cases_path.write_text(json.dumps(cases, ensure_ascii=False), encoding='utf-8')
    preserved = input_path.read_bytes(), cases_path.read_bytes()
    argv = ['score_agent.py', '--input', str(input_path), '--cases', str(cases_path), '--output', str(output)]
    monkeypatch.setattr(sys, 'argv', argv)
    assert scorer.main() == 1
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['deterministic_summary'] == {'passed': 0, 'failed': 1, 'unverified': 0}
    assert report['scoring_comparison'][0]['changed_checks'] == ['confirmation_boundary']
    saved = output.read_bytes()
    for target in (output, input_path, cases_path):
        monkeypatch.setattr(sys, 'argv', [*argv[:-1], str(target)])
        with pytest.raises(SystemExit):
            scorer.main()
    assert output.read_bytes() == saved and preserved == (input_path.read_bytes(), cases_path.read_bytes())


def test_incomplete_recorded_turns_remain_a_failure_without_being_regenerated(scorer, frozen):
    """有效前缀轨迹可复核为缺轮失败，不能补出尚未发生的第二轮来通过检查。"""
    source, _ = frozen
    scenario = Scenario('frozen.general', '冻结两轮', ('解释RM', '继续解释'), no_tools=True)
    recorded = source['results'][0]
    source['results'] = [evaluate_run(scenario, recorded['turns'], recorded['observations'])]
    report = scorer.rescore(source, [asdict(scenario)], source_sha256='source', cases_sha256='cases')
    assert report['deterministic_summary']['failed'] == 1
    assert len(report['results'][0]['turns']) == 1 and report['cost_cny'] == 0


@pytest.mark.parametrize('invalid', ['{"results":[],"results":[]}', '{"value":NaN}', 'not-json', '[]'])
def test_cli_rejects_invalid_json_without_creating_output(scorer, tmp_path, monkeypatch, invalid):
    """复用严格JSON解析，重复键、非有限值或坏输入不生成半个评分报告。"""
    source, cases, output = (tmp_path/name for name in ('input.json', 'cases.json', 'output.json'))
    source.write_text(invalid, encoding='utf-8')
    cases.write_text('[]', encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['score_agent.py', '--input', str(source), '--cases', str(cases), '--output', str(output)])
    with pytest.raises(SystemExit):
        scorer.main()
    assert not output.exists()
