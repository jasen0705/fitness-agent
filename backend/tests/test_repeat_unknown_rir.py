"""明确重复允许余力未知，但不放宽进阶、原记录核对或当日状态要求。"""
from copy import deepcopy

import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_training_progression import candidate, ready, review, setup_progression

from fitness_agent.training_adjustments import proposal_status

app = conversation_app
client = conversation_client


def unknown_rir(client, db, *, reps=12):
    """通过既有本人核对接口明确保存未知，不从训练重量、次数或RPE估计余力。"""
    sheet, report = setup_progression(client, db, reps=reps)
    source = report['items'][0]['sources'][0]
    assert review(client, sheet, source, minimum_rir=None).status_code == 200
    return sheet


def test_only_explicit_repeat_can_propose_with_unknown_rir(client, app):
    """auto/lighter仍阻断；repeat保留实际重量和既有次数处理，并显式标出未知。"""
    db = app.state.db
    sheet = unknown_rir(client, db)
    before = deepcopy(db.list('sets'))
    for mode in ('auto', 'lighter'):
        result = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': mode}).json()
        assert result['status'] == 'needs_input' and any('RIR' in gap for gap in result['items'][0]['gaps'])
        assert 'next_targets' not in result['items'][0] and 'calculation' not in result['items'][0]
    result = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'repeat'}).json()
    assert result['status'] == 'ready'
    item = result['items'][0]
    assert item['decision'] == 'repeat' and item['qualified_sessions'] == 0
    assert [(target['weight_kg'], target['reps']) for target in item['next_targets']] == [(80, 12), (80, 12)]
    assert item['warnings'] and all('RIR未知' in warning for warning in item['warnings'])
    assert item['sources'][0]['review']['minimum_rir'] is None
    assert item['calculation']['weight_delta_kg'] == 0
    proposed = candidate(client, sheet, result)
    assert proposed.status_code == 200, proposed.text
    row = proposed.json()
    assert row['status'] == 'pending' and all(warning in row['fallback'] for warning in item['warnings'])
    assert db.list('sets') == before and db.get('sheets', sheet['id'])['setup'] == sheet['setup']


@pytest.mark.parametrize('gap', ['symptoms', 'technique', 'incomplete', 'different_setup', 'missing_review', 'current_discomfort', 'body'])
def test_repeat_unknown_rir_keeps_other_eligibility_gates(client, app, gap):
    """放行未知RIR不能放行动作不适、质量不明、漏组、不同设置或缺失原核对。"""
    db = app.state.db
    sheet = unknown_rir(client, db)
    report = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'repeat'}).json()
    source = report['items'][0]['sources'][0]
    if gap == 'current_discomfort':
        state = client.get('/api/training-readiness').json()
        assert client.put('/api/training-readiness', json={'revision': state['revision'], 'status': 'discomfort',
            'context_version': state['current_context_version']}).status_code == 200
    elif gap == 'body':
        from fitness_agent.training_analytics import shanghai_today

        response = client.post('/api/personal-records', json={'request_id': 'repeat-body-constraint',
            'record': {'kind': 'body_status', 'event_date': shanghai_today().isoformat(), 'use_for_planning': True,
                'category': 'current_limitation', 'content': '合成当前肩部不适', 'resolved': False}})
        assert response.status_code == 200, response.text
        ready(client)
    elif gap == 'missing_review':
        with db.transaction() as conn:
            conn.execute("DELETE FROM entities WHERE kind='performance_reviews'")
    else:
        patch = {'symptoms': {'symptoms': 'discomfort'}, 'technique': {'technique_ok': None},
            'incomplete': {'complete': False}, 'different_setup': {'same_setup': False}}[gap]
        assert review(client, sheet, source, minimum_rir=None, **patch).status_code == 200
    blocked = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'repeat'}).json()
    assert blocked['status'] == 'needs_input' and 'next_targets' not in blocked['items'][0]
    assert 'calculation' not in blocked['items'][0] and candidate(client, sheet, blocked).status_code == 422


def test_later_rir_confirmation_expires_old_repeat_candidate(client, app):
    """补充余力也改变核对版本，旧卡不能悄悄移除不确定说明后继续采用。"""
    db = app.state.db
    sheet = unknown_rir(client, db)
    report = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'repeat'}).json()
    proposed = candidate(client, sheet, report).json()
    assert review(client, sheet, report['items'][0]['sources'][0], minimum_rir=2).status_code == 200
    assert proposal_status(db, db.get('proposals', proposed['id'])) == 'expired'
    assert client.post(f"/api/proposals/{proposed['id']}/confirm", json={'revision': proposed['revision']}).status_code == 409


def test_existing_repeat_rep_cap_is_unchanged(client, app):
    """保留原有超过区间上限的处理；不借RIR改动改变次数算法或实际记录。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db, reps=15)
    known = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'repeat'}).json()
    assert review(client, sheet, known['items'][0]['sources'][0], minimum_rir=None).status_code == 200
    unknown = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'repeat'}).json()
    assert unknown['status'] == 'ready'
    assert unknown['items'][0]['next_targets'] == known['items'][0]['next_targets']
    assert [target['reps'] for target in unknown['items'][0]['next_targets']] == [12, 12]
    assert {row['reps'] for row in db.list('sets')} == {15}
