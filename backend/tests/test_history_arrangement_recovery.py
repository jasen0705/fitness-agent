"""重放本次保存故障的通用输入形状：未知口径、动作重排与预算失败，不连接模型网络。"""
import json
from copy import deepcopy
from uuid import uuid4

import pytest
from test_agents import ScriptedProvider, call, run
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agents import FitnessAgent
from fitness_agent.conversation import Message
from fitness_agent.handoff_context import HandoffSelection, select_handoff
from fitness_agent.personal_training import PersonalTrainingContext, context_for_model
from fitness_agent.training_analytics import shanghai_today

app = conversation_app
client = conversation_client


@pytest.mark.parametrize('reverse_query', [False, True])
def test_unknown_weight_basis_and_reordered_exercises_save_once(client, app, reverse_query):
    """真实工具一次保存两个原值，查询重排不触发补读，采用仅创建未就绪草稿。"""
    names = ['合成动作甲', '合成动作乙']
    today = shanghai_today().isoformat()
    db = app.state.db
    db.put('external_sessions', 'prior', {'id': 'prior', 'date': today, 'source': {'id': 'source', 'name': '合成'}})
    for index, (name, weight) in enumerate(zip(names, [0, 20], strict=True)):
        db.put('external_sets', name, {'id': name, 'session_id': 'prior', 'date': today, 'exercise': name,
            'weight': weight, 'weight_kg': weight, 'unit': 'kg', 'reps': 8, 'row_index': index,
            'weight_basis': None, 'source': {'id': 'source', 'name': '合成'}})
    query_names = list(reversed(names)) if reverse_query else names
    plan_names = list(reversed(query_names))

    def submit(messages, tools):
        """沿用实际读取的版本，但用不同展示顺序提交原值与未知口径。"""
        context = json.loads(messages[-1]['content'])
        return call('propose_personal_training', {
            'plan': {'title': '按记录保存', 'items': [{'name': name, 'sets': 1, 'reps': 8,
                'weight_kg': 0 if name == names[0] else 20, 'weight_basis': None} for name in plan_names]},
            'start_date': context['query']['start_date'], 'end_date': context['query']['end_date'],
            'context_version': context['context_version'], 'source_quote': body.text,
            'reason': '按原记录保存', 'fallback': '执行前填写尚未记录的参数',
        })

    provider = ScriptedProvider([
        call('delegate', {'agent': 'training', 'operation': 'personal_training', 'task': '保存上次实际内容'}),
        call('get_personal_training_context', {'exercises': [{'name': name} for name in query_names],
            'start_date': today, 'end_date': today}), submit,
        {'role': 'assistant', 'content': '候选已保存，口径仍为未知。'},
        {'role': 'assistant', 'content': '已生成候选。'},
    ])
    provider.settings.chat_coach_backend = 'gymcoach'
    body = Message(text='按照上次记录保存一份训练安排', request_id=str(uuid4()))
    card = FitnessAgent(provider, db, body, lambda *args: None).run()
    assert card['agent_usage']['model_calls'] == 5
    assert not [row for row in card['trace'] if row.get('success') is False]
    assert len(db.list('personal_training_proposals')) == 1
    candidate = card['cards'][0]['personal_training']
    assert [row['name'] for row in candidate['plan']['items']] == plan_names
    assert all(row['weight_basis'] is None for row in candidate['plan']['items'])
    adopted = client.post(f"/api/personal-training/proposals/{candidate['id']}/adopt")
    assert adopted.status_code == 200, adopted.text
    saved = adopted.json()
    sheet = db.get('sheets', saved['sheet_id'])
    assert sheet['status'] == 'draft'
    assert [row['weight_kg'] for row in sheet['setup']] == [0 if name == names[0] else 20 for name in plan_names]
    assert all(row['rest_seconds'] is None for row in sheet['setup'])
    assert len(db.list('external_sets')) == 2 and not db.list('sessions')


def test_query_identity_is_a_set_but_does_not_rewrite_plan_order():
    """动作查询的顺序及重复不改变匹配身份，展示顺序不进入查询身份。"""
    left = PersonalTrainingContext(exercises=[{'name': '甲'}, {'name': '乙'}, {'name': '甲'}])
    right = PersonalTrainingContext(exercises=[{'name': '乙'}, {'name': '甲'}])
    assert left.model_dump() == right.model_dump()


def test_model_projection_retains_values_and_handoff_omits_repeated_details():
    """权威原值不变；模型投影去重复展示字段，交接概览明确省略详情。"""
    source = {'context_version': 'a' * 64, 'query': {'exercises': [{'name': '甲'}]},
              'history': [{'recorded_sets': 2, 'recent_actuals': [
                  {'id': 'zero', 'weight_kg': 0, 'weight_basis': None, 'source_name': '重复标题' * 1000},
                  {'id': 'missing', 'weight_kg': None, 'source_name': '重复标题' * 1000}]}]}
    before = deepcopy(source)
    compact = context_for_model(source)
    assert source == before and compact['context_version'] == source['context_version']
    assert [row['weight_kg'] for row in compact['history'][0]['recent_actuals']] == [0, None]
    assert len(json.dumps(compact)) < len(json.dumps(source)) / 10
    state = {'coachContext': {'recentProgress': {'summary': {'recorded_sets': 2}, 'records': source['history']}}}
    shared = select_handoff(HandoffSelection(state_keys=['coachContext']), state, [], [])['current_state']
    assert 'records' in state['coachContext']['recentProgress']
    assert 'records' not in shared['coachContext']['recentProgress']
    assert shared['coachContext']['recentProgress']['summary']['recorded_sets'] == 2


def test_context_failure_does_not_claim_nonexistent_candidates(app, monkeypatch):
    """上下文失败是未完成状态；没有卡片时不谎称已经保存候选。"""
    monkeypatch.setattr(AgentRuntime, 'context_allowed', lambda *args, **kwargs: False)
    card, _, _ = run(app.state.db, ScriptedProvider([]), text='请保存上次训练')
    assert card['response_incomplete'] and card['quality']['status'] == 'blocked'
    assert card['cards'] == [] and '已有候选保留' not in card['text']
    assert not app.state.db.list('personal_training_proposals')
