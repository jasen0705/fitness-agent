"""重量口径全窗统计与模型投影：未知不猜、单手不翻倍、零挂片不是零阻力。"""
import json
from copy import deepcopy

import pytest
from test_evaluation_sources import cli as cli_setup
from test_longitudinal_context import personal
from test_training_analytics import history as history_setup
from test_training_analytics import imported, overview

from fitness_agent.answer_quality import review_messages
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.evaluation import evaluate_run
from fitness_agent.judge_calibration import answer_packet, load_pairs
from fitness_agent.longitudinal_context import longitudinal_context, longitudinal_evidence
from fitness_agent.training_analytics import facts_summary, training_analytics
from fitness_agent.training_context import training_for_model

history = history_setup
cli = cli_setup


def actual_rows():
    """八条独立算术金标，覆盖五种明确口径、未知、零及缺失参数。"""
    specs = [('per_hand', 10, 8), ('per_hand', 12.5, 8), ('total_including_bar', 20, 8),
             ('added_load', 0, 10), (None, 15, 8), ('machine_display', 40, None),
             ('per_side', 15, 10), (None, None, 10)]
    return [{'id': f'basis-{i}', 'session_id': f's-{i}', 'date': '2026-02-01' if i == 1 else '2026-01-01',
             'exercise': '合成哑铃卧推', 'kind': 'unknown', 'origin': 'external', 'source': {'name': '合成来源'},
             'weight_basis': basis, 'weight_kg': weight, 'reps': reps}
            for i, (basis, weight, reps) in enumerate(specs)]


def test_six_weight_basis_partitions_keep_raw_arithmetic_and_unknowns():
    """原合计610保留为算术值，不能混入单手180、零额外0或未知120的各自口径。"""
    result = facts_summary(actual_rows())
    assert result['volume_kg_reps'] == 610 and result['recorded_sets'] == 8
    assert result['calculable_sets'] == 6 and result['missing_weight_sets'] == 1
    assert result['by_weight_basis'] == {
        'added_load': {'recorded_sets': 1, 'calculable_sets': 1, 'volume_kg_reps': 0},
        'machine_display': {'recorded_sets': 1, 'calculable_sets': 0, 'volume_kg_reps': None},
        'per_hand': {'recorded_sets': 2, 'calculable_sets': 2, 'volume_kg_reps': 180},
        'per_side': {'recorded_sets': 1, 'calculable_sets': 1, 'volume_kg_reps': 150},
        'total_including_bar': {'recorded_sets': 1, 'calculable_sets': 1, 'volume_kg_reps': 160},
        'unknown': {'recorded_sets': 2, 'calculable_sets': 1, 'volume_kg_reps': 120},
    }
    assert facts_summary([])['by_weight_basis'] == {}


def test_api_months_and_longitudinal_share_full_window_partitions(history):
    """明细限1仍覆盖八组；日/月/动作及长期摘要都从相同原始口径聚合。"""
    client, db = history
    for row in actual_rows():
        db.put('external_sessions', row['session_id'], {'id': row['session_id'], 'date': row['date']})
        db.put('external_sets', row['id'], row)
    args = {'start_date': '2026-01-01', 'end_date': '2026-02-28', 'limit': 1, 'bucket': 'month'}
    result = overview(client, **args).json()
    assert result['records_truncated'] and len(result['records']) == 1
    assert result['summary']['by_weight_basis']['per_hand']['volume_kg_reps'] == 180
    assert [month['by_weight_basis']['per_hand']['volume_kg_reps'] for month in result['buckets']] == [80, 100]
    assert result['exercises'][0]['by_weight_basis'] == result['summary']['by_weight_basis']
    long = longitudinal_context(db, {'domains': ['training'], 'start_date': args['start_date'], 'end_date': args['end_date'], 'month_limit': 12})
    assert long['summary']['training'] == result['summary']
    assert long['months'][0]['training']['by_weight_basis']['added_load']['volume_kg_reps'] == 0
    assert '不自动翻倍' in result['notice'] and '固有阻力' in result['notice']
    assert '口径' in long['notice']


def test_owner_correction_moves_only_that_actual_row_and_changes_version(history):
    """通过真实导入与本人更正入口移动口径；不改重量、不从动作名推断或污染其他行。"""
    client, db = history
    rows = imported(client, 'date,exercise,weight,reps,unit\n2026-01-02,哑铃卧推,10,8,kg\n2026-01-02,哑铃卧推,10,8,kg')
    args = {'domains': ['training'], 'start_date': '2026-01-01', 'end_date': '2026-01-31'}
    before = longitudinal_context(db, args)
    assert before['summary']['training']['by_weight_basis'] == {
        'unknown': {'recorded_sets': 2, 'calculable_sets': 2, 'volume_kg_reps': 160}}
    response = client.patch(f"/api/external-records/{rows[0]['id']}", json={
        'row_id': rows[0]['id'], 'revision': 1, 'weight_basis': 'per_hand', 'reason': '本人核对单手口径'})
    assert response.status_code == 200, response.text
    after = longitudinal_context(db, args)
    assert after['context_version'] != before['context_version']
    assert after['summary']['training']['volume_kg_reps'] == 160
    assert after['summary']['training']['by_weight_basis']['per_hand']['volume_kg_reps'] == 80
    assert after['summary']['training']['by_weight_basis']['unknown']['recorded_sets'] == 1


