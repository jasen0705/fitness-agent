"""本人阶段维持真正约束计算；期限、撤销、版本与原始实际记录独立验收。"""
from copy import deepcopy
from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_progression_deload import assess, set_policy
from test_training_progression import app as conversation_app
from test_training_progression import candidate, ready, review, setup_progression
from test_training_progression import client as conversation_client

from fitness_agent import memory, training_progression
from fitness_agent.agent_tools import CATALOG
from fitness_agent.memory import MemoryProposal
from fitness_agent.training_analytics import shanghai_today
from fitness_agent.training_progression import assessment_for_agent

app = conversation_app
client = conversation_client


def stage(client, *, enabled=True, scope="stage", expires_on=None):
    """使用本人正式接口保存原话并确认，维持用途由额外的本人操作开启。"""
    quote = "接下来两周先维持"
    response = client.post('/api/memories',json={'content':quote,'source_quote':quote,'scope':scope,
        'expires_on':(expires_on or shanghai_today()+timedelta(days=13)).isoformat() if scope=='stage' else None})
    assert response.status_code==200,response.text
    row = response.json()
    response = client.post(f"/api/memories/{row['id']}/confirm")
    assert response.status_code==200,response.text
    if enabled:
        response = purpose(client,row,maintain_load=True)
        assert response.status_code==200,response.text
    return response.json()


def purpose(client, row, **patch):
    """默认保留参与安排，携带当前修订号以测试旧页面和幂等保护。"""
    return client.put(f"/api/memories/{row['id']}/planning-use",json={
        'revision':row.get('planning_revision',0),'use_for_planning':True,**patch})


def test_narrative_does_not_enable_rule(client, app):
    """原话候选和确认仅提供上下文，不能由模型文字隐式开启长期计算设置。"""
    sheet,_ = setup_progression(client,app.state.db)
    row = stage(client,enabled=False)
    ready(client)
    report = assess(client,sheet)
    assert not row.get('maintain_load') and 'maintenance' not in report
    assert report['items'][0]['decision']=='increase_weight'


@pytest.mark.parametrize('reps',[12,10,7])
def test_stage_overrides_both_increases_and_auto_deload(client, app, reps):
    """同一设置覆盖加重、加次数和自动回退，但不改变实际组、长期规则或当前训练单。"""
    db = app.state.db
    sheet,_ = setup_progression(client,db,reps=reps)
    set_policy(client,sheet,deload_after_sessions=2)
    before = deepcopy(db.list('sets')),deepcopy(db.get('sheets',sheet['id'])),deepcopy(db.list('progression_policies'))
    row = stage(client)
    assert assess(client,sheet)['status']=='needs_input'
    ready(client)
    report = assess(client,sheet)
    assert report['status']=='ready' and report['items'][0]['decision']=='maintain'
    assert [(t['weight_kg'],t['reps']) for t in report['items'][0]['next_targets']]==[(80,reps)]*2
    assert report['maintenance']==[{'memory_id':row['id'],'expires_on':row['expires_on'],
        'planning_revision':1,'source_quote':row['source_quote']}]
    assert assessment_for_agent(report)['maintenance']==report['maintenance']
    assert before==(db.list('sets'),db.get('sheets',sheet['id']),db.list('progression_policies'))
    pending = candidate(client,sheet,report)
    assert pending.status_code==200,pending.text
    assert db.get('proposals',pending.json()['id'])['status']=='pending'


@pytest.mark.parametrize('mode,decision,weight',[('repeat','repeat',80),('lighter','lighter',77.5)])
def test_explicit_conservative_modes_still_work(client, app, mode, decision, weight):
    """阶段维持不是禁止本人减轻的锁；显式repeat也仍保留原含义。"""
    sheet,_ = setup_progression(client,app.state.db)
    stage(client)
    ready(client)
    item = assess(client,sheet,mode)['items'][0]
    assert item['decision']==decision and {t['weight_kg'] for t in item['next_targets']}=={weight}


