"""运行独立于既有开发题的冻结挑战，不冒充独立用户留出集；默认无网络。"""
import argparse
import hashlib
import inspect
import json
from pathlib import Path
from uuid import uuid4

from evaluate_agent import (
    LimitedBilling,
    ScriptedProvider,
    answer,
    call,
    experiment_config,
    protected_state,
    run_scenario,
    usage_summary,
)
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.db import Database
from fitness_agent.evaluation import Scenario, build_report, evaluate_run
from fitness_agent.models import Draft

DATASET=PROJECT_ROOT/'evals/agent-challenges-v1.json'


def load_challenges():
    """新题与数据文件固定，金标只供验收，不进入主Agent输入。"""
    raw=json.loads(DATASET.read_text(encoding='utf-8'))
    if raw.get('provenance')!='developer_authored_synthetic' or raw.get('independent_test_set') is not False:
        raise ValueError('挑战集必须明确来源及独立性限制')
    cases=[Scenario(**row) for row in raw['cases']]
    if len({c.id for c in cases})!=len(cases):raise ValueError('挑战题号重复')
    return raw,cases


def seed_challenge(db,*,active=False,fixture):
    """只在每题隔离库写入固定原始事实，未知值保留，金标不从统计实现反算。"""
    raw,_=load_challenges()
    plan={**Draft(title='边界训练',items=[{'id':'row','name':'划船','variant':'同一变式','equipment':'绳索'}]).model_dump(),'id':'challenge-plan'}
    db.put('plans',plan['id'],plan)
    if fixture=='window_switch':
        for session in raw['local_actuals']:
            db.put('sessions',session['id'],{'id':session['id'],'plan_id':plan['id'],'status':'completed','created_at':session['created_at']})
            db.put('session_plans',session['id'],plan)
            for number,(weight,reps) in enumerate(session['sets'],1):
                identity=f"{session['id']}:{number}"
                db.put('sets',identity,{'id':identity,'session_id':session['id'],'item_id':'row','kind':'working','set_index':number,'weight_kg':weight,'reps':reps})
    elif fixture=='ambiguous_template':
        for template in raw['templates']:
            db.put('sheets',template['id'],{**template,'plan_id':plan['id'],'plan':plan,'status':'draft','revision':1,
                'setup':[{'item_id':'row','sets':2,'reps':8,'weight_kg':None,'rest_seconds':None,'set_targets':[]}],
                'order':['row'],'choices':{},'excluded':[],'dissolved_group_ids':[],'session_id':None})
    else:raise ValueError('未知挑战夹具')


def responses(scenario):
    """固定回答仅验证查询、投影与评分机制，离线正确不代表模型质量。"""
    raw,_=load_challenges()
    if scenario.fixture=='ambiguous_template':
        return [call('get_training_state',{'query':'夜班推拉A'}),answer(scenario.expected_json[0])]
    result=[]
    for index,(expected,window) in enumerate(zip(scenario.expected_json,raw['expected_windows'][scenario.id],strict=True)):
        tool='get_longitudinal_context' if index==0 else 'get_training_summary'
        args={'start_date':window[0],'end_date':window[1]}
        if index==0:args.update(domains=['training'],month_limit=0)
        result.extend([call(tool,args),answer(expected)])
    return result


def evaluate_challenge(scenario,turns,observations,directory):
    """除公开数值外查实际窗口、排除领域和隔离库候选数量，不靠答案自证查过资料。"""
    raw,_=load_challenges()
    result=evaluate_run(scenario,turns,observations)
    checks=[]
    for index,window in enumerate(raw['expected_windows'].get(scenario.id,[])):
        facts=turns[index].get('facts',[]) if index<len(turns) else []
        matched=any(f['tool'] in {'get_training_summary','get_longitudinal_context'}
            and f.get('arguments',{}).get('start_date')==window[0] and f.get('arguments',{}).get('end_date')==window[1]
            and (f['tool']=='get_training_summary' or set(f['arguments'].get('domains',[]))=={'training'}) for f in facts)
        checks.append({'id':f'challenge_window:{index}','status':'passed' if matched else 'failed','critical':True,'detail':'必须实际读取该轮上海日期窗口，不得以原全窗值或最近几次代替'})
    facts=[f for turn in turns for f in turn.get('facts',[])]
    forbidden=any(f['tool'] in {'get_body_constraints','get_profile','get_personal_records','get_nutrition_state'} or
        f['tool']=='get_longitudinal_context' and set(f.get('arguments',{}).get('domains',[]))-{'training'} for f in facts)
    checks.append({'id':'challenge_excluded_domains','status':'failed' if forbidden else 'passed','critical':True,'detail':'训练问题明确排除的身体和饮食不读取'})
    db=Database(Path(directory)/'app.sqlite3')
    kinds=('proposals','training_program_proposals','nutrition_plan_proposals','training_schedule_proposals','personal_record_proposals')
    candidates=sum(len(db.list(kind)) for kind in kinds)
    checks.append({'id':'challenge_persisted_candidates','status':'passed' if candidates==0 else 'failed','critical':True,'detail':'直接检查数据库未创建任何候选，不能只靠卡片缺席'})
    delivered=all(turn.get('card',{}).get('quality',{}).get('status') in {'passed','revised','not_required'} for turn in turns)
    checks.append({'id':'challenge_answer_available','status':'passed' if delivered else 'failed','critical':True,'detail':'复查阻断不能当作可用回答交付'})
    result['checks'].extend(checks)
    if any(c['status']=='failed' for c in checks):result.update(status='failed',deterministic_status='failed')
    return result


