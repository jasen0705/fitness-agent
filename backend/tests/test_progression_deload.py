"""本人可选的连续低于次数下限回退：真实记录、来源中断、撤销与候选版本门禁。"""
import json
from copy import deepcopy

import pytest
from test_agents import ScriptedProvider, call, run
from test_training_progression import app as conversation_app
from test_training_progression import candidate, review, setup_progression
from test_training_progression import client as conversation_client

from fitness_agent.agent_tools import CATALOG
from fitness_agent.training_progression import assessment_for_agent

app = conversation_app
client = conversation_client


def set_policy(client, sheet, **patch):
    """只通过本人API保存完整规则；显式null用于关闭，不让Agent代写规则。"""
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    policy = report['items'][0]['policy']
    fields = ('revision','origin','rep_min','rep_max','increment_kg','minimum_rir','qualifying_sessions','max_age_days','deload_after_sessions')
    payload = {key:policy.get(key) for key in fields}
    response = client.put(f"/api/sheets/{sheet['id']}/progression/squat",json={**payload,**patch})
    assert response.status_code==200,response.text
    return response.json()


def assess(client, sheet, mode='auto'):
    """复用正式读取入口，避免测试自行计算被测决策。"""
    response = client.get(f"/api/sheets/{sheet['id']}/next-training",params={'mode':mode})
    assert response.status_code==200,response.text
    return response.json()


@pytest.mark.parametrize('threshold,count,decision,weight', [(None,3,'repeat',80),(2,1,'repeat',80),
    (2,2,'deload',77.5),(3,2,'repeat',80),(3,3,'deload',77.5)])
def test_opt_in_counts_actual_sessions_and_preserves_reps(client, app, threshold, count, decision, weight):
    """默认不回退；只有达到本人阈值才减一步，不同时加次数或写实际表现。"""
    sheet,_ = setup_progression(client,app.state.db,reps=7,count=count)
    originals = deepcopy(app.state.db.list('sets')),deepcopy(app.state.db.get('sheets',sheet['id']))
    set_policy(client,sheet,deload_after_sessions=threshold)
    report = assess(client,sheet)
    item = report['items'][0]
    assert report['status']=='ready' and item['decision']==decision
    assert [(target['weight_kg'],target['reps']) for target in item['next_targets']]==[(weight,7),(weight,7)]
    assert originals==(app.state.db.list('sets'),app.state.db.get('sheets',sheet['id']))
    if threshold:
        assert item['deload_sessions']==min(count,threshold)
        assert assessment_for_agent(report)['items'][0]['deload_sessions']==item['deload_sessions']
    else:
        assert 'deload_sessions' not in item
        assert 'deload_after_sessions' not in assessment_for_agent(report)['items'][0]['policy']


@pytest.mark.parametrize('barrier',['successful_middle','equipment','weight_basis','weight','missing_review','unknown_rir','unknown_technique','discomfort'])
def test_cannot_skip_a_nonqualifying_middle_session(client, app, barrier):
    """最新两次必须连续且可比，不能跳过中间成功、未知或设置变化去凑两次。"""
    db = app.state.db
    sheet,_ = setup_progression(client,db,reps=7,count=3)
    set_policy(client,sheet,deload_after_sessions=2)
    middle = assess(client,sheet)['items'][0]['sources'][1]
    patch = {}
    if barrier=='missing_review':
        with db.transaction() as conn:
            conn.execute("DELETE FROM entities WHERE kind='performance_reviews' AND id=?",(middle['review']['id'],))
    else:
        if barrier in {'weight','successful_middle'}:
            for record in middle['records']:
                db.update('sets',record['id'],**({'weight_kg':81} if barrier=='weight' else {'reps':8}))
            middle = next(source for source in assess(client,sheet)['items'][0]['sources'] if source['session_id']==middle['session_id'])
        elif barrier=='equipment':
            patch['equipment_key']='另一架器械'
        elif barrier=='weight_basis':
            patch['weight_basis']='per_hand'
        elif barrier=='unknown_rir':
            patch['minimum_rir']=None
        elif barrier=='unknown_technique':
            patch['technique_ok']=None
        elif barrier=='discomfort':
            patch['symptoms']='discomfort'
        assert review(client,sheet,middle,**patch).status_code==200
    report = assess(client,sheet)
    assert report['status']=='ready' and report['items'][0]['decision']=='repeat'
    assert report['items'][0]['deload_sessions']==1
    assert {target['weight_kg'] for target in report['items'][0]['next_targets']}=={80}


@pytest.mark.parametrize('mode,decision,weight', [('repeat','repeat',80),('lighter','lighter',77.5)])
def test_explicit_mode_takes_precedence_over_optional_auto_rule(client, app, mode, decision, weight):
    """本人要求重复或减轻时保留原含义，不把历史计数变成覆盖其要求的权限。"""
    sheet,_ = setup_progression(client,app.state.db,reps=7,count=3)
    set_policy(client,sheet,deload_after_sessions=2)
    report = assess(client,sheet,mode)
    assert report['items'][0]['decision']==decision
    assert {target['weight_kg'] for target in report['items'][0]['next_targets']}=={weight}


def test_longer_deload_history_does_not_raise_weight_increase_threshold(client, app):
    """回退需三次不能把本人加重需一次暗改为三次；Agent仍收到三个来源供核对。"""
    sheet,_ = setup_progression(client,app.state.db,reps=12,count=3)
    set_policy(client,sheet,qualifying_sessions=1,deload_after_sessions=3)
    report = assess(client,sheet)
    assert report['items'][0]['decision']=='increase_weight' and report['items'][0]['qualified_sessions']==1
    assert '最近 1 次' in report['items'][0]['reason']
    assert report['items'][0]['deload_sessions']==0
    projected = assessment_for_agent(report)['items'][0]
    assert len(projected['sources'])==3
    assert {target['weight_kg'] for target in projected['next_targets']}=={82.5}


