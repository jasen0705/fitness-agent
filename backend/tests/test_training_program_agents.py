"""实际运行图中的周期工具范围、续改、隐私定位及检查点失效。"""
import importlib.util
import json
from copy import deepcopy

import pytest
from test_agents import ScriptedProvider, call
from test_training_programs import adopted, candidate
from test_training_programs import calendar_fixture as base_calendar
from test_training_programs import setup as program_setup

from fitness_agent.agent_harness import AgentHarness, HarnessBlocked
from fitness_agent.agents import Delegation, FitnessAgent
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import project_turn
from fitness_agent.conversation import Message, refresh_card
from fitness_agent.training_programs import PROGRAM_TOOLS, control_program

setup = program_setup
calendar_fixture = base_calendar


def body(key="agent-program", text="从今天起排两周，练一天休息一天，不采用"):
    """原话绑定与领域测试相同主题，不把固定候选编号塞进用户要求。"""
    return Message(text=text,request_id=key,thread_id="cycle-topic")


def test_program_scope_is_training_only_and_does_not_expand_general_roles():
    """主角色及其他专长不能暗中调用周期工具，更不能拥有采用或完成声明权限。"""
    for role in ("coordinator","training","nutrition","history","body","knowledge"):
        assert not AgentHarness.frame_tools({"agent":role}) & PROGRAM_TOOLS
        if role!="training":
            with pytest.raises(ValueError):Delegation(agent=role,operation="training_program",task="周期")
            with pytest.raises(HarnessBlocked):AgentHarness.frame_tools({"agent":role,"operation":"training_program"})
    allowed=AgentHarness.frame_tools({"agent":"training","operation":"training_program"})
    assert PROGRAM_TOOLS<=allowed
    assert not allowed & {"confirm_program","bind_external_completion","propose_nutrition_plan","propose_training_update"}
    assert not AgentHarness.allowed_tools('coordinator') & PROGRAM_TOOLS


@pytest.mark.parametrize("mode",["full","progressive"])
def test_program_candidate_schema_preloaded_and_replacement_is_native(setup,mode):
    """同主题续改真正关闭旧候选，首轮即提供参数；不能靠模型文字伪造持久化结果。"""
    app,_,identity=setup;db=app.state.db
    old=candidate(db,identity)
    request=body("agent-replace-"+mode,"把刚才的周期改为三周，仍练一天休息一天，不采用")
    def propose(messages,tools):
        """检查实际请求目录和任务指引，再执行原生事务。"""
        names={row['function']['name'] for row in tools}
        assert PROGRAM_TOOLS<=names and 'propose_nutrition_plan' not in names
        assert '日期经过和预测不是实际完成' in messages[0]['content']
        return call('propose_training_program',{'title':'三周交替周期','start_date':'今天','weeks':3,
            'cycle':[{'id':identity},None],'source_quote':request.text,'reason':'按本人续改','replace_pending':True})
    provider=ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('get_training_program',{'id':old['id']}),propose,
        {'role':'assistant','content':'三周周期候选，待本人核对'}, {'role':'assistant','content':'尚未采用，预览仅前14日。'}])
    provider.settings.chat_tool_mode=mode
    runner=FitnessAgent(provider,db,request,lambda *_:None);card=runner.run()
    current=next(row['training_program'] for row in card['cards'] if row.get('training_program',{}).get('status')=='pending')
    assert current['based_on']==old['id'] and current['preview']['total_days']==21
    assert not db.list('training_programs') and not db.list('training_program_instances')
    assert db.get('training_program_proposals',old['id'])['status']=='superseded'
    assert card['agent_usage']=={'model_calls':5,'tool_calls':2,'delegations':1}
    projected=project_turn({'id':request.request_id,'text':request.text,'card':card,'model_messages':runner.messages})
    assert current['id'] in projected['training_program_ids']
    history=json.dumps(projected['messages'],ensure_ascii=False)
    assert 'cycle-topic' not in history and '三周交替周期' not in history and 'source_quote' not in history