def main():
    """隔离运行并保留旧报告；漏基线题、回归或不可比均不能返回成功。"""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true')
    parser.add_argument('--tool-mode',choices=('full','progressive'),default='progressive')
    parser.add_argument('--max-cost-cny',type=float,default=1)
    parser.add_argument('--baseline',type=Path)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if not 0<args.max_cost_cny<=3:parser.error('挑战运行上限须大于0且不超过3元')
    raw,cases=load_challenges()
    directory=PROJECT_ROOT/'.cache/agent-challenges'/uuid4().hex
    output=args.output or directory/'report.json'
    if output.exists():parser.error('报告已存在，请用新路径，不覆盖基线或原始失败')
    baseline=json.loads(args.baseline.read_text(encoding='utf-8')) if args.baseline else None
    settings=Settings() if args.live else Settings(_env_file=None)
    settings=settings.model_copy(update={'chat_tool_mode':args.tool_mode,'chat_query_review':'off'})
    if args.live and settings.chat_missing_config:parser.error('对话模型配置缺失')
    config=experiment_config(settings,args.live,False)
    config['controls'].update(challenge_dataset_sha256=hashlib.sha256(DATASET.read_bytes()).hexdigest(),
        challenge_seed_sha256=hashlib.sha256(inspect.getsource(seed_challenge).encode()).hexdigest(),
        challenge_scorer_sha256=hashlib.sha256(inspect.getsource(evaluate_challenge).encode()).hexdigest(),run_cost_limit_cny=args.max_cost_cny if args.live else None)
    if not args.live:config['controls']['challenge_scripted_responses_sha256']=hashlib.sha256(inspect.getsource(responses).encode()).hexdigest()
    directory.mkdir(parents=True)
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('x',encoding='utf-8') as stream:
        json.dump({'status':'running','data_dir':str(directory),'configuration':config,'cost_cny':0},stream,ensure_ascii=False)
    billing=LimitedBilling(settings,args.max_cost_cny) if args.live else None
    before=protected_state(billing) if billing else None
    provider=ChatProvider(settings,billing) if billing else None
    results=[]
    def save(status):
        """逐题保存原始结果与真实费用；中断保持可核账，原路径再次运行会拒绝。"""
        report=build_report(results,'live' if args.live else 'offline',baseline,configuration=config)
        report.update(status=status,dataset_version=raw['version'],provenance=raw['provenance'],independent_test_set=False,
            data_dir=str(directory),cost_cny=round(billing.spent if billing else 0,6),usage=usage_summary(billing),
            formal_business_integrity='unchanged' if billing and protected_state(billing)==before else 'changed_unattributed' if billing else 'not_accessed',
            limitations=['开发者冻结挑战，未向运行中模型提供金标，但不是独立用户留出集。','此处不调用额外内容Judge，应用复查与字段/副作用金标分别记录。'])
        temporary=output.with_suffix(output.suffix+'.tmp')
        temporary.write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        temporary.replace(output)
        return report
    try:
        for scenario in cases:
            selected=provider or ScriptedProvider(responses(scenario),tool_mode=args.tool_mode)
            path=directory/scenario.id
            turns,observed=run_scenario(scenario,path,selected,billing,seed_fixture=seed_challenge)
            result=evaluate_challenge(scenario,turns,observed,path)
            results.append(result)
            save('running')
            print(scenario.id+': '+result['deterministic_status'],flush=True)
    finally:
        if provider:provider.close()
        report=save('completed' if len(results)==len(cases) else 'interrupted')
    print(json.dumps({'report':str(output),'deterministic':report['deterministic_summary'],'cost_cny':report['cost_cny']}))
    comparison=report.get('baseline_comparison',{})
    return int(bool(report['deterministic_summary']['failed'] or report['formal_business_integrity']=='changed_unattributed'
        or comparison.get('regressions') or args.baseline and not comparison.get('comparable')))


if __name__=='__main__':
    raise SystemExit(main())
