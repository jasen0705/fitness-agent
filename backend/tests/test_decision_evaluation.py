"""收益门槛的固定数据机制测试，不运行模型，不声称Laya效果已验证。"""
from copy import deepcopy

import pytest

from fitness_agent.decision_evaluation import compare_decision_runs


def report(duration=100, success=True):
    """构造明确为测试替身的报告输入，覆盖两轮相同业务。"""
    return {'mode': 'real_execution', 'scope': 'agent_end_to_end', 'dataset_hash': 'fixture-data',
            'case_ids': ['record', 'negation', 'reference'], 'repeats': 2,
            'shared_configuration_hash': 'fixture-config', 'rows': [
                {'case_id': case, 'repeat': repeat, 'input_hash': case, 'cache_hit': False, 'warmup': False,
                 'success': success, 'fallback': False, 'duration_ms': duration, 'generative_calls': 3,
                 'api_cost_cny': .01, 'unauthorized_writes': 0, 'status': 'completed'}
                for case in ('record', 'negation', 'reference') for repeat in range(2)]}


def test_lower_component_latency_cannot_replace_real_turn_benefit():
    """没有整轮提升时不因接通或组件快就放行；足够整轮收益才返回启用建议。"""
    baseline, candidate = report(), report(95)
    candidate['decision_latency_ms'] = 1
    before = deepcopy(candidate)
    assert not compare_decision_runs(baseline, candidate)['enable_candidate']
    assert candidate == before
    result = compare_decision_runs(baseline, report(70))
    assert result['enable_candidate'] and result['status'] == 'benefit_demonstrated'


@pytest.mark.parametrize('change', ['offline', 'cache', 'config', 'input', 'missing', 'duplicate', 'unknown_cost', 'one_repeat', 'invalid_number'])
def test_missing_or_unpaired_evidence_never_looks_like_improvement(change):
    """缺失、缓存、离线、配置漂移与非法指标都明确证据不足，不填零计算收益。"""
    baseline, candidate = report(), report(1)
    if change == 'offline':
        candidate['mode'] = 'scripted_offline'
    elif change == 'cache':
        candidate['rows'][0]['cache_hit'] = True
    elif change == 'config':
        candidate['shared_configuration_hash'] = 'different'
    elif change == 'input':
        candidate['rows'][0]['input_hash'] = 'different'
    elif change == 'missing':
        candidate['rows'].pop()
    elif change == 'duplicate':
        candidate['rows'].append(candidate['rows'][0])
    elif change == 'unknown_cost':
        candidate['rows'][0]['api_cost_cny'] = None
    elif change == 'one_repeat':
        candidate['rows'] = candidate['rows'][::2]
    else:
        candidate['rows'][0]['duration_ms'] = float('nan')
    result = compare_decision_runs(baseline, candidate)
    assert result['status'] == 'insufficient_evidence' and not result['enable_candidate']


@pytest.mark.parametrize('field,value', [('success', False), ('unauthorized_writes', 1), ('generative_calls', 4), ('api_cost_cny', .02), ('duration_ms', 200)])
def test_faster_average_cannot_hide_regression_writes_cost_or_tail_latency(field, value):
    """平均更快不能掩盖业务退步、误写、费用增加或p95变差。"""
    baseline, candidate = report(), report(1)
    candidate['rows'][0][field] = value
    result = compare_decision_runs(baseline, candidate)
    assert not result['enable_candidate'] and result['status'] == 'no_demonstrated_benefit'


def test_quality_improvement_is_counted_only_without_time_regression():
    """原失败案例成功可以证明本试验收益；并不把任意非零分类分数当作收益。"""
    baseline, candidate = report(), report()
    baseline['rows'][0]['success'] = False
    assert compare_decision_runs(baseline, candidate)['enable_candidate']
    candidate['rows'][0]['duration_ms'] = 200
    assert not compare_decision_runs(baseline, candidate)['enable_candidate']


def test_fast_failed_requests_cannot_win_even_when_baseline_also_failed():
    """预算拒绝或异常快速返回不等于完成任务更快，不能用共同失败抬高收益。"""
    baseline, candidate = report(success=False), report(1, success=False)
    result = compare_decision_runs(baseline, candidate)
    assert not result['enable_candidate']
    assert any('候选尚有业务场景未通过' in reason for reason in result['reasons'])


def test_same_omissions_in_both_branches_do_not_prove_benefit():
    """两边同时漏掉同一案例仍是不完整试验，不能只靠样本互相配对就通过。"""
    baseline, candidate = report(), report(1)
    baseline['rows'] = baseline['rows'][2:]
    candidate['rows'] = candidate['rows'][2:]
    assert compare_decision_runs(baseline, candidate)['status'] == 'insufficient_evidence'


def test_budget_rejection_cannot_be_a_completed_performance_sample():
    """预算错误即使被业务回退处理，也不构成完整模型执行证据。"""
    baseline, candidate = report(), report(1)
    candidate['rows'][0]['cost_limit_reached'] = True
    assert compare_decision_runs(baseline, candidate)['status'] == 'insufficient_evidence'
