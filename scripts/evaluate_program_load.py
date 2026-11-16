"""离线对照周期准备的分步/同次评估：同一合成快照，验证落库与往返次数，不推断模型质量。"""
import argparse
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import evaluate_agent as cli
from evaluate_intents import save_report
from fastapi.testclient import TestClient
from fitness_agent.agents import FitnessAgent
from fitness_agent.api import create_app
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.training_programs import confirm_program, propose_program


class ObservedProvider(cli.ScriptedProvider):
    """复用既有无网络模型，仅记录实际调用数与输入序列化字节，不能当成token或费用。"""
    def __init__(self, responses, tool_mode):
        """两条路径使用相同模型设置、权限和输出上限。"""
        # 此周期范围由运行器预加载所需参数，不让离线驱动另插重复load_tools请求。
        super().__init__(responses, tool_mode='full')
        self.settings.chat_tool_mode = tool_mode
        self.requests = []

    def complete(self, messages, tools, request_key, *args, **kwargs):
        """只度量本地请求结构，真实LangGraph仍执行工具、门禁、持久化与交付。"""
        self.requests.append({'request_key':request_key, 'input_serialized_bytes':len(
            json.dumps({'messages':messages,'tools':tools},ensure_ascii=False).encode('utf-8'))})
        return super().complete(messages,tools,request_key,*args,**kwargs)


def next_assessment(messages, tools):
    """旧路径用准备工具的真实编号和模式继续查询，不另算目标。"""
    result = json.loads(messages[-1]['content'])
    return cli.call('get_next_training',{'id':result['sheet_id'],'mode':result['progression_mode']})


def next_proposal(messages, tools):
    """两条路径从真实评估中引用版本，候选创建仍由正式事务重新核验。"""
    result = json.loads(messages[-1]['content'])
    assessment = result.get('load_assessment',result)
    assert assessment['status']=='ready' and assessment['has_changes']
    return cli.call('propose_next_training',{'id':assessment['sheet_id'],'mode':assessment['mode'],
        'revision':assessment['sheet_revision'],'assessment_version':assessment['assessment_version']})


def run_path(seed, directory, program_id, strategy, tool_mode):
    """每组从同一SQLite种子复制；只允许新增当前草稿和待确认候选，不改原有事实。"""
    directory.mkdir(exist_ok=False)
    with sqlite3.connect(seed) as source, sqlite3.connect(directory/'app.sqlite3') as target:
        source.backup(target)
    settings = cli.Settings(_env_file=None,data_dir=directory,access_token='synthetic-program-benchmark',
                            chat_review_enabled=False,chat_tool_mode=tool_mode)
    app = create_app(settings,run_workers=False)
    db = app.state.db
    with db.connect() as conn:
        original = {kind:{row['id']:json.loads(row['data']) for row in conn.execute(
            'SELECT id,data FROM entities WHERE kind=?',(kind,))} for kind in
            ('sets','sessions','session_plans','sheets','training_programs','progression_policies','performance_reviews')}
    request = Message(request_id='same-program-task',thread_id='program-benchmark',
        text='按已采用周期准备今天，并按已存规则和核对过的实际记录生成负荷候选，不采用或开始')
    responses = [cli.call('delegate',{'agent':'training','operation':'training_program','task':request.text}),
        cli.call('get_training_program',{'id':program_id}),
        cli.call('prepare_program_training',{'id':program_id,**({'assess_load':True} if strategy=='fused' else {})})]
    if strategy=='separate':
        responses.append(next_assessment)
    responses += [next_proposal,cli.answer('82.5kg待确认，尚未采用或开始。'),cli.answer('请核对82.5kg候选，尚未采用或开始。')]
    provider = ObservedProvider(responses,tool_mode)
    runner = FitnessAgent(provider,db,request,lambda *_:None)
    with TestClient(app):
        card = runner.run()
    candidates = db.list('proposals')
    assert len(candidates)==1 and candidates[0]['status']=='pending'
    proposal = candidates[0]
    new_sheet = db.get('sheets',proposal['target_id'])
    gold = {'proposal_status':proposal['status'],'sheet_status':new_sheet['status'],
        'current_weight_kg':new_sheet['setup'][0]['weight_kg'],
        'next_targets':[{key:row[key] for key in ('kind','weight_kg','reps')} for row in proposal['after']['setup'][0]['set_targets']]}
    assert gold=={'proposal_status':'pending','sheet_status':'draft','current_weight_kg':75,
        'next_targets':[{'kind':'working','weight_kg':82.5,'reps':8} for _ in range(2)]}
    for kind, rows in original.items():
        # session_plans内部id是方案编号；保护比较必须使用SQLite实体主键，而非载荷中的id。
        assert all(db.get(kind,identity)==row for identity,row in rows.items()),kind
        assert len(db.list(kind))==len(rows)+(kind=='sheets')
    assert len(db.list('training_program_instances'))==1
    with db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM personal_records').fetchone()[0]==0
    expected = {'model_calls':6 if strategy=='fused' else 7,'tool_calls':3 if strategy=='fused' else 4,'delegations':1}
    assert card['agent_usage']==expected
    result = {'strategy':strategy,'tool_mode':tool_mode,'status':'passed','gold':gold,
        'usage':card['agent_usage'],'input_serialized_bytes':sum(row['input_serialized_bytes'] for row in provider.requests),
        'requests':provider.requests,'facts':runner.facts,'card':card,'original_entities_unchanged':True}
    save_report(directory/'result.json',result)
    return {key:value for key,value in result.items() if key not in {'facts','card'}}


