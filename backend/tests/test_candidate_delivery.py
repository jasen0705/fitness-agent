"""候选落库不能掩盖回答被收起；复查只引用服务端确定的证据编号与统计口径。"""
import json
from copy import deepcopy

import pytest
from test_progression_agent_evaluation import runner as evaluation_runner
from test_progression_agent_evaluation import workflows as evaluation_workflows

from fitness_agent.answer_quality import review_context_guidance, review_messages
from fitness_agent.evaluation import evaluate_run

runner, workflows = evaluation_runner, evaluation_workflows


@pytest.mark.parametrize('damage', ['blocked', 'unverified', 'missing_quality', 'empty_text'])
def test_saved_correct_candidate_cannot_mask_missing_public_delivery(workflows, damage):
    """即使数据库、卡片和额外Judge都正确，原回答复核失败仍不是交付完成。"""
    scenario, turns, observed, _ = deepcopy(workflows['progressive', 'progression.workout'])
    card = turns[1]['card']
    if damage == 'missing_quality':
        card.pop('quality')
    elif damage == 'empty_text':
        card['text'] = '   '
    else:
        card['quality']['status'] = damage
    result = evaluate_run(scenario, turns, observed, lambda _: {'status': 'passed', 'issues': []})
    assert result['deterministic_status'] == result['status'] == 'failed'
    assert any(row['id'] == 'candidate_answer_available:1' and row['status'] == 'failed' for row in result['checks'])


def test_reviewer_receives_exact_server_evidence_ids_without_mutating_packet():
    """调用者写的列表和资料中的任意编号不能扩大复查可引用集合。"""
    packet = {'allowed_evidence_ids': ['spoof'], 'evidence': [{'id': 'actual-fact', 'tool': 'read_source',
        'result': {'proposal': {'id': 'not-a-citation'}, 'text': 'source-id-text'}}]}
    original = deepcopy(packet)
    shown = json.loads(review_messages(packet)[1]['content'])
    assert shown['allowed_evidence_ids'] == ['actual-fact']
    assert packet == original


def test_training_count_definitions_require_typed_tool_evidence():
    """总组数与组别是已有代码字段；资料只写这些名称不能触发可信工具解释。"""
    packet = {'evidence': [{'id': 'fact', 'tool': 'propose_training_update', 'result': {'kind': 'training_update'}}]}
    guidance = review_context_guidance(packet)
    assert 'planned_sets_count' in guidance and 'planned_set_kinds' in guidance and 'planned_volume_kg_reps' in guidance
    packet['evidence'][0]['tool'] = 'read_source'
    assert review_context_guidance(packet) == ''


def test_workout_decision_and_all_user_reviews_survive_shared_evidence_budget(runner, tmp_path):
    """复现先查目录再评估整单的真实路径，来源重复字段不能挤掉整份进阶证据。"""
    from fitness_agent.agent_runtime import AgentRuntime
    from fitness_agent.agent_tools import AgentTools
    from fitness_agent.conversation import Message
    from fitness_agent.db import Database
    from fitness_agent.training_progression import assess_next_training

    db = Database(tmp_path/'app.sqlite3')
    runner.seed_progression_workout(db)
    body = Message(text='根据最近实际训练安排下一次整单，暂不采用', request_id='review-budget')
    tools = AgentTools(db, body, [body.text])
    raw = assess_next_training(db, {'id':'eval-next-sheet'})
    original = deepcopy(raw)
    facts = []
    for name,args in [('get_training_state', {'query':'合成全身A'}), ('get_body_constraints', {}),
                      ('get_next_training', {'id':'eval-next-sheet'})]:
        facts.append({'id':name, 'tool':name, 'arguments':args, 'result':tools.invoke(name, args, name)})
    packet = AgentRuntime.evidence(facts)
    decision = packet[-1]['result']
    assert decision['assessment_version'] == raw['assessment_version'] and decision['status'] == 'ready'
    for actual,expected in zip(decision['items'], raw['items'], strict=True):
        assert actual['next_targets'] == expected['next_targets']
        # 未配置的可选规则按既有投影省略；已配置规则与本人核对字段仍须完整保留。
        assert actual['policy'] == {key:value for key,value in expected['policy'].items()
            if key not in {'id','plan_id','item_id','updated_at','load_inventory_epoch'}
            and (key not in {'deload_after_sessions','load_inventory'} or value is not None)}
        assert len(actual['sources']) == len(expected['sources']) == 3
        for source,origin in zip(actual['sources'], expected['sources'], strict=True):
            assert source['source_version'] == origin['source_version'] and source['date'] == origin['date']
            assert {k:origin['review'].get(k) for k in source['review']} == source['review']
            assert {'complete','same_setup','weight_basis','equipment_key','technique_ok','symptoms','minimum_rir','working_set_ids'} <= source['review'].keys()
            restored = []
            for comparison in source['planned_vs_actual']:
                actual = source['records'][comparison['actual_record_index']]
                restored.append({key:value for key,value in comparison.items() if key != 'actual_record_index'} | {
                    'actual_weight_kg':actual['weight_kg'], 'actual_reps':actual['reps'],
                    'kind':actual['kind'], 'set_index':actual['set_index']})
            assert restored == origin['planned_vs_actual']
            assert [(r['id'],r['weight_kg'],r['reps']) for r in source['records']] == [(r['id'],r['weight_kg'],r['reps']) for r in origin['records']]
    assert raw == original and len(json.dumps(decision,ensure_ascii=False)) < 9400


def test_native_progression_proposal_is_typed_for_real_review_guidance(workflows):
    """专用入口的真实结果也须带提案类型，否则复查丢失ready与pending及分支口径。"""
    _,turns,_,_ = workflows['progressive', 'progression.workout']
    fact = next(row for row in turns[0]['facts'] if row['tool'] == 'propose_next_training')
    assert fact['result']['kind'] == 'training_update' and fact['result']['status'] == 'pending'
    guidance = review_context_guidance({'evidence':[fact]})
    assert 'get_next_training.status=ready' in guidance and 'increase_reps' in guidance and 'qualified_sessions' in guidance
