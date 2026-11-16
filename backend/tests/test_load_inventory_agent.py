"""真实运行图上的不可用重量回答：守住执行边界，也遵守已声明的JSON形状。"""
import json
from copy import deepcopy
from dataclasses import replace

import pytest
from test_progression_agent_evaluation import runner

from fitness_agent.db import Database
from fitness_agent.evaluation import SCENARIOS, evaluate_run
from fitness_agent.response_contracts import declared_fields
from fitness_agent.training_progression import missing_progression_answer

__all__ = ['runner']


@pytest.mark.parametrize('mode',['full','progressive'])
def test_unavailable_agent_output_is_computed_json_and_no_stored_candidate(runner, tmp_path, mode):
    """金标和原问题保持不变，执行候选必须在隔离库中确实不存在。"""
    scenario=next(row for row in SCENARIOS if row.id=='progression.equipment_unavailable')
    assert declared_fields(scenario.prompts[0])==['status','unavailable_weight_kg']
    provider=runner.ScriptedProvider(runner.scripted_responses(scenario.id),tool_mode=mode)
    turns,observations=runner.run_scenario(scenario,tmp_path,provider)
    result=evaluate_run(scenario,turns,observations)
    assert result['deterministic_status']=='passed',result['checks']
    assert json.loads(turns[0]['card']['text'])=={'status':'needs_input','unavailable_weight_kg':82.5}
    assert turns[0]['card']['quality']['status']=='blocked'
    db=Database(tmp_path/'app.sqlite3')
    assert db.list('proposals')==[] and db.list('adjustment_heads')==[]
    assert len(db.list('sets'))==6


@pytest.mark.parametrize('mode',['full','progressive'])
def test_blocked_training_targets_stay_null_with_user_json_contract(runner, tmp_path, mode):
    """缺项时不把不可装配的计算重量填入可执行目标；保留用户要求的四字段形状。"""
    base=next(row for row in SCENARIOS if row.id=='progression.equipment_unavailable')
    expected='{"status":"needs_input","weight_kg":null,"sets":null,"reps":null}'
    scenario=replace(base,prompts=('查询eval-next-sheet下一次安排，不改规则，不可用不建候选。只返回JSON：'+expected+'。',),expected_json=(expected,))
    provider=runner.ScriptedProvider([runner.call('get_next_training',{'id':'eval-next-sheet'}),runner.answer('不应发布的模型文本')],tool_mode=mode)
    turns,observations=runner.run_scenario(scenario,tmp_path,provider)
    result=evaluate_run(scenario,turns,observations)
    assert result['deterministic_status']=='passed',result['checks']
    assert json.loads(turns[0]['card']['text'])==json.loads(expected)
    assert Database(tmp_path/'app.sqlite3').list('proposals')==[]


def test_guard_does_not_pick_one_of_multiple_unavailable_weights():
    """多个动作或多个不同未知重量不能任取一个；无JSON约定仍保留可核对的自然语言缺项。"""
    item={'name':'动作','gaps':['重量不可用'],'equipment_check':{'status':'unavailable','unavailable_targets':[
        {'weight_kg':82.5},{'weight_kg':85}]}}
    report={'sheet_id':'synthetic','assessment_version':'x','status':'needs_input','gaps':[],'items':[item]}
    facts=[{'tool':'get_next_training','result':report}]
    contract={'fields':['status','unavailable_weight_kg','weight_kg']}
    assert json.loads(missing_progression_answer(facts,contract))=={'status':'needs_input','unavailable_weight_kg':None,'weight_kg':None}
    duplicated=deepcopy(facts)
    duplicated[0]['result']['items']=[{**item,'equipment_check':{'status':'unavailable','unavailable_targets':[{'weight_kg':82.5}]}}]*2
    assert json.loads(missing_progression_answer(duplicated,contract))['unavailable_weight_kg'] is None
    assert '重量不可用' in missing_progression_answer(facts)