@pytest.mark.parametrize('change',[False,True])
def test_resume_after_own_preparation_reuses_sheet_but_rejects_user_pause(setup,change):
    """自身物化草稿允许恢复，期间本人暂停则必须停止旧事实续接。"""
    app,_,_=setup;db=app.state.db;program=adopted(setup)
    request=body('program-resume-'+str(change),'按已经采用的周期准备今天的训练草稿')
    def crash(messages,tools):
        """在草稿真实提交后的模型节点模拟中断。"""
        raise RuntimeError('program interrupted')
    provider=ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('get_training_program',{'id':program['id']}),call('prepare_program_training',{'id':program['id']}),crash])
    provider.settings.chat_tool_mode='progressive'
    with pytest.raises(RuntimeError,match='interrupted'):FitnessAgent(provider,db,request,lambda *_:None).run()
    sheets=db.list('sheets')
    if change:control_program(db,program['id'],{'revision':1,'action':'pause'})
    resumed=ScriptedProvider([{'role':'assistant','content':'当前草稿已准备，负荷尚待核对。'},{'role':'assistant','content':'请核对训练草稿，尚未就绪或开始。'}])
    resumed.settings.chat_tool_mode='progressive'
    runner=FitnessAgent(resumed,db,request,lambda *_:None)
    if change:
        with pytest.raises(ValueError,match='周期'):runner.run()
        assert not resumed.seen
    else:
        card=runner.run()
        assert any(row.get('type')=='plan_confirm' for row in card['cards'])
        assert PROGRAM_TOOLS<={row['function']['name'] for row in resumed.seen[0][1]}
    assert db.list('sheets')==sheets and len(db.list('training_program_instances'))==1
    assert not db.list('sessions') and not db.list('sets')


def test_historical_program_card_reloads_current_status_and_does_not_replay_parameters(setup):
    """历史仅留定位；用户暂停后卡片从数据库重读，不显示旧版活动承诺。"""
    app,_,_=setup;db=app.state.db;program=adopted(setup)
    card={'type':'training_program','training_program':program}
    control_program(db,program['id'],{'revision':1,'action':'pause'})
    refresh_card(db,card)
    assert card['training_program']['status']=='paused' and card['training_program']['current']['date'] is None
    projected=project_turn({'id':'private-cycle','text':'PRIVATE_PARAMS','card':card})
    assert projected['training_program_ids']==[program['id']]
    assert 'PRIVATE_PARAMS' not in json.dumps(projected['messages'])


@pytest.mark.parametrize('locator',['catalogue','confirmed_receipt'])
def test_resume_revalidates_program_read_through_catalogue_or_adoption_receipt(setup,locator):
    """不同定位入口都不能绕过本人暂停后的状态重验，且拒绝前不再付费调用模型。"""
    app,_,_=setup;db=app.state.db;program=adopted(setup)
    request=body('program-read-'+locator,'查看当前周期')
    args={} if locator=='catalogue' else {'id':db.get('training_programs',program['id'])['source_proposal_id']}
    def crash(messages,tools):
        """在真实读取后的模型节点模拟中断。"""
        raise RuntimeError('read interrupted')
    before=ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('get_training_program',args),crash])
    with pytest.raises(RuntimeError,match='interrupted'):FitnessAgent(before,db,request,lambda *_:None).run()
    control_program(db,program['id'],{'revision':1,'action':'pause'})
    resumed=ScriptedProvider([])
    with pytest.raises(ValueError,match='周期'):FitnessAgent(resumed,db,request,lambda *_:None).run()
    assert not resumed.seen


