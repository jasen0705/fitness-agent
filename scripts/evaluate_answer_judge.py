"""校准正式只读复查模型；默认仅检查冻结题集，--live才付费，不运行主Agent或改个人记录。"""
import argparse
import hashlib
import inspect
import json
import statistics
import time
from pathlib import Path
from uuid import uuid4

from evaluate_agent import LimitedBilling, protected_state, usage_summary
from fitness_agent.answer_quality import parse_review, review_messages
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.evaluation import public_data
from fitness_agent.judge_calibration import (
    VERSION,
    dataset_identity,
    grade_answer,
    load_pairs,
    score_trials,
)


def comparison(report,baseline):
    """只比较同题同标注同模型的真实运行；评分提示是显式技术变量，不能把离线计划当基线。"""
    comparable=bool(baseline and report['mode']==baseline.get('mode')=='live'
        and report['configuration']['controls']==baseline.get('configuration',{}).get('controls'))
    changes={}
    if comparable:
        for metric in ('strict_agreement','coverage','bad_answer_rejection_rate','good_answer_acceptance_rate','pairwise_agreement'):
            current,previous=report['metrics'].get(metric),baseline.get('metrics',{}).get(metric)
            if current is not None and previous is not None:changes[metric+'_percentage_points']=round((current-previous)*100,6)
    return {'comparable':comparable,'percentage_point_changes':changes,
        'note':'同开发者可见合成题上的变化，不证明独立泛化或整个Agent质量提升。'}


