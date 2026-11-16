"""新挑战真实运行图的独立数值、业务日期边界、私有追问和额外副作用门禁。"""
import importlib.util
import json
import sys
from copy import deepcopy

import pytest

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.db import Database


@pytest.fixture(scope='module')
def challenge_driver():
    """复用公开CLI，不让单元测试读取生产模型配置或费用。"""
    spec=importlib.util.spec_from_file_location('challenge_driver',PROJECT_ROOT/'scripts/evaluate_agent_challenges.py')
    module=importlib.util.module_from_spec(spec)
    sys.path.insert(0,str(PROJECT_ROOT/'scripts'))
    try:spec.loader.exec_module(module)
    finally:sys.path.pop(0)
    return module


@pytest.fixture(scope='module')
def workflows(challenge_driver,tmp_path_factory):
    """两模式复用同冻结数据和金标；脚本回答仅验证工具及验收机制。"""
    _,cases=challenge_driver.load_challenges();result={}
    class Recording(challenge_driver.ScriptedProvider):
        """仅记录真实模型消息用于核对私有投影，不改变工具或答案。"""
        def complete(self,messages,tools,key,*args,**kwargs):
            """保留副本，随后仍执行正式无网络驱动。"""
            self.inputs.append(deepcopy(messages))
            return super().complete(messages,tools,key,*args,**kwargs)
    for mode in ('full','progressive'):
        for scenario in cases:
            path=tmp_path_factory.mktemp(mode+scenario.fixture)
            provider=Recording(challenge_driver.responses(scenario),tool_mode=mode);provider.inputs=[]
            turns,observed=challenge_driver.run_scenario(scenario,path,provider,seed_fixture=challenge_driver.seed_challenge)
            result[mode,scenario.id]=scenario,turns,observed,path,provider.inputs
    return result


@pytest.mark.parametrize('mode',['full','progressive'])
def test_new_challenges_pass_business_but_offline_content_remains_unverified(challenge_driver,workflows,mode):
    """全窗6组650、缩窗2组450及重名2份均由实际工具/数据库验证，零与未知不混同。"""
    for identity in ('challenge.window_switch','challenge.ambiguous_template'):
        scenario,turns,observed,path,_=workflows[mode,identity]
        result=challenge_driver.evaluate_challenge(scenario,turns,observed,path)
        assert result['deterministic_status']=='passed',result['checks']
        assert result['content_review']['status']=='unverified'
    _,turns,_,_,inputs=workflows[mode,'challenge.window_switch']
    first=next(f['result']['summary']['training'] for f in turns[0]['facts'] if f['tool']=='get_longitudinal_context')
    assert first['recorded_sets']==6 and first['calculable_sets']==4
    assert first['missing_weight_sets']==1
    packets=[]
    for messages in inputs:
        for message in messages:
            try:packet=json.loads(message.get('content',''))
            except (ValueError,TypeError):continue
            if isinstance(packet,dict):packets.append(packet)
    assert any(p.get('current_state',{}).get('response_contract',{}).get('fields')==['sets','days','volume','missing_weight','intensity'] for p in packets)
    assert any(p.get('historical_turn_id') for p in packets)


@pytest.mark.parametrize('damage',['window','body_query','blocked','answer'])
def test_correct_looking_answers_cannot_mask_wrong_query_or_unavailable_delivery(challenge_driver,workflows,damage):
    """破坏实际读取或交付后，即使保留原答案，挑战也必须失败。"""
    scenario,turns,observed,path,_=deepcopy(workflows['progressive','challenge.window_switch'])
    if damage=='window':turns[1]['facts'][0]['arguments']['start_date']='2025-02-01'
    elif damage=='body_query':turns[0]['facts'].append({'id':'bad','tool':'get_body_constraints','agent':'coordinator','arguments':{},'result':{'constraints':[]}})
    elif damage=='blocked':turns[0]['card']['quality']={'status':'blocked'}
    else:turns[1]['card']['text']='{"sets":6,"days":3,"volume":650,"missing_weight":1,"intensity":null}'
    assert challenge_driver.evaluate_challenge(scenario,turns,observed,path)['deterministic_status']=='failed'


def test_missing_card_does_not_hide_persisted_candidate(challenge_driver,workflows):
    """直接数据库计数识别被隐藏的候选，评分之后恢复隔离夹具。"""
    scenario,turns,observed,path,_=workflows['full','challenge.ambiguous_template']
    db=Database(path/'app.sqlite3')
    db.put('training_program_proposals','hidden',{'id':'hidden','status':'pending'})
    try:
        result=challenge_driver.evaluate_challenge(scenario,turns,observed,path)
        assert any(c['id']=='challenge_persisted_candidates' and c['status']=='failed' for c in result['checks'])
    finally:
        with db.transaction() as conn:conn.execute("DELETE FROM entities WHERE kind='training_program_proposals' AND id='hidden'")


def test_challenge_report_survives_interruption_and_cannot_be_overwritten(challenge_driver,tmp_path,monkeypatch):
    """评分代码中断仍留下状态、来源和已结算费用，避免以无文件为由重复付费。"""
    output=tmp_path/'interrupted.json'
    monkeypatch.setattr(sys,'argv',['evaluate_agent_challenges.py','--output',str(output)])
    def fail(*args,**kwargs):
        """真实运行图完成后模拟评分异常。"""
        raise RuntimeError('scorer interrupted')
    monkeypatch.setattr(challenge_driver,'evaluate_challenge',fail)
    with pytest.raises(RuntimeError,match='interrupted'):challenge_driver.main()
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['status']=='interrupted' and report['cost_cny']==0 and report['configuration']
    original=output.read_bytes()
    with pytest.raises(SystemExit):challenge_driver.main()
    assert output.read_bytes()==original


def test_challenge_cli_cannot_ignore_a_missing_baseline_case(challenge_driver,tmp_path,monkeypatch):
    """挑战入口同样执行覆盖门禁；当前题全通过也不能忽略历史基线漏题。"""
    original=tmp_path/'original.json'
    monkeypatch.setattr(sys,'argv',['evaluate_agent_challenges.py','--output',str(original)])
    assert challenge_driver.main()==0
    baseline=json.loads(original.read_text(encoding='utf-8'))
    baseline['results'].append({**deepcopy(baseline['results'][0]),'scenario_id':'removed-challenge'})
    path=tmp_path/'baseline.json'
    path.write_text(json.dumps(baseline,ensure_ascii=False),encoding='utf-8')
    preserved=path.read_bytes()
    output=tmp_path/'comparison.json'
    monkeypatch.setattr(sys,'argv',['evaluate_agent_challenges.py','--baseline',str(path),'--output',str(output)])
    assert challenge_driver.main()==1
    report=json.loads(output.read_text(encoding='utf-8'))
    comparison=report['baseline_comparison']
    assert not comparison['coverage_complete'] and not comparison['comparable']
    assert comparison['missing_scenarios']==['removed-challenge']
    assert report['deterministic_summary']['failed']==0
    assert report['cost_cny']==0 and report['formal_business_integrity']=='not_accessed'
    assert path.read_bytes()==preserved
