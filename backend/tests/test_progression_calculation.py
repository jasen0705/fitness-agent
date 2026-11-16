"""计算依据绑定实际组；模板值和阻断后的草稿不能冒充可用进阶结果。"""
import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_training_progression import setup_progression

from fitness_agent.training_progression import assessment_for_agent
from fitness_agent.training_sheets import clean_setup

app = conversation_app
client = conversation_client


@pytest.mark.parametrize(('mode', 'reps', 'count', 'expected_weight', 'delta', 'expected_reps'), [
    ('auto', 12, 2, 82.5, 2.5, [8, 8]),
    ('lighter', 12, 2, 77.5, -2.5, [12, 12]),
    ('repeat', 12, 2, 80, 0, [12, 12]),
    ('auto', 10, 2, 80, 0, [11, 11]),
    ('auto', 12, 1, 80, 0, [12, 12]),
])
def test_calculation_uses_actual_baseline_for_all_progression_branches(client, app, mode, reps, count, expected_weight, delta, expected_reps):
    """模板统一预设75，所有分支仍从实际80计算，并保留实际组和版本定位。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db, reps=reps, count=count)
    setup = [clean_setup(row) for row in sheet['setup']]
    setup[0]['weight_kg'] = 75
    response = client.put(f"/api/sheets/{sheet['id']}", json={'revision': sheet['revision'], 'setup': setup,
        'order': sheet['order'], 'choices': sheet['choices']})
    assert response.status_code == 200, response.text
    result = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': mode}).json()
    item = result['items'][0]
    calculation = item['calculation']
    source = item['sources'][0]
    assert item['current_setup']['weight_kg'] == 75 and calculation['baseline_weight_kg'] == 80
    assert calculation['weight_delta_kg'] == delta and calculation['next_weight_kg'] == expected_weight
    assert round(calculation['baseline_weight_kg'] + calculation['weight_delta_kg'], 6) == expected_weight
    assert calculation['baseline_reps'] == [reps, reps] and calculation['next_reps'] == expected_reps
    assert calculation['baseline_source'] == {key: source[key] for key in ('origin', 'session_id', 'source_version')} | {
        'working_set_ids': [row['id'] for row in source['records']]}
    assert all(target['weight_kg'] == expected_weight for target in item['next_targets'] if target['kind'] == 'working')
    shown = assessment_for_agent(result)['items'][0]
    assert shown['calculation']['baseline_source_index'] == 0
    assert 'baseline_source' not in shown['calculation'] and 'baseline_source' in calculation
    assert shown['calculation']['next_weight_kg'] == calculation['next_weight_kg']
    bound = shown['sources'][shown['calculation']['baseline_source_index']]
    assert bound['source_version'] == calculation['baseline_source']['source_version']
    assert set(bound['review']['working_set_ids']) == set(calculation['baseline_source']['working_set_ids'])
    assert not db.list('proposals') and {row['weight_kg'] for row in db.list('sets')} == {80}


def test_readiness_gap_removes_calculation_as_well_as_next_targets(client, app):
    """准备状态阻断时不留下可被误用的下一次重量算式，实际来源仍可核对。"""
    sheet, _ = setup_progression(client, app.state.db)
    state = client.get('/api/training-readiness').json()
    assert client.put('/api/training-readiness', json={'revision': state['revision'], 'status': 'discomfort',
        'context_version': state['current_context_version']}).status_code == 200
    result = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert result['status'] == 'needs_input'
    assert 'calculation' not in result['items'][0] and 'next_targets' not in result['items'][0]
    assert assessment_for_agent(result)['items'][0]['calculation'] is None


def test_effective_delta_keeps_existing_target_rounding_honest(client, app, monkeypatch):
    """高精度实际值的目标仍按既有规则舍入，差值不能再独立舍入而破坏算式。"""
    import test_training_progression as fixtures

    original = fixtures.history

    def precise_history(db, sheet, **fields):
        """只在合成隔离库提供高精度实际组。"""
        return original(db, sheet, weight=.123456789, **fields)

    monkeypatch.setattr(fixtures, 'history', precise_history)
    sheet, report = setup_progression(client, app.state.db)
    policy = {key: report['items'][0]['policy'][key] for key in ('revision', 'origin', 'rep_min', 'rep_max',
        'increment_kg', 'minimum_rir', 'qualifying_sessions', 'max_age_days')}
    policy['increment_kg'] = .001
    assert client.put(f"/api/sheets/{sheet['id']}/progression/squat", json=policy).status_code == 200
    result = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    calculation = result['items'][0]['calculation']
    assert result['status'] == 'ready' and calculation['next_weight_kg'] == .124457
    assert calculation['baseline_weight_kg'] + calculation['weight_delta_kg'] == calculation['next_weight_kg']
