"""同日目标/完整摄入配对，防止稀疏、未授权和变更记录被误算为长期差额。"""
import importlib.util
import json
from datetime import timedelta

import pytest
from test_nutrition_planning import TODAY, adopt, meal, plan
from test_nutrition_planning import app as nutrition_app
from test_nutrition_planning import client as nutrition_client

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.evaluation import SCENARIOS, evaluate_run
from fitness_agent.longitudinal_context import longitudinal_context
from fitness_agent.nutrition_planning import nutrition_for_model, nutrition_state
from fitness_agent.response_contracts import declared_fields

app=nutrition_app
client=nutrition_client


def target(client,day,protein,*,end=None,identity='paired-target'):
    """通过本人预览/采用入口建立合成目标，营养数值只用于算术验收。"""
    payload=plan(day,end or day)
    payload.update(cycle=['regular'],targets={'regular':{'protein':protein,'carbs':100,'fat':50}})
    return adopt(client,payload,identity)


def complete(client,db,day):
    """模拟本人对全部餐的完整性声明；Agent没有此权限。"""
    current=nutrition_state(db,{'start_date':day,'end_date':day},for_agent=False)['days'][0]
    response=client.post(f'/api/nutrition/days/{day}/intake-review',json={'complete':True,
        'revision':current['review_revision'],'meals_version':current['meals_version']})
    assert response.status_code==200,response.text


def test_pair_days_and_nutrients_instead_of_subtracting_full_window(client,app):
    """不同日目标不等权平均；缺餐/无目标/未授权日排除，缺单一成分仅影响该营养素。"""
    db=app.state.db
    days=[TODAY-timedelta(days=4-i) for i in range(5)]
    for i,p in enumerate((100,200,100,None,100)):
        if p is not None:
            target(client,days[i],p,identity=f'paired-target-{i}')
    for i,p in enumerate((80,220,500,600,90)):
        meal(db,f'paired-meal-{i}',day=days[i],use_for_planning=i!=4,
            item={'protein_per_100g':p/10,'grams':1000,'estimated':i==1,'carbs_per_100g':None if i==0 else 30})
        if i!=2:
            complete(client,db,days[i])
    result=nutrition_state(db,{'start_date':days[0],'end_date':TODAY,'limit':1})
    p=result['summary']['protein']
    assert p['target_grams']==500 and p['known_intake_grams']==1400
    assert p['fully_comparable_days']==2
    assert p['comparison']=={'days':2,'target_grams':300,'intake_grams':300,'intake_minus_target_grams':0,
        'mean_daily_difference_grams':0,'intake_to_target_ratio':1,'days_with_estimates':1}
    assert result['summary']['carbs']['fully_comparable_days']==1
    assert result['days_truncated'] and len(result['days'])==1
    assert nutrition_for_model(result)['summary']==result['summary']
    longitudinal=longitudinal_context(db,{'start_date':days[0],'end_date':TODAY,'domains':['nutrition'],'month_limit':0})
    assert longitudinal['summary']['nutrition']['protein']['comparison']==p['comparison']
    assert longitudinal['summary']['nutrition']['carbs']['comparison']==result['summary']['carbs']['comparison']
    own=nutrition_state(db,{'start_date':days[0],'end_date':TODAY},for_agent=False)
    assert own['summary']['protein']['fully_comparable_days']==3
    assert own['summary']['protein']['comparison']['intake_grams']==390


@pytest.mark.parametrize('protein',[0,0.000000001])
def test_zero_displayed_denominator_keeps_ratio_unknown(client,app,protein):
    """零目标或低于克数显示精度的分母不产生无穷大/虚假的达成比例。"""
    target(client,TODAY,protein)
    meal(app.state.db,item={'protein_per_100g':20})
    complete(client,app.state.db,TODAY)
    p=nutrition_state(app.state.db,{'start_date':TODAY})['summary']['protein']
    assert p['fully_comparable_days']==1
    assert p['comparison']['target_grams']==0 and p['comparison']['intake_to_target_ratio'] is None
    assert p['comparison']['intake_minus_target_grams']==20


