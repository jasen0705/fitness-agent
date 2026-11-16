"""没有已有视频模板时，从独立个人候选到本人采用、草稿核对与执行的真实领域链路。"""
from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent.agent_harness import AgentHarness
from fitness_agent.agent_tools import CATALOG, READ_ONLY_TOOLS
from fitness_agent.conversation import Message
from fitness_agent.models import Draft
from fitness_agent.personal_training import (
    PersonalTrainingPlan,
    SuggestedExercise,
    adopt,
    get_context,
    personal_proposal_for_model,
    propose,
    read_proposal,
)
from fitness_agent.training_analytics import shanghai_today

app=conversation_app
client=conversation_client


@pytest.mark.parametrize('today', [date(2026, 10, 22), date(2024, 3, 1), date(2025, 1, 1)])
def test_default_personal_context_is_365_inclusive_dates_and_explicit_dates_still_work(monkeypatch, today):
    """默认包含今天共365日，跨年和闰年同义；本人指定的其他窗口不能被覆盖。"""
    from fitness_agent.personal_training import PersonalTrainingContext

    monkeypatch.setattr('fitness_agent.personal_training.shanghai_today', lambda: today)
    default = PersonalTrainingContext(exercises=[{'name': '合成动作'}])
    assert default.end_date == today and (default.end_date-default.start_date).days+1 == 365
    explicit = PersonalTrainingContext(exercises=[{'name': '合成动作'}], start_date=today-timedelta(days=6), end_date=today)
    assert (explicit.end_date-explicit.start_date).days+1 == 7
    schema = PersonalTrainingContext.model_json_schema()
    assert schema['required'] == ['exercises']


def test_model_projection_keeps_complete_editable_plan_and_fallback_but_not_private_quote():
    """只去重复审计，不压掉续改参数、未知值或逐字停止条件；原始来源仍完整保留。"""
    source={'id':'candidate','status':'pending','adoption_ready':True,'context_version':'a'*64,
        'start_date':'2025-10-22','end_date':'2026-10-21','fallback':'出现不适停止，不强求完成。',
        'plan':{'title':'个人候选','items':[{'name':'深蹲','sets':2,'reps':8,'weight_kg':None,'rest_seconds':60}]},
        'source_quote':'私人原句，不在每次续改重复装配','head_id':'head','thread_id':'private-topic',
        'context_query':{'exercises':[{'name':'深蹲'}]},'created_at':'2026-10-21'}
    projected=personal_proposal_for_model(source)
    assert projected['plan']==source['plan'] and projected['fallback']==source['fallback']
    assert all(projected[key]==source[key] for key in ('id','status','adoption_ready','context_version','start_date','end_date'))
    assert not {'source_quote','thread_id','head_id','context_query','created_at'} & projected.keys()
    projected['plan']['items'][0]['sets']=3
    assert source['plan']['items'][0]['sets']==2 and source['source_quote'].startswith('私人原句')


def message(text='给我新建个人徒手深蹲方案：两组八次，额外负重0kg，休息60秒。',request_id='personal-plan-first',thread_id=None):
    """本人明确要个人方案，原话不归于任何博主或已完成记录。"""
    return Message(text=text,request_id=request_id,thread_id=thread_id)


def arguments(db, body, **patch):
    """先走真实上下文读取，使用它返回的窗口与版本，不在测试里制造合法版本。"""
    selector={'name':'徒手深蹲','variant':'标准','equipment':'自身体重'}
    context=get_context(db,body,{'exercises':[selector]})
    value={'plan':{'title':'我的独立个人方案','items':[{**selector,'sets':2,'reps':8,'weight_kg':0,
        'weight_basis':'added_load','rest_seconds':60,'rationale':'本人要练这项；不是视频整理结果'}]},
        'start_date':context['query']['start_date'],'end_date':context['query']['end_date'],
        'context_version':context['context_version'],'source_quote':body.text,'reason':'按本轮需求提出个人补充',
        'fallback':'出现不适或动作失控时停止该项，不强求完成；核对后调整。'}
    return {**value,**patch}


def actual_history(db, count=8):
    """同次合成历史保留全部原始组；只用于检查隐藏行变更，不据此判断强度资格。"""
    day=(shanghai_today()-timedelta(days=1)).isoformat()
    plan=Draft(title='合成原方案',items=[{'id':'squat','name':'徒手深蹲','variant':'标准','equipment':'自身体重'}]).model_dump()
    db.put('sessions','history',{'id':'history','plan_id':'history-plan','status':'completed','created_at':day+'T08:00:00Z','plan_title':'合成历史'})
    db.put('session_plans','history',plan)
    for number in range(count):
        identity=f'history:squat:{number:02}'
        db.put('sets',identity,{'id':identity,'session_id':'history','item_id':'squat','set_index':number+1,'kind':'working','weight_kg':0,'reps':8})