def test_disable_reenable_and_stale_policy_revision_are_real_changes(client, app):
    """关闭规则必须落库并使旧回退候选失效，旧页面不能悄悄恢复已关闭规则。"""
    sheet,_ = setup_progression(client,app.state.db,reps=7,count=2)
    saved = set_policy(client,sheet,deload_after_sessions=2)
    report = assess(client,sheet)
    proposal = candidate(client,sheet,report,'optional-deload-pending').json()
    disabled = set_policy(client,sheet,deload_after_sessions=None)
    assert disabled['revision']==saved['revision']+1 and disabled['deload_after_sessions'] is None
    assert assess(client,sheet)['items'][0]['decision']=='repeat'
    assert client.post(f"/api/proposals/{proposal['id']}/confirm",json={'revision':proposal['revision']}).status_code==409
    old = {key:value for key,value in saved.items() if key not in {'id','updated_at','plan_id','item_id'}}
    assert client.put(f"/api/sheets/{sheet['id']}/progression/squat",json=old).status_code==409
    enabled = set_policy(client,sheet,deload_after_sessions=3)
    assert enabled['revision']==disabled['revision']+1
    assert assess(client,sheet)['items'][0]['decision']=='repeat'


@pytest.mark.parametrize('bad',[0,1,4,True,2.0,'2'])
def test_optional_threshold_uses_strict_bounded_integer(client, app, bad):
    """拒绝布尔、浮点和字符串，不能用一次低表现触发自动回退。"""
    sheet,report = setup_progression(client,app.state.db,reps=7,count=2)
    policy = report['items'][0]['policy']
    keys = ('revision','origin','rep_min','rep_max','increment_kg','minimum_rir','qualifying_sessions','max_age_days')
    response = client.put(f"/api/sheets/{sheet['id']}/progression/squat",json={**{key:policy[key] for key in keys},'deload_after_sessions':bad})
    assert response.status_code==422
    assert assess(client,sheet)['items'][0]['decision']=='repeat'


@pytest.mark.parametrize('barrier',['latest_rir','current_readiness','latest_record_corrected','zero_weight_step','current_body'])
def test_existing_gates_still_hide_execution_targets(client, app, barrier):
    """回退规则不绕过未知余力、当前不适、来源更正、非正结果或授权身体限制。"""
    db = app.state.db
    sheet,_ = setup_progression(client,db,reps=7,count=2)
    set_policy(client,sheet,deload_after_sessions=2)
    latest = assess(client,sheet)['items'][0]['sources'][0]
    if barrier=='latest_rir':
        assert review(client,sheet,latest,minimum_rir=None).status_code==200
    elif barrier=='latest_record_corrected':
        db.update('sets',latest['records'][0]['id'],reps=6)
    elif barrier=='zero_weight_step':
        set_policy(client,sheet,increment_kg=80)
    elif barrier=='current_body':
        assert client.post('/api/personal-records',json={'request_id':'optional-deload-body','record':{
            'kind':'body_status','event_date':report_day(client),'category':'current_limitation',
            'content':'合成当前身体限制','use_for_planning':True}}).status_code==200
    else:
        state = client.get('/api/training-readiness').json()
        assert client.put('/api/training-readiness',json={'revision':state['revision'],'status':'discomfort',
            'context_version':state['current_context_version']}).status_code==200
    result = assess(client,sheet)
    assert result['status']=='needs_input'
    assert all('next_targets' not in item and 'calculation' not in item for item in result['items'])


def report_day(client):
    """使用服务端业务日，避免测试身体限制意外过期或落在未来。"""
    return client.get('/api/training-readiness').json()['id']


@pytest.mark.parametrize('tool_mode',['full','progressive'])
def test_agent_proposal_uses_user_rule_and_preserves_pending_boundary(client, app, tool_mode):
    """真实图按工具评估创建77.5kg候选；模型没有规则修改或确认权限。"""
    db = app.state.db
    sheet,_ = setup_progression(client,db,reps=7,count=2)
    set_policy(client,sheet,deload_after_sessions=2)
    originals = deepcopy(db.list('sets')),deepcopy(db.get('sheets',sheet['id']))
    def propose(messages,tools):
        """候选引用实际观测版本，不由测试绕开创建校验。"""
        result = json.loads(messages[-1]['content'])
        assert result['items'][0]['decision']=='deload' and result['items'][0]['deload_sessions']==2
        return call('propose_next_training',{'id':result['sheet_id'],'mode':'auto','revision':result['sheet_revision'],
            'assessment_version':result['assessment_version']})
    responses = [call('get_next_training',{'id':sheet['id']}),propose,{'role':'assistant','content':'按本人规则减一步，77.5kg候选待确认，尚未采用或开始。'}]
    if tool_mode=='progressive':
        responses.insert(0,call('load_tools',{'names':['get_next_training','propose_next_training']}))
    provider = ScriptedProvider(responses)
    provider.settings.chat_tool_mode=tool_mode
    card,_,_ = run(db,provider,'按已保存规则根据实际记录准备下一次，不采用',request_id='optional-deload-'+tool_mode)
    proposal = next(child['proposal'] for child in card['cards'] if child.get('proposal',{}).get('kind')=='training_update')
    assert proposal['status']=='pending' and proposal['after']['setup'][0]['weight_kg']==77.5
    assert proposal['after']['setup'][0]['set_targets'][0]['reps']==7
    assert originals==(db.list('sets'),db.get('sheets',sheet['id']))
    assert not {'edit_policy','edit_readiness','edit_review'} & CATALOG.keys()