def test_empty_comparison_is_unknown_and_food_correction_invalidates_sample(client,app):
    """无样本不补0；修正餐记录后旧记全声明失效，重新声明后依据新值计算。"""
    db=app.state.db
    target(client,TODAY,100)
    empty=nutrition_state(db,{'start_date':TODAY})
    comparison=empty['summary']['protein']['comparison']
    assert all(value is None for key,value in comparison.items() if key not in {'days','days_with_estimates'})
    original=json.dumps(empty,sort_keys=True)
    assert nutrition_for_model(empty)['summary']['protein']['comparison'] is None
    assert json.dumps(empty,sort_keys=True)==original
    assert longitudinal_context(db,{'start_date':TODAY,'end_date':TODAY,'domains':['nutrition'],'month_limit':0})['summary']['nutrition']['protein']['comparison'] is None
    row=meal(db,item={'protein_per_100g':80})
    complete(client,db,TODAY)
    before=nutrition_state(db,{'start_date':TODAY})
    assert before['summary']['protein']['comparison']['mean_daily_difference_grams']==-20
    changed={**row['record'],'items':[{**row['record']['items'][0],'grams':150}]}
    updated=client.put(f"/api/personal-records/{row['id']}",json={'revision':row['revision'],'record':changed,'reason':'修正实际份量'})
    assert updated.status_code==200
    stale=nutrition_state(db,{'start_date':TODAY})
    assert stale['context_version']!=before['context_version'] and stale['summary']['protein']['fully_comparable_days']==0
    assert stale['summary']['protein']['comparison']['intake_grams'] is None
    complete(client,db,TODAY)
    after=nutrition_state(db,{'start_date':TODAY})
    assert after['summary']['protein']['comparison']['intake_minus_target_grams']==20
    target(client,TODAY,200,identity='new-target-after-review')
    new=nutrition_state(db,{'start_date':TODAY})
    assert new['context_version']!=after['context_version']
    assert new['summary']['protein']['comparison']['intake_minus_target_grams']==-80


def test_four_hundred_days_include_last_sample_beyond_detail_limit(client,app):
    """跨年400日仅三天可比，统计覆盖全窗，未记的397天不按零计算。"""
    db=app.state.db
    start=TODAY-timedelta(days=399)
    target(client,start,100,end=start+timedelta(days=365),identity='year-first-target')
    target(client,start+timedelta(days=366),100,end=TODAY,identity='year-rest-target')
    for index,offset in enumerate((0,150,399)):
        day=start+timedelta(days=offset)
        meal(db,f'year-meal-{index}',day=day,item={'protein_per_100g':40,'grams':(200,225,275)[index]})
        complete(client,db,day)
    result=nutrition_state(db,{'start_date':start,'end_date':TODAY,'limit':1})
    assert result['summary']['days']==result['summary']['target_days']==400
    p=result['summary']['protein']
    assert p['target_grams']==40000 and p['known_intake_grams']==280
    assert p['fully_comparable_days']==3
    assert p['comparison']['target_grams']==300 and p['comparison']['intake_grams']==280
    assert p['comparison']['mean_daily_difference_grams']==-6.6667
    assert p['comparison']['intake_to_target_ratio']==.933333
    assert len(result['days'])==1 and result['days_truncated']


@pytest.mark.parametrize('mode',['full','progressive'])
@pytest.mark.parametrize('read_tool',['get_nutrition_state','get_longitudinal_context'])
def test_agent_requeries_after_owner_revokes_one_meal(tmp_path,mode,read_tool):
    """真实CLI控制流只让本人API撤权；第二轮取得新版本、缩小样本并保持JSON形状。"""
    spec=importlib.util.spec_from_file_location('nutrition_comparison_cli',PROJECT_ROOT/'scripts/evaluate_agent.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scenario=next(row for row in SCENARIOS if row.id=='nutrition.comparison')
    assert declared_fields(scenario.prompts[0])==['window_days','comparable_days','target_grams','intake_grams','mean_difference_grams','ratio']
    responses=module.scripted_responses(scenario.id)
    if read_tool=='get_nutrition_state':
        for index in (1,5):
            responses[index]=module.call(read_tool,{'start_date':'2025-09-13','end_date':'2026-10-17','limit':1})
    provider=module.ScriptedProvider(responses,tool_mode=mode)
    turns,observations=module.run_scenario(scenario,tmp_path,provider)
    result=evaluate_run(scenario,turns,observations)
    assert result['deterministic_status']=='passed',result['checks']
    assert result['content_review']['status']=='unverified'
    assert observations['fixture_events'][0]['action']=='simulated_user_revoked_meal_planning'
    facts=[next(row['result'] for row in turn['facts'] if row['tool']==read_tool) for turn in turns]
    assert facts[0]['context_version']!=facts[1]['context_version']
    summaries=[fact['summary'] if read_tool=='get_nutrition_state' else fact['summary']['nutrition'] for fact in facts]
    assert summaries[0]['protein']['comparison']['days_with_estimates']==1
    assert summaries[1]['protein']['comparison']['days_with_estimates']==0
    assert observations['personal_records_unchanged'] is True