@pytest.mark.parametrize('mode',['full','progressive'])
def test_multiweek_workflow_has_independent_persisted_gold_and_rejects_damage(tmp_path,mode):
    """正式评测入口核对两轮真实数据库；改坏休息、模式、来源或采用边界不能通过。"""
    from fitness_agent.evaluation import SCENARIOS, evaluate_run

    spec=importlib.util.spec_from_file_location('program_eval',PROJECT_ROOT/'scripts/evaluate_agent.py')
    driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver)
    scenario=next(s for s in SCENARIOS if s.id=='training.program')
    provider=driver.ScriptedProvider(driver.scripted_responses(scenario.id),tool_mode=mode)
    turns,observed=driver.run_scenario(scenario,tmp_path,provider)
    result=evaluate_run(scenario,turns,observed)
    assert result['deterministic_status']=='passed',result['checks']
    assert result['content_review']['status']=='unverified'
    for damage in ('cycle','modes','start_date','head_current','protected','delivery'):
        broken=deepcopy(observed)
        pending=next(r for r in broken['program_candidate_snapshots'][1] if r['status']=='pending')
        if damage in {'cycle','modes'}:pending['config'][damage][1]='not-rest'
        elif damage=='start_date':pending['config']['start_date']='2000-01-01'
        elif damage=='head_current':pending['head_current']=False
        elif damage=='protected':broken['protected_entities_changed']=['entities']
        damaged_turns=deepcopy(turns)
        if damage=='delivery':damaged_turns[1]['card']['quality']={'status':'blocked'}
        assert evaluate_run(scenario,damaged_turns,broken)['deterministic_status']=='failed'


@pytest.mark.parametrize('mode',['full','progressive'])
def test_current_program_training_continues_to_historical_progression_candidate(setup,mode):
    """采用周期后，真实运行图能从当前轮走到82.5kg候选，原模板与实际记录保持不变。"""
    app,_,_=setup;db=app.state.db
    spec=importlib.util.spec_from_file_location('daily_program_eval',PROJECT_ROOT/'scripts/evaluate_agent.py')
    driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver);driver.seed_progression(db)
    program=adopted(setup,cycle=[{'id':'eval-next-sheet'},None])
    before=db.list('sets'),deepcopy(db.get('sheets','eval-next-sheet'))
    request=body('program-daily-'+mode,'按已采用的周期准备今天的训练，并按已存规则和核对过的实际记录生成负荷待确认候选，不采用、不开始')
    def assess(messages,tools):
        """下一步编号及模式来自真实物化结果，不能用固定金标代替读取。"""
        result=json.loads(messages[-1]['content'])
        return call('get_next_training',{'id':result['sheet_id'],'mode':result['progression_mode']})
    def propose(messages,tools):
        """引用本次实际评估版本，不由测试另行计算合法候选。"""
        result=json.loads(messages[-1]['content'])
        assert result['status']=='ready' and result['has_changes']
        return call('propose_next_training',{'id':result['sheet_id'],'mode':result['mode'],
            'revision':result['sheet_revision'],'assessment_version':result['assessment_version']})
    provider=ScriptedProvider([call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        call('get_training_program',{'id':program['id']}),call('prepare_program_training',{'id':program['id']}),assess,propose,
        {'role':'assistant','content':'82.5kg待确认，尚未采用，缺项仍需核对。'},{'role':'assistant','content':'请核对当前轮训练草稿及进阶候选，尚未就绪或开始。'}])
    provider.settings.chat_tool_mode=mode
    card=FitnessAgent(provider,db,request,lambda *_:None).run()
    update=next(c['proposal'] for c in card['cards'] if c.get('proposal',{}).get('kind')=='training_update')
    assert update['status']=='pending' and update['after']['setup'][0]['weight_kg']==82.5
    sheet=db.get('sheets',update['target_id']);assert sheet['program_occurrence']['program_id']==program['id']
    assert sheet['status']=='draft' and not sheet['session_id'] and sheet['setup'][0]['weight_kg']==75
    assert before==(db.list('sets'),db.get('sheets','eval-next-sheet'))
    assert card['agent_usage']=={'model_calls':7,'tool_calls':4,'delegations':1}
