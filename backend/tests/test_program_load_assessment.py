"""周期准备与负荷评估同次返回：结果等价、少一次往返、恢复和原始事实边界。"""
import json
import runpy
from copy import deepcopy

import pytest
from fastapi import HTTPException
from test_agents import ScriptedProvider, call
from test_training_program_agents import body
from test_training_programs import adopted
from test_training_programs import calendar_fixture as base_calendar
from test_training_programs import setup as program_setup

from fitness_agent.agent_tools import AgentTools
from fitness_agent.agents import FitnessAgent
from fitness_agent.answer_quality import review_cards, review_context_guidance
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import project_turn
from fitness_agent.training_programs import prepare_program_training
from fitness_agent.training_progression import assess_next_training, create_next_training

setup = program_setup
calendar_fixture = base_calendar


@pytest.fixture
def program(setup):
    """仅合成库沿用正式已核对进阶夹具，通过本人接口采用两周周期。"""
    app, _, _ = setup
    runpy.run_path(str(PROJECT_ROOT/'scripts/evaluate_agent.py'))['seed_progression'](app.state.db)
    return adopted(setup, cycle=[{'id':'eval-next-sheet'}, None])


def propose_from_observation(messages, tools):
    """从实际工具消息取得版本和目标编号，不把固定金标伪装成读取结果。"""
    for message in reversed(messages):
        if message['role'] == 'tool':
            result = json.loads(message['content'])
            assessment = result.get('load_assessment', result)
            if 'assessment_version' in assessment:
                return call('propose_next_training', {'id':assessment['sheet_id'],'mode':assessment['mode'],
                    'revision':assessment['sheet_revision'],'assessment_version':assessment['assessment_version']})
    raise AssertionError('未收到真实负荷评估')


@pytest.mark.parametrize('mode,weight', [('auto',82.5),('repeat',80),('lighter',77.5)])
def test_preparation_and_direct_assessment_are_identical_and_requery_actuals(setup, program, mode, weight):
    """复用相同算法与快照；再次准备复用草稿，但更正实际组后评估必须刷新。"""
    app, _, _ = setup
    db = app.state.db
    current = db.get('training_programs',program['id'])
    current['config']['modes'][0] = mode
    db.put('training_programs',program['id'],current)
    request = body(text='准备今天并评估负荷')
    original = deepcopy(db.get('sheets','eval-next-sheet'))
    result = prepare_program_training(db, {'id':program['id'],'assess_load':True},request)
    sheet = result['sheet']
    assessment = result['load_assessment']
    assert assessment == assess_next_training(db,{'id':sheet['id'],'mode':mode},request)
    assert assessment['status'] == 'ready' and assessment['items'][0]['next_targets'][0]['weight_kg'] == weight
    assert sheet['status'] == 'draft' and sheet['setup'][0]['weight_kg'] == 75
    again = prepare_program_training(db, {'id':program['id'],'assess_load':True},request)
    assert again['sheet']['id'] == sheet['id'] and again['load_assessment'] == assessment
    actual = assessment['items'][0]['sources'][0]['records'][0]
    db.update('sets',actual['id'],weight_kg=81)
    changed = prepare_program_training(db, {'id':program['id'],'assess_load':True},request)
    assert changed['sheet']['id'] == sheet['id']
    assert changed['load_assessment']['assessment_version'] != assessment['assessment_version']
    assert changed['load_assessment']['status'] == 'needs_input'
    assert all('next_targets' not in item for item in changed['load_assessment']['items'])
    assert db.get('sheets','eval-next-sheet') == original
    assert len(db.list('training_program_instances')) == 1 and not db.list('proposals')