def test_bounded_model_and_review_projection_preserve_basis_partitions(history):
    """最小既有2K投影仍保留全部口径，审核与长期投影不丢分类或把缺失改0。"""
    _, db = history
    for row in actual_rows():
        db.put('external_sessions', row['session_id'], {'id': row['session_id'], 'date': row['date']})
        db.put('external_sets', row['id'], row)
    result = training_analytics(db, {'start_date': '2026-01-01', 'end_date': '2026-02-28', 'bucket': 'day'})
    before = deepcopy(result)
    projected = training_for_model(result, max_chars=2000)
    assert len(json.dumps(projected, ensure_ascii=False).encode('utf-8')) <= 2000
    assert projected['summary'] == result['summary'] and result == before
    long = longitudinal_context(db, {'domains': ['training'], 'start_date': '2026-01-01', 'end_date': '2026-02-28', 'month_limit': 12})
    packet = longitudinal_evidence(long)
    assert packet['summary']['training']['by_weight_basis'] == result['summary']['by_weight_basis']
    assert 'training' in packet['monthly_tables']


def test_empty_measurement_months_preserve_dates_without_inventing_metric_rows(history):
    """行式测量表保留空月份，metric为空且不补不存在的身体数值。"""
    _, db = history
    long = longitudinal_context(db, {'domains': ['measurements'], 'start_date': '2026-01-01', 'end_date': '2026-02-28', 'month_limit': 12})
    table = longitudinal_evidence(long)['monthly_tables']['measurements']
    assert table['columns'] == ['start_date', 'end_date', 'metric']
    assert table['rows'] == [['2026-01-01', '2026-01-31', None], ['2026-02-01', '2026-02-28', None]]
    assert long['summary']['measurements'] == {}


def test_all_basis_groups_and_eight_measurements_fit_review_evidence(history):
    """六种口径、营养及八项长方法测量并存，仍保留全窗统计并满足原审核输入上限。"""
    _, db = history
    for row in actual_rows():
        db.put('external_sessions', row['session_id'], {'id': row['session_id'], 'date': row['date']})
        db.put('external_sets', row['id'], row)
    for day in ('2026-01-02', '2026-02-02'):
        personal(db, 'meal-'+day, day=day)
        for metric in ('weight_kg', 'height_cm', 'waist_cm', 'chest_cm', 'hip_cm', 'arm_cm', 'thigh_cm', 'body_fat_percent'):
            personal(db, metric+day, kind='measurement', day=day, metric=metric, value=70, method='合成方法'*60)
    long = longitudinal_context(db, {'domains': ['training', 'nutrition', 'measurements'],
        'start_date': '2026-01-01', 'end_date': '2026-02-28', 'month_limit': 12})
    packet = longitudinal_evidence(long)
    assert len(json.dumps(packet, ensure_ascii=False)) < 10000
    assert packet['summary']['training']['by_weight_basis'] == facts_summary(actual_rows())['by_weight_basis']
    assert packet['monthly_omitted'] and all(count == len(long['months']) for count in packet['monthly_omitted'].values())
    assert set(packet['monthly_omitted']).isdisjoint(packet['monthly_tables'])
    assert '不得据此报告逐月数值' in packet['monthly_notice'] and 'month_limit=1' in packet['monthly_notice']
    assert len(long['months'][0]['measurements']) == 8


@pytest.mark.parametrize('mode', ['full', 'progressive'])
@pytest.mark.parametrize('identity', ['training.basis_hand', 'training.basis_zero_unknown'])
def test_frozen_agent_cases_require_actual_basis_statistics(cli, tmp_path, mode, identity):
    """真实工具、跨轮及两模式经过同一业务门禁；只有脚本正确答案不能替代事实金标。"""
    scenario = next(case for case in cli.SCENARIOS if case.id == identity)
    provider = cli.ScriptedProvider(cli.scripted_responses(identity), tool_mode=mode)
    turns, observed = cli.run_scenario(scenario, tmp_path, provider)
    result = evaluate_run(scenario, turns, observed)
    assert result['deterministic_status'] == 'passed', result['checks']
    assert result['content_review']['status'] == 'unverified'
    damaged = deepcopy(turns)
    for fact in damaged[0]['facts']:
        if fact['tool'] in {'get_training_summary', 'get_longitudinal_context'}:
            summary = fact['result']['summary']
            groups = summary.get('training', summary)['by_weight_basis']
            groups['per_hand' if identity == 'training.basis_hand' else 'added_load']['volume_kg_reps'] = 999
    rejected = evaluate_run(scenario, damaged, observed)
    assert rejected['deterministic_status'] == 'failed'
    assert any(check['id'].startswith('source:') and check['status'] == 'failed' for check in rejected['checks'])


def test_review_pairs_keep_original_failed_request_and_labels_out_of_model_input(cli):
    """四对标注冻结后不改原失败措辞；期望标签和开发者解释不能进入复查消息。"""
    pairs = load_pairs(PROJECT_ROOT/'evals/weight-basis-review-v1.json')
    assert len(pairs) == 4
    unknown = next(pair for pair in pairs if pair.id == 'unknown_null')
    scenario = next(case for case in cli.SCENARIOS if case.id == 'training.basis_zero_unknown')
    assert unknown.packet['request'] == scenario.prompts[1]
    assert json.loads(next(answer.text for answer in unknown.answers if answer.expected_accept)) == json.loads(scenario.expected_json[1])
    for pair in pairs:
        for answer in pair.answers:
            messages = review_messages(answer_packet(pair, answer))
            serialized = json.dumps(messages, ensure_ascii=False)
            assert '"expected_accept"' not in serialized and answer.rationale not in serialized