@pytest.mark.parametrize('barrier',['unknown_rir','unknown_technique','discomfort','source_changed','readiness'])
def test_maintenance_does_not_bypass_evidence_or_readiness(client, app, barrier):
    """维持仍须完整核对，不把阶段设置冒充当日正常、RIR或动作质量。"""
    db = app.state.db
    sheet,_ = setup_progression(client,db)
    stage(client)
    ready(client)
    source = assess(client,sheet)['items'][0]['sources'][0]
    if barrier=='source_changed':
        db.update('sets',source['records'][0]['id'],reps=9)
    elif barrier=='readiness':
        state = client.get('/api/training-readiness').json()
        assert client.put('/api/training-readiness',json={'revision':state['revision'],'status':'discomfort',
            'context_version':state['current_context_version']}).status_code==200
    else:
        patch = {'unknown_rir':{'minimum_rir':None},'unknown_technique':{'technique_ok':None},
                 'discomfort':{'symptoms':'discomfort'}}[barrier]
        assert review(client,sheet,source,**patch).status_code==200
    report = assess(client,sheet)
    assert report['status']=='needs_input' and not report['items'][0].get('next_targets')
    assert candidate(client,sheet,report).status_code==422


def test_rule_change_invalidates_preexisting_candidate(client, app):
    """旧加重候选即使在重新报告正常后也不可采用，必须按维持设置重新生成。"""
    db = app.state.db
    sheet,report = setup_progression(client,db)
    old = candidate(client,sheet,report).json()
    stage(client)
    ready(client)
    assert client.post(f"/api/proposals/{old['id']}/confirm",json={'revision':old['revision']}).status_code==409
    current = assess(client,sheet)
    new = candidate(client,sheet,current,'new-maintenance-candidate').json()
    adopted = client.post(f"/api/proposals/{new['id']}/confirm",json={'revision':new['revision']})
    assert adopted.status_code==200,adopted.text
    assert adopted.json()['setup'][0]['weight_kg']==80 and len(db.list('sets'))==4


@pytest.mark.parametrize('operation',['disable','reference','revoke','expiry'])
def test_end_of_stage_requires_reassessment_and_invalidates_candidate(client, app, monkeypatch, operation):
    """阶段结束不追赶进度：新状态核对前阻断，之后最多按当前规则增加一步。"""
    sheet,_ = setup_progression(client,app.state.db)
    today = shanghai_today()
    row = stage(client,expires_on=today)
    ready(client)
    report = assess(client,sheet)
    old = candidate(client,sheet,report).json()
    assert report['maintenance'][0]['expires_on']==today.isoformat()
    if operation=='expiry':
        tomorrow = today+timedelta(days=1)
        monkeypatch.setattr(memory,'_today',lambda:tomorrow)
        monkeypatch.setattr(training_progression,'shanghai_today',lambda:tomorrow)
    elif operation=='revoke':
        assert client.post(f"/api/memories/{row['id']}/revoke").status_code==200
    else:
        response = purpose(client,row,**({'maintain_load':False} if operation=='disable' else {'use_for_planning':False}))
        assert response.status_code==200,response.text
        assert response.json()['maintain_load'] is False
    assert assess(client,sheet)['status']=='needs_input'
    ready(client)
    current = assess(client,sheet)
    assert current['status']=='ready' and 'maintenance' not in current
    item = current['items'][0]
    assert item['decision']=='increase_weight' and item['calculation']['weight_delta_kg']==2.5
    assert client.post(f"/api/proposals/{old['id']}/confirm",json={'revision':old['revision']}).status_code==409


