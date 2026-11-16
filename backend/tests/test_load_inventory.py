"""可装配性：本人清单绑定、不可用档位、所有候选与执行入口及实际记录保护。"""
from copy import deepcopy

import pytest
from pydantic import ValidationError
from test_progression_deload import assess, set_policy
from test_stage_maintenance import stage
from test_training_progression import app as conversation_app
from test_training_progression import candidate, ready, review, setup_progression
from test_training_progression import client as conversation_client

from fitness_agent.agent_tools import CATALOG, AgentTools
from fitness_agent.training_adjustments import TrainingUpdate, create_update, proposal_status
from fitness_agent.training_progression import LoadInventory, assessment_for_agent
from fitness_agent.training_sheets import clean_setup

app = conversation_app
client = conversation_client


def inventory(weights=(75,80,82.5), **patch):
    """列举明确的kg档位并绑定合成器械，不将清单当作身体适用性结论。"""
    return {'equipment_key':'同一深蹲架和杠铃','weight_basis':'total_including_bar','weights_kg':list(weights),**patch}


def manual(db, sheet, weight, key='inventory-manual-candidate'):
    """走一般调整候选入口，验证模型不能绕过下一次计算器的重量检查。"""
    args=TrainingUpdate(target='sheet',id=sheet['id'],revision=sheet['revision'],reason='按本人要求调整',
        changes=[{'item_id':'squat','weight_kg':weight}])
    return create_update(db,args,key,'本次改为指定重量')


def test_unconfigured_is_explicitly_unverified(client, app):
    """旧规则不隐式启用清单，也不能把已有步长视为已检查器械可用。"""
    _,report=setup_progression(client,app.state.db)
    assert report['status']=='ready' and report['items'][0]['equipment_check']=={'status':'not_configured'}
    projected=assessment_for_agent(report)['items'][0]
    assert projected['equipment_check']=={'status':'not_configured'}
    assert 'load_inventory' not in projected['policy']


@pytest.mark.parametrize('weights,expected', [([75,80,82.5],'ready'),([75,80,85],'needs_input')])
def test_exact_targets_not_nearest_rounding(client, app, weights, expected):
    """器械只有80/85时不能给82.5，也不能自动改为更重的85或伪称重复80。"""
    db=app.state.db
    sheet,_=setup_progression(client,db)
    set_policy(client,sheet,load_inventory=inventory(weights))
    before=deepcopy(db.list('sets')),deepcopy(db.get('sheets',sheet['id']))
    report=assess(client,sheet)
    assert report['status']==expected
    item=report['items'][0]
    if expected=='ready':
        assert item['equipment_check']['status']=='verified'
        assert {t['weight_kg'] for t in item['next_targets']}=={82.5}
        assert candidate(client,sheet,report).status_code==200
    else:
        assert item['equipment_check']['status']=='unavailable'
        assert item['equipment_check']['unavailable_targets']==[
            {'set_index':1,'kind':'working','weight_kg':82.5},{'set_index':2,'kind':'working','weight_kg':82.5}]
        assert not item.get('next_targets') and 'calculation' not in item
        assert candidate(client,sheet,report).status_code==422
    assert before==(db.list('sets'),db.get('sheets',sheet['id']))


@pytest.mark.parametrize('mode,weight',[('repeat',80),('lighter',77.5)])
def test_explicit_fallback_must_also_be_available(client, app, mode, weight):
    """明确选择的保守方案也需匹配清单，不因为叫重复或减轻就跳过检查。"""
    sheet,_=setup_progression(client,app.state.db)
    set_policy(client,sheet,load_inventory=inventory([75,80]))
    report=assess(client,sheet,mode)
    assert report['status']==('ready' if mode=='repeat' else 'needs_input')
    if mode=='repeat':
        assert {t['weight_kg'] for t in report['items'][0]['next_targets']}=={weight}
    else:
        assert report['items'][0]['equipment_check']['unavailable_targets'][0]['weight_kg']==weight


@pytest.mark.parametrize('patch',[{'equipment_key':'另一支杠铃'},{'weight_basis':'per_hand'}])
def test_identity_and_weight_basis_cannot_be_reused(client, app, patch):
    """相同数字不代表相同器械或单手/总重口径；拒绝套用清单。"""
    sheet,_=setup_progression(client,app.state.db)
    set_policy(client,sheet,load_inventory=inventory(**patch))
    report=assess(client,sheet)
    assert report['status']=='needs_input' and report['items'][0]['equipment_check']['status']=='mismatch'
    assert 'next_targets' not in report['items'][0]