def test_default_draft_only_is_unchanged_and_api_flag_is_strict(setup, program):
    """仅草稿不查询或创建评估；本人API允许显式评估，非布尔参数和越权字段拒绝。"""
    app, client, _ = setup
    path = f'/api/training-programs/{program["id"]}/prepare'
    original = client.post(path,json={})
    assert original.status_code == 200 and 'load_assessment' not in original.json()
    for bad in ['true',1,None]:
        assert client.post(path,json={'assess_load':bad}).status_code == 422
    assert client.post(path,json={'assess_load':True,'mode':'lighter'}).status_code == 422
    checked = client.post(path,json={'assess_load':True})
    assert checked.status_code == 200 and checked.json()['load_assessment']['status'] == 'ready'
    assert checked.json()['sheet']['id'] == original.json()['sheet']['id']
    assert not app.state.db.list('proposals')


@pytest.mark.parametrize('tool_mode',['full','progressive'])
def test_fused_agent_keeps_candidate_but_removes_one_business_round_trip(setup, program, tool_mode):
    """同金标82.5kg候选仅需三次业务工具；脚本次数不冒充真实模型提速。"""
    app, _, _ = setup
    db = app.state.db
    before = deepcopy(db.list('sets')),deepcopy(db.get('sheets','eval-next-sheet'))
    request = body('fused-program-'+tool_mode,'按周期准备今天，并按已存规则和核对过的实际记录生成负荷候选，不采用或开始')
    provider = ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('get_training_program',{'id':program['id']}),
        call('prepare_program_training',{'id':program['id'],'assess_load':True}),propose_from_observation,
        {'role':'assistant','content':'82.5kg待确认，尚未采用或开始。'},
        {'role':'assistant','content':'请核对82.5kg候选，尚未采用或开始。'}])
    provider.settings.chat_tool_mode = tool_mode
    runner = FitnessAgent(provider,db,request,lambda *_:None)
    card = runner.run()
    update = next(c['proposal'] for c in card['cards'] if c.get('proposal',{}).get('kind')=='training_update')
    assert update['status']=='pending' and update['after']['setup'][0]['weight_kg']==82.5
    assert card['agent_usage']=={'model_calls':6,'tool_calls':3,'delegations':1}
    assert not any(fact['tool']=='get_next_training' for fact in runner.facts)
    assert any(fact['tool']=='prepare_program_training' and fact['result']['load_assessment']['status']=='ready' for fact in runner.facts)
    assert before==(db.list('sets'),db.get('sheets','eval-next-sheet'))
    assert db.get('sheets',update['target_id'])['status']=='draft'


@pytest.mark.parametrize('change',['none','actual','readiness','policy'])
def test_resume_rechecks_fused_assessment_before_another_model_call(setup, program, change):
    """写草稿后中断可续接；实际、规则或当日状态变化时零新增模型调用地拒绝旧评估。"""
    app, _, _ = setup
    db = app.state.db
    request = body('fused-resume-'+change,'按周期准备今天并按已核对记录生成下一次待确认候选')
    def crash(messages,tools):
        """在真实准备和评估后中断生成，保留LangGraph检查点。"""
        raise RuntimeError('synthetic interrupted')
    provider = ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('prepare_program_training',{'id':program['id'],'assess_load':True}),crash])
    with pytest.raises(RuntimeError,match='synthetic interrupted'):
        FitnessAgent(provider,db,request,lambda *_:None).run()
    if change=='actual':
        record = db.list('sets')[0]
        db.update('sets',record['id'],weight_kg=81)
    elif change=='readiness':
        from fitness_agent.training_progression import current_readiness

        row = current_readiness(db)
        db.update('training_readiness',row['id'],status='unknown',revision=row['revision']+1)
    elif change=='policy':
        row = db.list('progression_policies')[0]
        db.update('progression_policies',row['id'],increment_kg=3)
    resumed = ScriptedProvider([propose_from_observation,{'role':'assistant','content':'待确认，尚未采用或开始。'},
        {'role':'assistant','content':'当前轮负荷候选待确认，尚未采用或开始。'}])
    if change=='none':
        card = FitnessAgent(resumed,db,request,lambda *_:None).run()
        assert any(c.get('proposal',{}).get('kind')=='training_update' for c in card['cards'])
    else:
        with pytest.raises(ValueError,match='进阶依据'):
            FitnessAgent(resumed,db,request,lambda *_:None).run()
        assert not resumed.seen and not db.list('proposals')