def test_candidate_does_not_create_plan_then_owner_adopts_and_starts(client, app):
    """用户没有任何模板也能收到候选；只有本人采用才创建个人方案/草稿，之后仍逐步确认。"""
    db=app.state.db
    body=message()
    row=propose(db,body,arguments(db,body))
    for kind in ('plans','sheets','sessions','sets','exercises'):
        assert db.list(kind)==[]
    response=client.post(f"/api/personal-training/proposals/{row['id']}/adopt")
    assert response.status_code==200,response.text
    saved=response.json()
    plan=db.get('plans',saved['plan_id']);sheet=db.get('sheets',saved['sheet_id'])
    assert plan['kind']=='personal' and plan['source_id'] is None and plan['parent_plan_id'] is None
    assert sheet['status']=='draft' and sheet['session_id'] is None and sheet['setup'][0]['weight_kg']==0
    assert plan['items'][0]['sets']['kind']=='inferred' and plan['items'][0]['sets']['reviewed'] is True
    assert client.post(f"/api/personal-training/proposals/{row['id']}/adopt").json()==saved
    assert len(db.list('plans'))==len(db.list('sheets'))==1 and not db.list('sets')
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':1}).status_code==200
    response=client.post(f"/api/sheets/{sheet['id']}/start",json={'revision':1})
    assert response.status_code==200,response.text
    assert response.json()['status']=='active' and len(db.list('sets'))==0


def test_unknown_values_remain_unknown_and_do_not_pass_ready(client, app):
    """保存个人草稿不补重量或处方；不完整草稿不能就绪或开始。"""
    db=app.state.db;body=message()
    args=arguments(db,body)
    args['plan']['items']=[{'name':'徒手深蹲','variant':'标准','equipment':'自身体重'}]
    row=propose(db,body,args)
    saved=client.post(f"/api/personal-training/proposals/{row['id']}/adopt").json()
    sheet=db.get('sheets',saved['sheet_id'])
    assert all(sheet['setup'][0][key] is None for key in ('sets','reps','weight_kg','duration_seconds','rest_seconds'))
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':1}).status_code==422


def test_hidden_actual_correction_invalidates_pending_and_adopted_draft(client, app):
    """最近六组不变也不能忽略窗口内更早行；采用前后都重新检查原始来源。"""
    db=app.state.db;actual_history(db)
    body=message();args=arguments(db,body)
    before=get_context(db,body,{'exercises':[{'name':'徒手深蹲','variant':'标准','equipment':'自身体重'}]})
    row=propose(db,body,args)
    db.update('sets','history:squat:00',reps=7)
    after=get_context(db,body,before['query'])
    assert after['history']==before['history'] and after['context_version']!=before['context_version']
    assert read_proposal(db,body,{'id':row['id']})['status']=='expired'
    assert client.post(f"/api/personal-training/proposals/{row['id']}/adopt").status_code==409
    fresh=message(request_id='personal-plan-refreshed')
    row=propose(db,fresh,arguments(db,fresh))
    saved=client.post(f"/api/personal-training/proposals/{row['id']}/adopt").json()
    db.update('sets','history:squat:00',reps=6)
    assert client.post(f"/api/sheets/{saved['sheet_id']}/ready",json={'revision':1}).status_code==409
    assert len(db.list('sets'))==8


def test_continuation_inherits_fallback_and_supersedes_old(client, app):
    """只改组数的续问保留停止条件；不能采用旧前继，重复调用不重复建候选。"""
    db=app.state.db;body=message();first=propose(db,body,arguments(db,body))
    second_body=message('刚才改成三组，其他不变。','personal-plan-second')
    args=arguments(db,second_body,based_on=first['id'])
    args['plan']['items'][0]['sets']=3
    args.pop('fallback')
    second=propose(db,second_body,args)
    assert second['fallback']==first['fallback'] and second['plan']['items'][0]['sets']==3
    assert propose(db,second_body,args)['id']==second['id'] and len(db.list('personal_training_proposals'))==2
    assert read_proposal(db,body,{'id':first['id']})['status']=='superseded'
    assert client.post(f"/api/personal-training/proposals/{first['id']}/adopt").status_code==409
    assert read_proposal(db,body,{})['id']==second['id']