@pytest.mark.parametrize('warmup',[None,0,20])
def test_warmup_and_drop_are_checked_not_only_working(client, app, warmup):
    """正式组可用仍不足以放行：热身未知/不可用、递减不可用也需阻止候选。"""
    sheet,_=setup_progression(client,app.state.db)
    rows=[clean_setup(row) for row in sheet['setup']]
    rows[0].update(sets=4,set_targets=[{'kind':'warmup','weight_kg':warmup,'reps':10},
        {'kind':'working','weight_kg':80,'reps':8},{'kind':'working','weight_kg':80,'reps':8},
        {'kind':'drop','weight_kg':79,'reps':10,'drop_parent':3}])
    response=client.put(f"/api/sheets/{sheet['id']}",json={'revision':sheet['revision'],'order':sheet['order'],
        'choices':sheet['choices'],'setup':rows})
    assert response.status_code==200,response.text
    set_policy(client,sheet,load_inventory=inventory([75,80,82.5]))
    report=assess(client,sheet)
    assert report['status']=='needs_input'
    assert [t['set_index'] for t in report['items'][0]['equipment_check']['unavailable_targets']]==[1,4]
    if warmup is not None:
        set_policy(client,sheet,load_inventory=inventory([warmup,75,79,80,82.5]))
        assert assess(client,sheet)['status']=='ready'


def test_maintenance_and_optional_deload_still_check_equipment(client, app):
    """阶段维持不能绕过器械约束；关闭阶段后的自动回退同样需要减轻档位可用。"""
    sheet,_=setup_progression(client,app.state.db,reps=7)
    set_policy(client,sheet,load_inventory=inventory([75,80]),deload_after_sessions=2)
    assert assess(client,sheet)['status']=='needs_input'
    stage(client)
    ready(client)
    report=assess(client,sheet)
    assert report['status']=='ready' and report['items'][0]['decision']=='maintain'
    set_policy(client,sheet,load_inventory=inventory([75,77.5]))
    assert assess(client,sheet)['status']=='needs_input'


def test_unknown_rir_and_changed_source_remain_blocked(client, app):
    """器械通过不是动作或身体放行，不替代实际完整性、RIR和来源版本门禁。"""
    sheet,_=setup_progression(client,app.state.db)
    set_policy(client,sheet,load_inventory=inventory())
    source=assess(client,sheet)['items'][0]['sources'][0]
    assert review(client,sheet,source,minimum_rir=None).status_code==200
    assert assess(client,sheet)['status']=='needs_input'
    repeated=assess(client,sheet,'repeat')
    assert repeated['status']=='ready' and repeated['items'][0]['equipment_check']['status']=='verified'
    assert repeated['items'][0]['warnings']


def test_omission_preserves_null_clears_and_normalized_retries_are_idempotent(client, app):
    """旧客户端省略字段保留清单；关闭必须显式null，排序不会制造额外修订。"""
    sheet,_=setup_progression(client,app.state.db)
    saved=set_policy(client,sheet,load_inventory=inventory([82.5,75,80]))
    assert saved['load_inventory']['weights_kg']==[75,80,82.5]
    unchanged=set_policy(client,sheet,load_inventory=inventory([80,82.5,75]))
    assert unchanged==saved
    preserved=set_policy(client,sheet,minimum_rir=3)
    assert preserved['load_inventory']==saved['load_inventory']
    cleared=set_policy(client,sheet,load_inventory=None)
    assert cleared['load_inventory'] is None and cleared['revision']==preserved['revision']+1
    assert assess(client,sheet)['items'][0]['equipment_check']['status']=='not_configured'


@pytest.mark.parametrize('weights',[[],[80,80],[-1,80],[1001],[True],['80'],[None],[float('nan')],[float('inf')],list(range(129))])
def test_inventory_validation_rejects_bad_weights(weights):
    """拒绝空/重复/越界/非数字与非有限值，不用隐式转换修复本人规则。"""
    with pytest.raises(ValidationError):
        LoadInventory.model_validate(inventory(weights))


def test_model_cannot_set_inventory_or_bypass_with_general_update(client, app):
    """模型一般调整工具也不能给不存在的档位；清单内候选仍可正常提出。"""
    from fastapi import HTTPException

    from fitness_agent.conversation import Message

    db=app.state.db
    sheet,_=setup_progression(client,db)
    set_policy(client,sheet,load_inventory=inventory([75,80,85]))
    assert 'edit_policy' not in CATALOG and 'load_inventory' not in CATALOG
    with pytest.raises(HTTPException) as error:
        AgentTools(db,Message(text='本次试试加重',request_id='inventory-agent-test'),[]).invoke('propose_training_update',{'target':'sheet','id':sheet['id'],
            'revision':sheet['revision'],'changes':[{'item_id':'squat','weight_kg':82.5}],'reason':'试试加重'},'unavailable-update')
    assert error.value.status_code==422
    valid=manual(db,sheet,85)
    assert valid['status']=='pending' and valid['load_inventory_version']
    assert len(db.list('sets'))==4