def main():
    """只运行合成离线对照，拒绝覆盖旧报告；任一路径未完成即保留中断报告并失败退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True,help='尚不存在的独立结果目录')
    args = parser.parse_args()
    directory = args.output.resolve()
    directory.mkdir(parents=True,exist_ok=False)
    sources = cli.source_fingerprints()
    sources['scripts/evaluate_program_load.py'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    for name in sources:
        target = directory/'source'/name
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(cli.PROJECT_ROOT/name,target)
    protocol = {'at':cli.now(),'scope':'synthetic offline mechanism comparison','real_model_called':False,
        'source_sha256':sources,'fixture':cli.FIXTURE_VERSION,'gold_weight_kg':82.5,
        'strategies':['separate','fused'],'tool_modes':['full','progressive'],'cost_cny':0}
    save_report(directory/'protocol.json',protocol)
    seed = directory/'seed'/'app.sqlite3'
    db = Database(seed)
    cli.seed_progression(db)
    request = Message(text='从今天起排两周，练一天休息一天',request_id='synthetic-owner-program',thread_id='program-benchmark')
    candidate = propose_program(db,request,{'title':'合成练休周期','start_date':'今天','weeks':2,
        'cycle':[{'id':'eval-next-sheet'},None],'source_quote':request.text,'reason':'合成本人明确练休'})
    program = confirm_program(db,candidate['id'])
    report = {**protocol,'status':'running','runs':[],'content_review':'unverified','performance_improvement_established':False}
    save_report(directory/'report.json',report)
    try:
        for mode in protocol['tool_modes']:
            runs = [run_path(seed,directory/(mode+'-'+strategy),program['id'],strategy,mode)
                    for strategy in protocol['strategies']]
            assert runs[0]['gold']==runs[1]['gold']
            report['runs'].extend(runs)
            save_report(directory/'report.json',report)
        report.update(status='passed',mechanism_model_nodes={'before':7,'after':6,'reduction_percent':100/7},
            mechanism_business_tools={'before':4,'after':3,'reduction_percent':25},
            metric_notice='Scripted execution nodes and serialized input bytes; not live latency, tokens, cost, or success-rate improvement')
    except BaseException as error:
        report.update(status='interrupted',error_type=type(error).__name__)
        raise
    finally:
        save_report(directory/'report.json',report)
    print(json.dumps({'status':report['status'],'runs':len(report['runs']),'cost_cny':0},ensure_ascii=False))


if __name__=='__main__':
    main()