def test_context_reads_current_candidate_without_writes_and_keeps_topic_isolation(app):
    """同快照返回完整前继；来源变化派生失效，跨主题不返回另一主题的候选。"""
    from fitness_agent.db import now

    db = app.state.db
    body = message()
    args = arguments(db, body)
    before = get_context(db, body, {'exercises': [{'name': '徒手深蹲'}]})
    assert before['current_proposal'] == {'status': 'none'}
    first = propose(db, body, args)
    query = first['context_query']
    actual = get_context(db, body, query)
    assert actual['current_proposal'] == personal_proposal_for_model(read_proposal(db, body, {}))
    assert actual['current_proposal']['plan'] == first['plan']
    assert 'source_quote' not in actual['current_proposal']
    assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sets'))
    db.put('chat_threads', 'other-personal', {'id': 'other-personal', 'title': '另一主题', 'created_at': now()})
    other = message(thread_id='other-personal')
    assert get_context(db, other, query)['current_proposal'] == {'status': 'none'}
    db.put('profile', 'me', {'goal': '本人更正目标'})
    expired = get_context(db, body, query)['current_proposal']
    assert expired['id'] == first['id'] and expired['status'] == 'expired' and not expired['adoption_ready']
    assert db.get('personal_training_proposals', first['id'])['status'] == 'pending'


@pytest.mark.parametrize('change',['quote','version','profile','date'])
def test_bad_quote_or_changed_context_cannot_be_adopted(client, app, monkeypatch, change):
    """不能伪造本人原话；旧窗口、个人资料或日期变化不能继续沿用旧候选。"""
    from fitness_agent import personal_training

    db=app.state.db;body=message();args=arguments(db,body)
    if change in {'quote','version'}:
        args['source_quote' if change=='quote' else 'context_version']='非本人原话' if change=='quote' else '0'*64
        with pytest.raises(HTTPException):propose(db,body,args)
    else:
        row=propose(db,body,args)
        if change=='profile':db.put('profile','me',{'goal':'新的本人目标'})
        else:
            day=shanghai_today()+timedelta(days=1)
            monkeypatch.setattr(personal_training,'shanghai_today',lambda:day)
        assert client.post(f"/api/personal-training/proposals/{row['id']}/adopt").status_code==409
    assert db.list('plans')==[] and db.list('sheets')==[]


def test_thread_isolation_and_owner_auth(client, app):
    """模型不能跨主题读取；HTTP采用仍需本人令牌，不能通过聊天声明代为确认。"""
    from fastapi.testclient import TestClient

    db=app.state.db
    for identity in ('topic-a','topic-b'):db.put('chat_threads',identity,{'id':identity})
    body=message(thread_id='topic-a');row=propose(db,body,arguments(db,body))
    assert read_proposal(db,message(thread_id='topic-b'),{})['status']=='none'
    with pytest.raises(HTTPException):read_proposal(db,message(thread_id='topic-b'),{'id':row['id']})
    with TestClient(app) as anonymous:
        assert anonymous.post(f"/api/personal-training/proposals/{row['id']}/adopt").status_code==401
    assert 'adopt_personal_training' not in CATALOG
    assert 'propose_personal_training' not in AgentHarness.allowed_tools('coordinator')
    assert 'propose_personal_training' in AgentHarness.allowed_tools('training')
    assert 'propose_personal_training' not in AgentHarness.allowed_tools('body')
    assert 'get_personal_training_context' in READ_ONLY_TOOLS


@pytest.mark.parametrize('patch',[{'sets':True},{'sets':0},{'reps':8,'duration_seconds':30},
    {'weight_kg':'20','weight_basis':'per_hand'},{'source_id':'invented'}, {'reviewed':True}])
def test_parameters_cannot_forge_evidence_or_ambiguous_weight(patch):
    """建议参数严格类型化；不提供伪视频证据或自签核对状态，也不猜重量口径。"""
    with pytest.raises(ValidationError):SuggestedExercise(name='动作',**patch)


def test_empty_or_excessive_plan_rejected():
    """拒绝空方案、空白标题及过大单次展开，不把占位当成能执行的方案。"""
    for value in ({'title':'方案','items':[]},{'title':' ','items':[{'name':'动作'}]},
        {'title':'方案','items':[{'name':'动作','sets':20}]*6}):
        with pytest.raises(ValidationError):PersonalTrainingPlan.model_validate(value)


def test_adoption_is_atomic_when_persistence_fails(client, app, monkeypatch):
    """创建失败回滚Wiki和计划，候选仍可核对；不留下只有半个训练单的状态。"""
    from fitness_agent import personal_training

    db=app.state.db;body=message();row=propose(db,body,arguments(db,body))
    original=personal_training.persist_plan

    def fail(conn, database, plan):
        """先执行真实持久化后注入失败，证明事务确实撤销已写内容。"""
        original(conn,database,plan)
        raise RuntimeError('synthetic persistence interruption')

    monkeypatch.setattr(personal_training,'persist_plan',fail)
    with pytest.raises(RuntimeError):adopt(db,row['id'])
    assert all(db.list(kind)==[] for kind in ('plans','exercises','sheets','sets'))
    assert read_proposal(db,body,{})['status']=='pending'
