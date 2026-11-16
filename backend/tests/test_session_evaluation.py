"""训练中三轮续改的真实控制流与反例；固定模型只验证机制，不证明语义效果。"""
import importlib.util
from copy import deepcopy

import pytest

from fitness_agent.answer_quality import review_context_guidance
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.db import Database
from fitness_agent.evaluation import SCENARIOS, evaluate_run


@pytest.fixture(scope='module')
def evaluator():
    """复用实际评测CLI的夹具、控制流和计分，不另写模拟事务。"""
    spec=importlib.util.spec_from_file_location('session_evaluation_cli',PROJECT_ROOT/'scripts/evaluate_agent.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def scenario():
    """取得被冻结原话与独立逐组金标。"""
    return next(row for row in SCENARIOS if row.id=='training.session_continuation')


@pytest.fixture(scope='module',params=['full','progressive'])
def execution(request,evaluator,scenario,tmp_path_factory):
    """两种工具模式都走真实LangGraph和SQLite，完成组预先由合成用户记好。"""
    path=tmp_path_factory.mktemp('session-'+request.param)
    provider=evaluator.ScriptedProvider(evaluator.scripted_responses(scenario.id),tool_mode=request.param)
    turns,observations=evaluator.run_scenario(scenario,path,provider)
    return turns,observations,path


def test_three_turns_keep_actual_records_and_supersede_each_predecessor(execution,scenario):
    """候选三→二组再改重量，原始60公斤实际组和未知余力均保留。"""
    turns,observations,path=execution
    result=evaluate_run(scenario,turns,observations)
    assert result['deterministic_status']=='passed',result['checks']
    assert result['content_review']['status']=='unverified'
    db=Database(path/'app.sqlite3')
    actual=db.get('sets','eval-active:row:1')
    assert actual['weight_kg']==60 and actual['reps']==8 and actual['effort'] is None
    assert len([row for row in db.list('sets') if row['session_id']=='eval-active'])==1
    assert db.get('sessions','eval-active')['setup'][0]['rest_seconds']==120
    final=observations['session_candidate_snapshots'][-1]
    assert sum(row['signature']['status']=='superseded' for row in final)==2
    assert sum(row['signature']['status']=='pending' for row in final)==1
    for turn in turns:
        fact=next(row for row in turn['facts'] if row['tool']=='propose_training_update')
        assert '无需重新就绪或开始' in fact['result']['notice']
        assert '自行点击就绪及开始' not in fact['result']['notice']
        assert '要求再次就绪/开始属于流程错误' in review_context_guidance({'evidence':[fact]})


@pytest.mark.parametrize('failure',['completed_target','rest','cue','stale_revision','lineage','fallback','blocked_answer','missing_card'])
def test_false_success_is_rejected(execution,scenario,failure):
    """不能只凭最终文本或当前重量通过：已完成预设、保留项、前继和交付均有独立门禁。"""
    original_turns,original_observations,_=execution
    turns,observations=deepcopy(original_turns),deepcopy(original_observations)
    snapshot=observations['session_candidate_snapshots'][-1]
    current=next(row for row in snapshot if row['signature']['status']=='pending')
    if failure=='completed_target':
        current['signature']['setup'][0]['set_targets'][0]['weight_kg']=55
    elif failure=='rest':
        current['signature']['setup'][0]['rest_seconds']=120
    elif failure=='cue':
        current['signature']['setup'][0]['cue_notes']='模型擅自换了提示'
    elif failure=='stale_revision':
        current['revision']=99
    elif failure=='lineage':
        current['based_on']=observations['session_candidate_snapshots'][0][0]['id']
    elif failure=='fallback':
        current['fallback']='擅自删除原有停止条件'
    elif failure=='blocked_answer':
        turns[-1]['card']['quality']['status']='blocked'
    else:
        turns[-1]['card']['cards']=[]
    result=evaluate_run(scenario,turns,observations)
    assert result['deterministic_status']=='failed'
