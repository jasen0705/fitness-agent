"""周期的预测/实际边界、顺延、暂停、来源更正、事务与用户权限。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_training_calendar import TODAY
from test_training_calendar import setup as calendar_setup

from fitness_agent import training_programs as programs

calendar_fixture = calendar_setup


@pytest.fixture
def setup(calendar_fixture, monkeypatch):
    """沿用真实就绪单和导入接口的隔离库，所有日历统一锚在上海业务日。"""
    monkeypatch.setattr(programs,"shanghai_today",lambda:TODAY)
    return calendar_fixture


def candidate(db, identity, *, key="cycle-request", text="从今天起排两周，练一天休息一天，不采用", **patch):
    """当前本人原话与本主题绑定，默认只创建候选。"""
    body = SimpleNamespace(text=text,request_id=key,thread_id="cycle-topic",session_id=None)
    args = {"title":"两周交替周期","start_date":"今天","weeks":2,"cycle":[{"id":identity},None],
        "source_quote":text,"reason":"本人指定练休节奏",**patch}
    return programs.propose_program(db,body,args)


def adopted(setup, **patch):
    """通过领域候选及用户采用接口，准备可运行的周期。"""
    app,client,identity=setup
    row=candidate(app.state.db,identity,**patch)
    response=client.post(f"/api/training-program-proposals/{row['id']}/confirm",json={})
    assert response.status_code==200,response.text
    return response.json()


def test_proposal_has_complete_day_sequence_and_no_adoption_or_actual_write(setup):
    """两周14日，7训练7休息；候选不建立未来训练单，不碰参数或饮食日历。"""
    app,_,identity=setup;db=app.state.db
    before={kind:db.list(kind) for kind in ['sheets','sets','sessions','nutrition_calendar']}
    row=candidate(db,identity)
    assert row['status']=='pending' and row['adoption_ready']
    assert row['preview']['total_days']==14 and row['preview']['training_days']==7
    assert '不核实实际记录的重量口径' in row['preview']['missing_scope']
    assert [r['date'] for r in row['preview']['calendar']]==[(TODAY+timedelta(days=n)).isoformat() for n in range(14)]
    assert [r['template_id'] for r in row['preview']['calendar']]==[identity,None]*7
    assert before=={kind:db.list(kind) for kind in before}
    assert not db.list('training_programs')


def test_reference_memories_do_not_fill_program_basis_but_new_constraint_expires_it(setup):
    """参考原话不挤占周期核对范围，改为参与安排后旧周期候选必须失效。"""
    from test_memory_planning import seed_memories

    from fitness_agent.memory import set_memory_planning_use

    app, _, identity = setup
    db = app.state.db
    seed_memories(db, 101, planning=False)
    row = candidate(db, identity)
    with db.connect() as conn:
        _, _, basis = programs.program_basis_at(conn, db, row['config'],
            SimpleNamespace(session_id=None, thread_id='cycle-topic'))
    assert basis['memories'] == [] and basis['memory_coverage'] == {'included': 0, 'total': 0, 'truncated': False}
    assert programs.program_view(db, {'id': row['id']})['status'] == 'pending'
    set_memory_planning_use(db, 'reference-0', {'revision': 0, 'use_for_planning': True})
    assert programs.program_view(db, {'id': row['id']})['status'] == 'expired'


def test_user_adoption_is_atomic_idempotent_and_does_not_materialize_future(setup):
    """采用只保存周期与模板快照，未来不提前写重量或假实际。"""
    app,client,identity=setup;db=app.state.db
    row=candidate(db,identity)
    before=deepcopy(db.list('sheets'))
    url=f"/api/training-program-proposals/{row['id']}/confirm"
    assert client.post(url,json={'weeks':52}).status_code==422
    result=client.post(url,json={}).json()
    assert result['status']=='active' and result['current']['index']==0
    assert client.post(url,json={}).json()==result
    assert len(db.list('training_programs'))==1 and db.list('sheets')==before
    assert not db.list('sets') and not db.list('training_program_instances')


@pytest.mark.parametrize('change',['template','plan_deleted','new_constraint','new_memory','next_day'])
def test_adoption_rechecks_current_sources_and_permissions(setup,monkeypatch,change):
    """模板或已核对条件变化让旧候选过期，不能靠漂亮预览继续采用。"""
    app,client,identity=setup;db=app.state.db;row=candidate(db,identity)
    if change=='template':db.update('sheets',identity,revision=99)
    elif change=='plan_deleted':db.update('plans',db.get('sheets',identity)['plan_id'],deleted_at='now')
    elif change=='next_day':monkeypatch.setattr(programs,'shanghai_today',lambda:TODAY+timedelta(days=1))
    elif change=='new_constraint':monkeypatch.setattr(programs,'active_body_constraints',lambda *a,**k:{'constraints':[{'id':'new'}]})
    else:monkeypatch.setattr(programs,'active_memories',lambda *a,**k:[{'id':'new','content':'本周减少训练'}])
    result=client.post(f"/api/training-program-proposals/{row['id']}/confirm",json={})
    assert result.status_code==409 and not db.list('training_programs')
    assert programs.program_view(db,{'id':row['id']})['status']=='expired'


def test_pending_continuation_replaces_head_and_keeps_raw_retries(setup):
    """同主题明确续改关闭前继，重放返回旧状态，不复活原周期。"""
    app,client,identity=setup;db=app.state.db
    old=candidate(db,identity)
    with pytest.raises(HTTPException):candidate(db,identity,key='no-replace',weeks=3)
    new=candidate(db,identity,key='replace-cycle',weeks=3,replace_pending=True)
    assert new['based_on']==old['id'] and new['preview']['total_days']==21
    assert candidate(db,identity)['status']=='superseded'
    assert client.post(f"/api/training-program-proposals/{old['id']}/confirm",json={}).status_code==409
    assert len(db.list('training_program_proposals'))==2


def test_template_title_lookup_rejects_ambiguity_and_forecast_never_counts_actuals(setup,monkeypatch):
    """标题定位来自真实训练单；过去空白天不能推进训练或推断休息。"""
    app,_,identity=setup;db=app.state.db
    sheet=db.get('sheets',identity)
    row=candidate(db,identity,cycle=[{'query':sheet['title']},None])
    assert row['config']['cycle']==[identity,None]
    state=programs.confirm_program(db,row['id'])
    monkeypatch.setattr(programs,'shanghai_today',lambda:TODAY+timedelta(days=5))
    view=programs.program_view(db,{'id':state['id']})
    assert view['completed_training_days']==0 and view['current']['index']==0
    assert view['current']['date']==(TODAY+timedelta(days=5)).isoformat()
    assert view['forecast_end_date']==(TODAY+timedelta(days=18)).isoformat()
    db.put('sheets','ambiguous',{**sheet,'id':'ambiguous'})
    with pytest.raises(HTTPException):candidate(db,identity,key='ambiguous-title',cycle=[{'query':sheet['title']}],replaces_program_id=state['id'])


def test_prepare_is_once_per_current_slot_draft_only_and_keeps_base_unchanged(setup):
    """当前轮只建一份独立草稿，重试不增组、不开始，不复制准备状态或原候选。"""
    app,client,identity=setup;db=app.state.db;state=adopted(setup)
    before=deepcopy(db.get('sheets',identity))
    first=client.post(f"/api/training-programs/{state['id']}/prepare",json={})
    assert first.status_code==200,first.text
    value=first.json();sheet=value['sheet']
    assert sheet['status']=='draft' and sheet['id']!=identity and not sheet.get('session_id')
    assert not sheet.get('adjustments') and 'scheduled_date' not in sheet
    second=programs.prepare_program_training(db,{'id':state['id']})
    assert second['sheet']['id']==sheet['id'] and len(db.list('training_program_instances'))==1
    assert db.get('sheets',identity)==before and not db.list('sets')
    assert client.post(f"/api/sheets/{sheet['id']}/start",json={'revision':1}).status_code==409


def test_concurrent_prepare_reuses_one_draft_and_preserves_requested_load_mode(setup):
    """两个连接同时准备当前轮只建一张草稿，模式留待实际进阶评估而不写未来重量。"""
    app,_,identity=setup;db=app.state.db
    program=adopted(setup,cycle=[{'id':identity,'mode':'lighter'},None],weeks=52)
    with ThreadPoolExecutor(max_workers=2) as pool:
        values=list(pool.map(lambda _:programs.prepare_program_training(db,{'id':program['id']}),range(2)))
    assert values[0]['sheet']['id']==values[1]['sheet']['id']
    assert values[0]['progression_mode']=='lighter' and len(db.list('training_program_instances'))==1
    assert program['page']['total']==364 and len(program['calendar'])==7 and program['page']['has_more']
    assert not db.list('sets')


def test_active_workout_blocks_pause_and_repeat_preparation_without_losing_actuals(setup):
    """暂停不截断进行中的会话，重复准备也不能把active伪装成draft。"""
    app,client,_=setup;db=app.state.db;program=adopted(setup)
    sheet=programs.prepare_program_training(db,{'id':program['id']})['sheet']
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':1}).status_code==200
    assert client.post(f"/api/sheets/{sheet['id']}/start",json={'revision':1}).status_code==200
    with pytest.raises(HTTPException):programs.control_program(db,program['id'],{'revision':1,'action':'pause'})
    with pytest.raises(HTTPException):programs.prepare_program_training(db,{'id':program['id']})
    assert db.get('training_programs',program['id'])['revision']==1
    assert db.get('sheets',sheet['id'])['status']=='active' and len(db.list('sessions'))==1


def test_only_completed_local_actuals_advance_then_rest_day_is_preserved(setup,monkeypatch):
    """开始、目标和少量未完成记录均不推进；完成后下一天休息，隔日才到下一训练。"""
    app,client,_=setup;db=app.state.db;state=adopted(setup)
    sheet=programs.prepare_program_training(db,{'id':state['id']})['sheet']
    ready=client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':1});assert ready.status_code==200,ready.text
    started=client.post(f"/api/sheets/{sheet['id']}/start",json={'revision':1});assert started.status_code==200,started.text
    session=started.json()
    db.update('sessions',session['id'],created_at=TODAY.isoformat()+'T08:00:00+00:00')
    assert programs.program_view(db,{'id':state['id']})['current']['index']==0
    db.put('sets','actual-1',{'id':'actual-1','session_id':session['id'],'item_id':sheet['setup'][0]['item_id'],'kind':'working','weight_kg':80,'reps':8,'set_index':1})
    assert programs.program_view(db,{'id':state['id']})['completed_training_days']==0
    db.update('sessions',session['id'],status='completed')
    db.update('sheets',sheet['id'],status='completed')
    view=programs.program_view(db,{'id':state['id']})
    assert view['completed_training_days']==1 and view['current']['index']==1
    assert view['current']['date']==(TODAY+timedelta(days=1)).isoformat()
    monkeypatch.setattr(programs,'shanghai_today',lambda:TODAY+timedelta(days=1))
    with pytest.raises(HTTPException):programs.prepare_program_training(db,{'id':state['id']})
    monkeypatch.setattr(programs,'shanghai_today',lambda:TODAY+timedelta(days=2))
    assert programs.program_view(db,{'id':state['id']})['current']['index']==2


def test_pause_resume_does_not_consume_days_and_closed_program_blocks_old_sheet(setup,monkeypatch):
    """暂停不让预测日期变成完成，恢复从可用日期接住同一轮，取消保留原稿。"""
    app,client,_=setup;db=app.state.db;state=adopted(setup)
    sheet=programs.prepare_program_training(db,{'id':state['id']})['sheet']
    paused=programs.control_program(db,state['id'],{'revision':1,'action':'pause'})
    assert paused['current']['date'] is None and paused['status']=='paused'
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':1}).status_code==409
    monkeypatch.setattr(programs,'shanghai_today',lambda:TODAY+timedelta(days=8))
    resumed=programs.control_program(db,state['id'],{'revision':2,'action':'resume'})
    assert resumed['current']['index']==0 and resumed['current']['date']==(TODAY+timedelta(days=8)).isoformat()
    cancelled=programs.control_program(db,state['id'],{'revision':3,'action':'cancel'})
    assert cancelled['status']=='cancelled' and db.get('sheets',sheet['id'])
    assert not db.list('sets')


def test_external_completion_requires_user_attestation_and_source_changes_reopen_same_slot(setup):
    """已导入一组不等于整轮完成；明确声明后推进，更正后重新核对且允许修复原绑定。"""
    app,client,_=setup;db=app.state.db;state=adopted(setup)
    preview=client.post('/api/external-records/preview',json={'source_name':'已核对通用导出.csv','content':f'date,exercise,weight,reps,unit,session\n{TODAY},深蹲,80,8,kg,训练A'}).json()
    accepted=client.post('/api/external-records/confirm',json={'preview_id':preview['preview_id'],'accepted_row_ids':[preview['rows'][0]['row_id']],'default_unit_confirmed':True})
    assert accepted.status_code==200,accepted.text
    session=db.list('external_sessions')[0]
    source=client.get(f"/api/training-program-records/{session['id']}").json()
    payload={'revision':1,'index':0,'context_version':state['context_version'],'external_session_id':session['id'],'source_version':source['source_version'],'complete':False}
    url=f"/api/training-programs/{state['id']}/completion"
    assert client.post(url,json=payload).status_code==422
    assert programs.program_view(db,{'id':state['id']})['current']['index']==0
    assert client.post(url,json={**payload,'complete':True,'index':1}).status_code==409
    programs.prepare_program_training(db,{'id':state['id']})
    assert client.post(url,json={**payload,'complete':True}).status_code==409
    assert not (db.list('training_program_instances')[0].get('external'))
    payload['context_version']=programs.program_view(db,{'id':state['id']})['context_version']
    result=client.post(url,json={**payload,'complete':True});assert result.status_code==200,result.text
    assert result.json()['completed_training_days']==1
    actual=db.list('external_sets')[0];db.update('external_sets',actual['id'],reps=9,revision=2)
    assert programs.program_view(db,{'id':state['id']})['completed_training_days']==0
    assert client.post(url,json={**payload,'complete':True}).status_code==409
    changed=client.get(f"/api/training-program-records/{session['id']}").json()
    payload['context_version']=programs.program_view(db,{'id':state['id']})['context_version']
    assert client.post(url,json={**payload,'complete':True,'source_version':changed['source_version']}).json()['completed_training_days']==1
    assert db.get('external_sets',actual['id'])['reps']==9


def test_adoption_failure_rolls_back_old_replacement_and_new_program(setup,monkeypatch):
    """采用末尾失败不会先关掉旧周期，也不会留下半份新周期。"""
    app,_,identity=setup;db=app.state.db;old=adopted(setup)
    row=candidate(db,identity,key='replace-active',replaces_program_id=old['id'])
    original=db.write
    def fail(conn,kind,key,data):
        """在最后保存采用回执时注入失败，前面写入也须回滚。"""
        if kind=='training_program_proposals' and data.get('status')=='confirmed':raise RuntimeError('atomic failure')
        return original(conn,kind,key,data)
    monkeypatch.setattr(db,'write',fail)
    with pytest.raises(RuntimeError,match='atomic failure'):programs.confirm_program(db,row['id'])
    assert len(db.list('training_programs'))==1 and db.get('training_programs',old['id'])['status']=='active'
    assert programs.program_view(db,{'id':row['id']})['status']=='pending'


@pytest.mark.parametrize('patch',[{'weeks':True},{'weeks':53},{'cycle':[None]},{'cycle':[]},{'cycle':[{'query':'x','id':'y'}]},{'completed':True}])
def test_invalid_input_rejected_before_any_cycle_write(setup,patch):
    """边界值不生成不完整配置，更不能让模型夹带完成权限。"""
    app,_,identity=setup;db=app.state.db
    with pytest.raises(ValueError):candidate(db,identity,**patch)
    assert not db.list('training_program_proposals') and not db.list('training_programs')


def test_program_routes_are_authenticated_and_query_bounds_are_validation_errors(setup):
    """新路由沿用鉴权，错误分页返回422而不是服务异常。"""
    _,client,_=setup;state=adopted(setup)
    assert client.get('/api/training-programs',headers={'X-Access-Token':'invalid'}).status_code==401
    assert client.get(f"/api/training-programs/{state['id']}?limit=999").status_code==422
