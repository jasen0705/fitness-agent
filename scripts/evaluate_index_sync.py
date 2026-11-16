"""一年合成语料的索引复用对照：相同数据库、查询与排序，比较全扫与当前实现。"""
import argparse
import hashlib
import importlib.util
import json
import math
import shutil
import statistics
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from fitness_agent import retrieval
from fitness_agent.conversation import Message
from fitness_agent.db import Database, encode
from fitness_agent.personal_records import MealRecord


def seed(db):
    """只在新建隔离库写365天有效合成原话/反馈/餐食及资料；日期、编号与内容固定。"""
    start=date(2025,10,21)
    with db.transaction() as conn:
        for n in range(365):
            day=(start+timedelta(days=n)).isoformat()
            for number in range(3):
                identity=f'dialogue-{n:03}-{number}'
                db.write(conn,'chat_turns',identity,{'id':identity,'thread_id':'sync-benchmark','status':'completed',
                    'created_at':day+'T08:00:00Z','text':f'坐姿划船那次换绳索的原因是器械占用；第{n}天记录{number}，没有填写相对强度。',
                    'card':{'type':'answer','text':'助手文本不应作为原话索引'}})
                meal=MealRecord(event_date=day,meal='dinner',items=[{'name':'合成鸡胸肉','grams':100,
                    'protein_per_100g':20,'carbs_per_100g':1,'fat_per_100g':2,'estimated':False,'nutrition_source':'合成标签'}],
                    notes=f'蛋白晚餐备注第{n}天第{number}份，所有数字仅为合成。').model_dump(mode='json')
                identity=f'meal-{n:03}-{number}'
                conn.execute('INSERT INTO personal_records VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(
                    identity,'local','meal',day,encode(meal),encode(meal),meal['notes'],identity,1,
                    day+'T08:00:00Z',day+'T08:00:00Z',None))
            identity=f'training-{n:03}'
            db.write(conn,'sessions',identity,{'id':identity,'status':'completed','created_at':day+'T08:00:00Z',
                'plan_title':'合成训练反馈','feedback':f'坐姿划船器械占用，完成记录另查；第{n}天不是强度结论。'})
        for n in range(100):
            identity=f'memory-{n:03}'
            db.write(conn,'memories',identity,{'id':identity,'content':f'出差阶段偏好原话第{n}条',
                'source_quote':f'出差阶段偏好原话第{n}条','scope':'long_term','status':'active',
                'created_at':'2026-01-01T08:00:00Z','expires_on':None,'context':None})
            identity=f'exercise-{n:03}'
            db.write(conn,'exercises',identity,{'id':identity,'name':f'坐姿划船资料{n}',
                'variant':'合成变式','notes':'器械资料仅供检索，不是个人处方。'})


def business_hash(db):
    """只比较业务实体与个人原始记录；派生索引允许更新，不能借性能测试改正式数据。"""
    with db.connect() as conn:
        rows=[tuple(row) for row in conn.execute('SELECT * FROM entities ORDER BY kind,id')]
        rows.extend(tuple(row) for row in conn.execute('SELECT * FROM personal_records ORDER BY id'))
    return hashlib.sha256(encode(rows).encode()).hexdigest()