def test_source_change_between_preparation_and_proposal_rejected_without_losing_draft(setup, program):
    """原子创建候选仍重验，不因为评估随准备返回而跳过最终版本门禁。"""
    app, _, _ = setup
    db = app.state.db
    result = prepare_program_training(db,{'id':program['id'],'assess_load':True})
    assessment = result['load_assessment']
    record = assessment['items'][0]['sources'][0]['records'][0]
    db.update('sets',record['id'],weight_kg=81)
    with pytest.raises(HTTPException) as error:
        create_next_training(db,{'id':assessment['sheet_id'],'mode':assessment['mode'],
            'revision':assessment['sheet_revision'],'assessment_version':assessment['assessment_version']},'stale-fused-proposal','按记录安排')
    assert error.value.status_code==409 and not db.list('proposals')
    assert db.get('sheets',assessment['sheet_id'])['status']=='draft'


def test_nested_evidence_is_referenced_without_replaying_private_history(setup, program):
    """复查按实际来源及字段引用，历史只留定位，不带旧评估与实际参数重放。"""
    app, _, _ = setup
    request = body(text='准备并评估负荷')
    tools = AgentTools(app.state.db,request,[])
    result = tools.invoke('prepare_program_training',{'id':program['id'],'assess_load':True},'fused-evidence')
    evidence = [{'id':'F0','tool':'prepare_program_training','arguments':{'id':program['id'],'assess_load':True},'result':result}]
    cards = review_cards(tools.cards,evidence=evidence)
    compact = next(card['next_training'] for card in cards if card.get('next_training'))
    assert compact['evidence_id']=='F0' and compact['evidence_path']=='load_assessment' and 'items' not in compact
    assert '不要求重复调用get_next_training' in review_context_guidance({'evidence':evidence})
    projected = project_turn({'id':'private-fused','text':'PRIVATE_FUSED_ASSESSMENT','card':{'cards':tools.cards},
        'model_messages':[{'role':'tool','tool_call_id':'fused-evidence','content':json.dumps(result,ensure_ascii=False)}]})
    assert 'PRIVATE_FUSED_ASSESSMENT' not in json.dumps(projected['messages'])
    assert '82.5' not in json.dumps(projected['messages'])


@pytest.mark.parametrize('assess_load',[False,True])
def test_missing_policy_guards_numeric_advice_only_when_assessment_requested(setup, program, assess_load):
    """仅准备不附加评估门槛；显式评估缺规则时，不让模型用假设重量绕过缺项。"""
    app, _, _ = setup
    db = app.state.db
    with db.transaction() as conn:
        conn.execute("DELETE FROM entities WHERE kind='progression_policies'")
    request = body('missing-fused-'+str(assess_load),'准备今天的草稿'+('并按历史评估负荷' if assess_load else ''))
    provider = ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('prepare_program_training',{'id':program['id'],'assess_load':assess_load}),
        {'role':'assistant','content':'按90kg试一下' if assess_load else '已准备草稿，尚未采用或开始。'},
        {'role':'assistant','content':'按90kg试一下' if assess_load else '仅准备当前草稿，尚未开始。'}])
    runner = FitnessAgent(provider,db,request,lambda *_:None)
    card = runner.run()
    assert not db.list('proposals')
    if assess_load:
        assert '先明确次数区间' in card['text'] and '90kg' not in card['text']
        assert any(trace['tool']=='progression_guard' for trace in runner.trace)
    else:
        assert any(child['type']=='plan_confirm' for child in card['cards'])
        assert not any('load_assessment' in fact['result'] for fact in runner.facts)
