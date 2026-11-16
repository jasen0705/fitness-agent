"""当前预设、历史实际与下一次目标必须各有来源，不能相互反填。"""
from copy import deepcopy

import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_training_progression import setup_progression

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agent_tools import AgentTools
from fitness_agent.answer_quality import review_context_guidance
from fitness_agent.conversation import Message
from fitness_agent.training_progression import assessment_for_agent
from fitness_agent.training_sheets import clean_setup

app = conversation_app
client = conversation_client


@pytest.mark.parametrize('weights', [(75, 75), (75, 70), (None, None)])
def test_three_weight_sources_survive_real_tool_and_review_projection(client, app, weights):
    """从真实用户修订读回原预设；实际80与下一次82.5不覆盖未知或不等重预设。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db)
    setup = [clean_setup(row) for row in sheet['setup']]
    setup[0]['weight_kg'] = weights[0] if weights[0] == weights[1] else None
    setup[0]['set_targets'] = [{'kind': 'working', 'weight_kg': weight,
        'reps': setup[0]['reps'], 'drop_parent': None} for weight in weights]
    changed = client.put(f"/api/sheets/{sheet['id']}", json={'revision': sheet['revision'],
        'setup': setup, 'order': sheet['order'], 'choices': sheet['choices']})
    assert changed.status_code == 200, changed.text
    before = deepcopy(db.get('sheets', sheet['id']))
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report['status'] == 'ready'
    item = report['items'][0]
    assert tuple(target['weight_kg'] for target in item['current_setup']['set_targets']) == weights
    assert item['current_setup']['weight_kg'] == setup[0]['weight_kg']
    assert set(item['current_setup']) <= {'sets', 'reps', 'weight_kg', 'set_targets'}
    assert {record['weight_kg'] for source in item['sources'] for record in source['records']} == {80}
    assert {target['weight_kg'] for target in item['next_targets']} == {82.5}
    projected = assessment_for_agent(report)
    tools = AgentTools(db, Message(text='核对三类重量', request_id='weight-context-read'), [])
    actual = tools.invoke('get_next_training', {'id': sheet['id']}, 'context-read')
    assert actual['items'][0]['current_setup'] == projected['items'][0]['current_setup'] == item['current_setup']
    evidence = AgentRuntime.evidence([{'id': 'source', 'tool': 'get_next_training', 'arguments': {'id': sheet['id']}, 'result': report}])
    assert evidence[0]['result']['items'][0]['current_setup'] == item['current_setup']
    assert db.get('sheets', sheet['id']) == before and not db.list('proposals')


def test_review_guidance_distinguishes_three_objects_without_case_values():
    """只解释字段语义，不把某组数值或应通过的答案写进评分说明。"""
    guidance = review_context_guidance({'evidence': [{'tool': 'propose_next_training',
        'result': {'kind': 'training_update', 'status': 'pending'}}]})
    assert 'current_setup' in guidance and 'sources.records' in guidance and 'next_targets' in guidance
    assert '未提供的值仍未知' in guidance
    assert '75kg' not in guidance and '82.5' not in guidance


def test_legacy_scalar_setup_does_not_invent_explicit_groups(client, app):
    """旧草稿只有统一预设时，保留空逐组列表，不能冒称用户已明确填写各组。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db)
    setup = [clean_setup(row) for row in sheet['setup']]
    assert setup[0]['set_targets'] == []
    setup[0]['weight_kg'] = 75
    changed = client.put(f"/api/sheets/{sheet['id']}", json={'revision': sheet['revision'],
        'setup': setup, 'order': sheet['order'], 'choices': sheet['choices']})
    assert changed.status_code == 200, changed.text
    result = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    current = result['items'][0]['current_setup']
    assert current['weight_kg'] == 75 and current['set_targets'] == []
    assert all(target['weight_kg'] == 82.5 for target in result['items'][0]['next_targets'])