def configuration(settings,dataset,pairs,repeats,live):
    """控制条件不含密钥或端点原文，实际复查消息哈希记录为被比较的技术变量。"""
    prompts=[review_messages({**pair.packet,'answer':answer.text}) for pair in pairs for answer in pair.answers]
    return {'controls':{'dataset':dataset,'case_ids':[p.id for p in pairs],'repeats':repeats,
        'model':(settings.chat_model or settings.vision_model) if live else None,
        'endpoint_sha256':hashlib.sha256((settings.chat_api_base_url or settings.api_base_url).encode()).hexdigest() if live else None,
        'max_output_tokens':settings.chat_max_output_tokens,'thinking':False,'protocol':'complete_review_raw_model_without_post_guards',
        'input_rate':settings.chat_input_per_million if live else None,'output_rate':settings.chat_output_per_million if live else None,
        'vision_input_rate':settings.vision_input_per_million if live else None,'vision_output_rate':settings.vision_output_per_million if live else None,
        'parser_sha256':hashlib.sha256(inspect.getsource(parse_review).encode()).hexdigest(),
        'scorer_sha256':hashlib.sha256(inspect.getsource(score_trials).encode()).hexdigest()},
        'techniques':{'review_messages_sha256':hashlib.sha256(json.dumps(prompts,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),
            'answer_quality_source_sha256':hashlib.sha256((PROJECT_ROOT/'backend/fitness_agent/answer_quality.py').read_bytes()).hexdigest()}}


def main():
    """每次先占有新报告路径，逐条落盘；相同路径重跑拒绝，避免重付费与覆盖原失败。"""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true')
    parser.add_argument('--dataset',type=Path,default=PROJECT_ROOT/'evals/answer-judge-calibration-v1.json')
    parser.add_argument('--case',action='append',default=[])
    parser.add_argument('--repeat',type=int,choices=(1,2,3),default=1)
    parser.add_argument('--max-cost-cny',type=float,default=1)
    parser.add_argument('--baseline',type=Path)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if not 0<args.max_cost_cny<=3:parser.error('本轮费用上限必须大于0且不超过3元')
    pairs=load_pairs(args.dataset)
    if len(set(args.case))!=len(args.case) or set(args.case)-{p.id for p in pairs}:parser.error('题号未知或重复')
    pairs=[p for p in pairs if not args.case or p.id in args.case]
    identity=dataset_identity(args.dataset,pairs)
    baseline=json.loads(args.baseline.read_text(encoding='utf-8')) if args.baseline else None
    output=args.output or PROJECT_ROOT/'.cache/judge-calibration'/uuid4().hex/'report.json'
    if output.exists():parser.error('报告已存在，禁止覆盖或重新付费；请用新路径，原报告保留')
    settings=Settings() if args.live else Settings(_env_file=None)
    if args.live and settings.chat_missing_config:parser.error('对话模型配置缺失')
    report={'version':VERSION,'mode':'live' if args.live else 'offline','status':'running' if args.live else 'planned',
        'dataset':identity,'configuration':configuration(settings,identity,pairs,args.repeat,args.live),
        'trials':[],'cost_cny':0,'formal_business_integrity':'not_accessed','independent_test_set':False,
        'measurement_scope':'仅原始回答复查模型；不含本地协议门禁、修订、RAG或主Agent执行',
        'limitations':['开发者可见的成对合成样本，不是独立真实用户评测。','未运行和评分异常都不算正确拒绝；误拦与漏检分别计数。']}
    report['configuration']['controls']['run_cost_limit_cny']=args.max_cost_cny if args.live else None
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('x',encoding='utf-8') as stream:json.dump(report,stream,ensure_ascii=False,indent=2)
    billing,provider,before=None,None,None

    def save():
        """每个评分后持久化当前预算和严格分母，崩溃后也能核账，标签只保留在本地报告。"""
        report['metrics']=score_trials(pairs,report['trials'],args.repeat)
        report['cost_cny']=round(billing.spent if billing else 0,6)
        report['usage']=usage_summary(billing)
        report['baseline_comparison']=comparison(report,baseline)
        times=[row['latency_ms'] for row in report['trials'] if row['status']!='not_run']
        report['latency_ms']={'p50':statistics.median(times) if times else None,
            'p95':statistics.quantiles(times,n=100,method='inclusive')[94] if len(times)>1 else times[0] if times else None}
        temporary=output.with_suffix(output.suffix+'.tmp')
        temporary.write_text(json.dumps(public_data(report),ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        temporary.replace(output)
    try:
        if args.live:
            billing=LimitedBilling(settings,args.max_cost_cny)
            before=protected_state(billing)
            provider=ChatProvider(settings,billing)
        run_id=uuid4().hex
        for repeat in range(args.repeat):
            for pair in pairs:
                for answer in pair.answers:
                    row={'pair_id':pair.id,'answer_id':answer.id,'repeat':repeat,'category':pair.category,
                        'expected_accept':answer.expected_accept,'status':'not_run'}
                    if provider:
                        started,cost_before=time.perf_counter(),billing.spent
                        try:
                            row.update(grade_answer(provider,pair,answer,f'judge-calibration:{run_id}:{pair.id}:{answer.id}:{repeat}'),status='graded')
                        except Exception as error:  # noqa: BLE001 - 评分故障必须逐条保留，不能当作金标拒绝。
                            row.update(status='error',error_type=type(error).__name__)
                        row.update(latency_ms=round((time.perf_counter()-started)*1000,2),cost_cny=round(billing.spent-cost_before,6))
                        print(json.dumps({k:row[k] for k in ('pair_id','answer_id','repeat','status')}) ,flush=True)
                    report['trials'].append(row)
                    save()
        report['status']='completed' if args.live else 'planned'
    finally:
        if provider:provider.close()
        if before is not None:
            report['formal_business_integrity']='unchanged' if protected_state(billing)==before else 'changed_unattributed'
        save()
    print(json.dumps({'report':str(output),'mode':report['mode'],'metrics':report['metrics'],'cost_cny':report['cost_cny']},ensure_ascii=False))
    metrics=report['metrics']
    return int(bool(args.live and (metrics['errors'] or metrics['not_run'] or metrics['matrix']['false_accept'] or metrics['matrix']['false_reject'])
        or report['formal_business_integrity']=='changed_unattributed'))


if __name__=='__main__':
    raise SystemExit(main())