def main(argv=None):
    """冻结同输入组件对照；任何结果差异、原始数据变更或撤权失效均失败，不报告模型效果。"""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline',type=Path,required=True,help='已冻结的旧retrieval.py源码')
    parser.add_argument('--output',type=Path,required=True,help='新报告路径，拒绝覆盖')
    args=parser.parse_args(argv)
    if not args.baseline.is_file() or args.output.exists():
        parser.error('基线文件必须存在，输出报告必须尚不存在')
    work=args.output.with_suffix('')
    work.mkdir(parents=True,exist_ok=False)
    baseline_path=work/'baseline-retrieval.py'
    shutil.copy2(args.baseline,baseline_path)
    spec=importlib.util.spec_from_file_location('fitness_agent._index_sync_baseline',baseline_path)
    baseline=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=baseline
    spec.loader.exec_module(baseline)
    template=Database(work/'template.sqlite3')
    seed(template)
    before=business_hash(template)
    modules={'baseline':baseline,'current':retrieval}
    databases={}
    for arm in modules:
        target=work/(arm+'.sqlite3')
        with template.connect() as source,Database(target).connect() as destination:
            source.backup(destination)
        databases[arm]=Database(target)
        assert business_hash(databases[arm])==before
    queries=[{'query':q,'start_date':'2025-10-21','end_date':'2026-10-20'}
             for q in ['坐姿划船原因','蛋白晚餐','出差阶段']]
    body=Message(text='检索合成的一年记录',request_id='index-sync-benchmark',thread_id='sync-benchmark')
    controls={'dataset':'index-sync-365days-v1','business_sha256':before,'source_documents':2755,
        'queries':queries,'repeats':7,'order':'alternate baseline/current each repeat','new_network_calls':0,
        'baseline_sha256':hashlib.sha256(baseline_path.read_bytes()).hexdigest(),
        'current_sha256':hashlib.sha256(Path(retrieval.__file__).read_bytes()).hexdigest(),
        'shared_db_code_sha256':hashlib.sha256(Path(sys.modules['fitness_agent.db'].__file__).read_bytes()).hexdigest()}
    (work/'protocol.json').write_text(json.dumps(controls,ensure_ascii=False,indent=2),encoding='utf-8')
    times={key:[] for key in modules}
    scans={key:0 for key in modules}
    originals={key:module.collect_sources for key,module in modules.items()}
    observed={}
    initial_query_ms={}
    try:
        for arm,module in modules.items():
            def collect(conn,arm=arm):
                """真实执行原始SQL并计数，不用固定响应代替检索结果。"""
                scans[arm]+=1
                return originals[arm](conn)
            module.collect_sources=collect
            observed[arm]=[]
            for query in queries:
                start=time.perf_counter()
                observed[arm].append(module.search_evidence(databases[arm],body,query))
                if len(observed[arm])==1:
                    initial_query_ms[arm]=(time.perf_counter()-start)*1000
            assert observed[arm][0]['index']['documents']==controls['source_documents']
        assert observed['baseline']==observed['current'],'预热检索结果不同'
        scans={key:0 for key in modules}
        for repeat in range(7):
            for arm in (('baseline','current') if repeat%2==0 else ('current','baseline')):
                for index,query in enumerate(queries):
                    start=time.perf_counter()
                    result=modules[arm].search_evidence(databases[arm],body,query)
                    times[arm].append((time.perf_counter()-start)*1000)
                    expected={**observed[arm][index],'index':{**observed[arm][index]['index'],'changed':0}}
                    assert result==expected,'相同数据上的命中/原文/版本/排序发生变化'
        warm_scans=dict(scans)
        assert warm_scans=={'baseline':21,'current':0},warm_scans
        for arm,db in databases.items():
            assert business_hash(db)==before
            item=observed[arm][1]['items'][0]
            assert item['collection']=='personal_notes'
            with db.transaction() as conn:
                conn.execute("UPDATE personal_records SET payload=json_set(payload,'$.use_for_planning',json('false')) WHERE id=?",(item['source_id'],))
            assert all(hit['source_id']!=item['source_id'] for hit in modules[arm].search_evidence(db,body,queries[1])['items'])
            from fastapi import HTTPException

            try:
                modules[arm].read_evidence(db,body,{'id':item['id']})
            except HTTPException as error:
                assert error.status_code==404
            else:
                raise AssertionError('撤权后仍可读取旧来源')
    finally:
        for arm,module in modules.items():module.collect_sources=originals[arm]
    metrics={arm:{'samples':len(values),'p50_ms':statistics.median(values),'p95_ms':sorted(values)[math.ceil(.95*len(values))-1],
        'initial_index_query_ms':initial_query_ms[arm],
        'source_scans':warm_scans[arm]} for arm,values in times.items()}
    reduction=(1-metrics['current']['p50_ms']/metrics['baseline']['p50_ms'])*100
    report={'status':'passed','controls':controls,'metrics':metrics,'warm_query_p50_reduction_percent':reduction,
        'identical_results':True,'business_unchanged_during_measurement':True,'revocation_and_source_click_verified':True,
        'synthetic_only':True,'real_model_called':False,'agent_end_to_end_speedup_established':False,'cost_cny':0}
    with args.output.open('x',encoding='utf-8') as handle:json.dump(report,handle,ensure_ascii=False,indent=2)
    print(json.dumps({'status':'passed','metrics':metrics,'warm_query_p50_reduction_percent':reduction,'cost_cny':0}))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