def test_maintain_flag_is_owner_only_strict_versioned_and_audited(client, app):
    """用途切换不改原话；旧客户端省略字段不会清除规则，幂等重试不增加审计。"""
    row = stage(client)
    db = app.state.db
    assert purpose(client,row).json()==row
    assert len(db.list('memory_planning_revisions'))==1
    for invalid in ('true',1,[],{}):
        assert purpose(client,row,maintain_load=invalid).status_code==422
    assert purpose(client,row,revision=0,maintain_load=False).status_code==409
    disabled = purpose(client,row,maintain_load=False).json()
    assert disabled['planning_revision']==2 and disabled['content']==row['content']
    audit = db.get('memory_planning_revisions',row['id']+':2')
    assert audit['before_maintain_load'] is True and audit['after_maintain_load'] is False
    assert audit['before'] is True and audit['after'] is True
    assert 'set_memory_planning_use' not in CATALOG and 'maintain_load' not in CATALOG
    with pytest.raises(ValidationError):
        MemoryProposal(content='先维持',source_quote='先维持',scope='stage',expires_on=row['expires_on'],maintain_load=True)
    from fastapi.testclient import TestClient

    with TestClient(app) as anonymous:
        assert anonymous.put(f"/api/memories/{row['id']}/planning-use",json={
            'revision':2,'use_for_planning':True,'maintain_load':True}).status_code==401


@pytest.mark.parametrize('scope',['long_term','session'])
def test_non_stage_memory_cannot_become_maintenance(client, app, scope):
    """长期或当次原话不能绕过明确结束日期的阶段限定。"""
    if scope=='session':
        from fitness_agent.conversation import Message

        quote = '本次先维持'
        row = memory.propose_memory(app.state.db,Message(text=quote,request_id='session-maintain'),
            {'content':quote,'source_quote':quote,'scope':scope},'session-maintain')
        row = client.post(f"/api/memories/{row['id']}/confirm").json()
    else:
        row = stage(client,enabled=False,scope=scope)
    assert purpose(client,row,maintain_load=True).status_code==422


def test_reference_memory_cannot_silently_keep_or_enable_rule(client):
    """改为参考会关闭维持；恢复安排用途也不会暗中重新启用。"""
    row = stage(client)
    assert purpose(client,row,use_for_planning=False,maintain_load=True).status_code==422
    reference = purpose(client,row,use_for_planning=False).json()
    restored = purpose(client,reference).json()
    assert restored['maintain_load'] is False


def test_pending_memory_cannot_enable_maintenance(client):
    """只有确认原话后本人才可启用阶段设置，候选保持无效。"""
    quote = '本周先维持'
    row = client.post('/api/memories',json={'content':quote,'source_quote':quote,'scope':'stage',
        'expires_on':shanghai_today().isoformat()}).json()
    assert purpose(client,row,maintain_load=True).status_code==409


def test_overlapping_stages_and_restart_keep_remaining_rule(client, app):
    """关闭一个阶段不会解除另一个；重开数据库仍读取已持久化设置和出处。"""
    from fitness_agent.db import Database

    sheet,_ = setup_progression(client,app.state.db)
    first = stage(client)
    second = stage(client)
    ready(client)
    assert len(assess(client,sheet)['maintenance'])==2
    assert purpose(client,first,maintain_load=False).status_code==200
    ready(client)
    reopened = Database(app.state.db.path)
    report = training_progression.assess_next_training(reopened,{'id':sheet['id']})
    assert report['items'][0]['decision']=='maintain'
    assert [row['memory_id'] for row in report['maintenance']]==[second['id']]


def test_rag_preserves_owner_rule_and_invalidates_old_source(client, app):
    """相同原话的维持用途可检索；关闭后原摘录版本失效，不能冒充当前授权。"""
    from fitness_agent.conversation import Message
    from fitness_agent.retrieval import search_evidence

    row = stage(client)
    query = {'query':'接下来两周先维持','collections':['memories']}
    body = Message(text='查询维持阶段',request_id='maintenance-rag-test')
    before = search_evidence(app.state.db,body,query)['items'][0]
    assert before['metadata']['maintain_load'] is True
    assert purpose(client,row,maintain_load=False).status_code==200
    after = search_evidence(app.state.db,body,query)['items'][0]
    assert not after['metadata'].get('maintain_load') and after['source_version']!=before['source_version']