def test_inventory_change_invalidates_both_candidate_paths(client, app):
    """规则变化后，一般候选和进阶候选都必须重新核对，旧候选不能凭相同训练单版本采用。"""
    db=app.state.db
    sheet,report=setup_progression(client,db)
    before_inventory=manual(db,sheet,82.5)
    set_policy(client,sheet,load_inventory=inventory())
    assert proposal_status(db,before_inventory)=='expired'
    report=assess(client,sheet)
    pending=candidate(client,sheet,report,'inventory-progression-candidate').json()
    set_policy(client,sheet,load_inventory=inventory([75,80,85]))
    assert client.post(f"/api/proposals/{pending['id']}/confirm",json={'revision':pending['revision']}).status_code==409
    assert len(db.list('sets'))==4 and db.get('sheets',sheet['id'])['setup']==sheet['setup']


def test_clear_and_restore_cannot_resurrect_old_general_candidate(client, app):
    """配置前旧候选和已绑定清单的候选，均不能通过清除/恢复相同清单复活。"""
    db=app.state.db
    sheet,_=setup_progression(client,db)
    original=manual(db,sheet,82.5,'inventory-before-ever-configured')
    first=set_policy(client,sheet,load_inventory=inventory())
    assert first['load_inventory_epoch']==1
    assert proposal_status(db,original)=='expired'
    cleared=set_policy(client,sheet,load_inventory=None)
    assert cleared['load_inventory_epoch']==2 and proposal_status(db,original)=='expired'
    set_policy(client,sheet,load_inventory=inventory())
    bound=manual(db,sheet,82.5,'inventory-bound-before-restore')
    set_policy(client,sheet,load_inventory=None)
    restored=set_policy(client,sheet,load_inventory=inventory())
    assert restored['load_inventory_epoch']==5 and proposal_status(db,bound)=='expired'
    assert client.post(f"/api/proposals/{bound['id']}/confirm",json={'revision':bound['revision']}).status_code==409
    current=manual(db,sheet,82.5,'inventory-after-restore')
    set_policy(client,sheet,minimum_rir=3)
    assert proposal_status(db,current)=='pending'


def test_direct_sheet_edits_cannot_bypass_ready_or_start(client, app):
    """本人可以保存待核对草稿，但不可用档位不能通过就绪；就绪后清单变化也阻止开始。"""
    sheet,_=setup_progression(client,app.state.db)
    set_policy(client,sheet,load_inventory=inventory([75,82.5]))
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':sheet['revision']}).status_code==422
    set_policy(client,sheet,load_inventory=inventory([75,80,82.5]))
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':sheet['revision']}).status_code==200
    set_policy(client,sheet,load_inventory=inventory([75,82.5]))
    assert client.post(f"/api/sheets/{sheet['id']}/start",json={'revision':sheet['revision']}).status_code==422
    assert len(app.state.db.list('sets'))==4


def test_active_session_checks_unfinished_groups_without_rewriting_completed(client, app):
    """可用档位变化后只调整剩余组；实际已完成组即使不在新清单中也必须原样保留。"""
    from fastapi import HTTPException

    db=app.state.db
    sheet,_=setup_progression(client,db)
    set_policy(client,sheet,load_inventory=inventory())
    assert client.post(f"/api/sheets/{sheet['id']}/ready",json={'revision':sheet['revision']}).status_code==200
    session=client.post(f"/api/sheets/{sheet['id']}/start",json={'revision':sheet['revision']}).json()
    record=client.post(f"/api/sessions/{session['id']}/proposals",json={'revision':session['revision'],
        'request_id':'inventory-actual-first','set':{'item_id':'squat','set_index':1,'weight_kg':80,'reps':6}}).json()
    response=client.post(f"/api/proposals/{record['id']}/confirm",json={'revision':record['revision']})
    assert response.status_code==200,response.text
    session=db.get('sessions',session['id'])
    owner_sheet=client.post('/api/sheets',json={'plan_id':sheet['plan_id'],'request_id':'inventory-edit-owner-sheet'}).json()
    set_policy(client,owner_sheet,load_inventory=inventory([75]))
    actuals=deepcopy(db.list('sets'))
    targets=deepcopy(session['setup'][0]['set_targets'])
    targets[1]['weight_kg']=82.5
    args={'target':'session','id':session['id'],'revision':session['revision'],'reason':'本次减轻剩余组',
        'changes':[{'item_id':'squat','set_targets':targets}]}
    with pytest.raises(HTTPException) as error:
        create_update(db,TrainingUpdate.model_validate(args),'inventory-session-bad','调整剩余组')
    assert error.value.status_code==422
    targets[1]['weight_kg']=75
    pending=create_update(db,TrainingUpdate.model_validate(args),'inventory-session-good','调整剩余组')
    response=client.post(f"/api/proposals/{pending['id']}/confirm",json={'revision':pending['revision']})
    assert response.status_code==200,response.text
    assert [target['weight_kg'] for target in response.json()['setup'][0]['set_targets']]==[80,75]
    assert db.list('sets')==actuals
