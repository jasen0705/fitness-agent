"""意图对照逐维计分、报告防覆盖与中断留证；所有费用和模型响应都是隔离替身。"""
import importlib.util
import json
from copy import deepcopy

import pytest

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.intent_evaluation import METRICS_VERSION, cases, score_predictions
from fitness_agent.jev_intents import INTENTS


@pytest.fixture
def evaluator(monkeypatch):
    """加载用户实际CLI，脚本依赖从既有scripts目录查找，不执行其main。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT/'scripts'))
    spec=importlib.util.spec_from_file_location('intent_benchmark_cli',PROJECT_ROOT/'scripts/evaluate_intents.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_provider(evaluator,tmp_path,monkeypatch,*,interrupt=None,failure=None):
    """仅替换远端预测，保留真实隔离SQLite费用账本和评分代码。"""
    settings=Settings(_env_file=None,data_dir=tmp_path/'billing',jev_cost_per_call=.01)
    monkeypatch.setattr(evaluator,'Settings',lambda:settings)
    class Predictor:
        """不使用金标生成预测；每题返回全否，暴露真实评分差异。"""
        def __init__(self,settings,billing):
            """保存本次隔离账本与调用计数。"""
            self.billing,self.calls=billing,0

        def analyze(self,body,threshold):
            """模拟已计费后中断或故障，报告必须记录实际费用及未完成题号。"""
            self.calls+=1
            key=f'synthetic-{self.calls}'
            self.billing.reserve_cost(key,.01)
            self.billing.settle_cost(key,.005,{'synthetic':True})
            if self.calls==interrupt:
                raise KeyboardInterrupt
            if self.calls==failure:
                raise ValueError('test-secret-should-not-leak')
            return {'status':'classified','labels':dict.fromkeys(INTENTS,'no'),'probabilities':{},'execution_authorized':False,'model':'fixture'}
    monkeypatch.setattr(evaluator,'JevIntentAnalyzer',Predictor)


def test_laya_component_mode_uses_isolated_billing_and_shared_scorer(evaluator, tmp_path, monkeypatch):
    """只扩展提供商选择，不把本地组件实验连到正式业务库；替身仍暴露全否漏报。"""
    install_provider(evaluator, tmp_path, monkeypatch)
    monkeypatch.setattr(evaluator, 'IntentAnalyzer', lambda settings, billing, provider: evaluator.JevIntentAnalyzer(settings, billing))
    output = tmp_path / 'laya-component.json'
    assert evaluator.main(['--live', '--provider', 'laya', '--limit', '3', '--output', str(output)]) == 0
    report = json.loads(output.read_text(encoding='utf-8'))
    assert list(report['runs']) == ['laya']
    assert report['runs']['laya']['metrics']['positive_recall'] == 0
    assert (tmp_path / 'laya-component-billing/app.sqlite3').is_file()
    assert not (tmp_path / 'billing/app.sqlite3').exists()


def test_per_dimension_exposes_false_positive_abstention_and_failure():
    """record误报与未知分别计数，不能被其他八维的正确否标签遮住。"""
    rows=cases()[:3]
    predictions=[{'id':row['id'],'status':'classified','labels':{key:'yes' if value else 'no'
        for key,value in row['expected'].items()}} for row in rows]
    predictions[0]['labels']['record']='uncertain'
    predictions[1]['labels']['record']='yes'
    result=score_predictions(rows,predictions)
    record=result['per_dimension']['record']
    assert {key:record[key] for key in ('tp','fp','fn','tn','uncertain','correct','decided')} == {
        'tp':0,'fp':1,'fn':1,'tn':1,'uncertain':1,'correct':1,'decided':2}
    assert record['false_positive_rate']==.5 and record['recall']==0 and record['precision']==0
    assert record['coverage']==2/3 and record['label_accuracy']==1/3
    assert sum(row['correct'] for row in result['per_dimension'].values())==result['correct']
    failed=deepcopy(predictions)
    failed[2].update(status='unavailable',labels={})
    metric=score_predictions(rows,failed)['per_dimension']['record']
    assert metric['uncertain']==2 and metric['decided']==1 and metric['correct']==0


def test_offline_all_groups_are_disjoint_unverified_and_never_overwrite(evaluator,tmp_path,monkeypatch):
    """24题只是机制检查，开发/保留组16+8明确；重复路径在任何调用之前失败。"""
    def forbidden():
        """离线模式和已有报告均不应读取真实配置。"""
        raise AssertionError('must not load real configuration')
    monkeypatch.setattr(evaluator,'Settings',forbidden)
    output=tmp_path/'report.json'
    arguments=['--split','all','--limit','24','--output',str(output)]
    assert evaluator.main(arguments)==0
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['status']=='completed' and report['model_quality']=='unverified' and report['cost_cny']==0
    assert report['samples']==24 and report['metrics_version']==METRICS_VERSION
    assert list(report['case_splits'].values()).count('development')==16
    assert list(report['case_splits'].values()).count('holdout')==8
    original=output.read_bytes()
    with pytest.raises(SystemExit):evaluator.main(arguments)
    assert output.read_bytes()==original


def test_live_fixture_scores_separate_groups_without_claiming_gold_accuracy(evaluator,tmp_path,monkeypatch):
    """真实CLI控制流使用全否替身，分组指标仍揭示漏掉全部正意图，不报告模型质量成功。"""
    install_provider(evaluator,tmp_path,monkeypatch)
    output=tmp_path/'report.json'
    assert evaluator.main(['--live','--provider','jev','--split','all','--limit','24','--output',str(output)])==0
    report=json.loads(output.read_text(encoding='utf-8'))
    run=report['runs']['jev']
    assert report['status']=='completed' and report['cost_cny']==.12 and report['formal_business_integrity']=='unchanged'
    assert run['completed_samples']==24 and run['metrics_scope']=='complete_selected_cases'
    assert run['metrics']['dimensions']==216 and run['metrics']['positive_recall']==0
    assert run['by_split']['development']['samples']==16 and run['by_split']['holdout']['samples']==8
    assert report['inflight'] is None and 'jev_api_key' not in report['configuration']


def test_interrupt_preserves_completed_predictions_inflight_and_cost(evaluator,tmp_path,monkeypatch):
    """第二题已计费后被中断，第一题、第二题定位和全部费用仍可回读。"""
    install_provider(evaluator,tmp_path,monkeypatch,interrupt=2)
    output=tmp_path/'interrupted.json'
    with pytest.raises(KeyboardInterrupt):
        evaluator.main(['--live','--provider','jev','--limit','3','--output',str(output)])
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['status']=='interrupted' and report['cost_cny']==.01
    assert len(report['runs']['jev']['predictions'])==1
    assert report['inflight']=={'provider':'jev','case_id':cases()[1]['id']}


def test_scoring_error_keeps_raw_paid_result_without_stale_metrics(evaluator,tmp_path,monkeypatch):
    """评分失败不吞掉已完成预测，也不沿用之前指标冒充完整评分。"""
    install_provider(evaluator,tmp_path,monkeypatch)
    def fail(*args):
        """模拟计分代码故障，不能触发重复模型调用。"""
        raise RuntimeError('synthetic scoring failure')
    monkeypatch.setattr(evaluator,'score_predictions',fail)
    output=tmp_path/'scoring.json'
    with pytest.raises(RuntimeError):
        evaluator.main(['--live','--provider','jev','--limit','1','--output',str(output)])
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['cost_cny']==.005 and len(report['runs']['jev']['predictions'])==1
    assert report['runs']['jev']['metrics'] is None and report['runs']['jev']['metrics_scope']=='pending_scoring'


def test_provider_error_is_penalized_without_remote_body_or_key(evaluator,tmp_path,monkeypatch):
    """故障样本计入分母与未知，不泄露异常原文或变成正确标签。"""
    install_provider(evaluator,tmp_path,monkeypatch,failure=2)
    output=tmp_path/'failure.json'
    assert evaluator.main(['--live','--provider','jev','--limit','3','--output',str(output)])==1
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['runs']['jev']['metrics']['failed_samples']==1 and report['cost_cny']==.015
    assert report['runs']['jev']['predictions'][1]['error_type']=='ValueError'
    assert 'test-secret-should-not-leak' not in output.read_text(encoding='utf-8')


def test_failed_atomic_write_keeps_previous_json(evaluator,tmp_path,monkeypatch):
    """临时文件写坏也不能把已发布报告截成半个JSON。"""
    output=tmp_path/'atomic.json'
    output.write_text('{"previous":true}',encoding='utf-8')
    def fail(value,handle,**kwargs):
        """模拟写入中断，只损坏尚未发布的临时文件。"""
        handle.write('{broken')
        raise OSError('synthetic disk failure')
    monkeypatch.setattr(evaluator.json,'dump',fail)
    with pytest.raises(OSError):evaluator.save_report(output,{'next':True})
    assert json.loads(output.read_text(encoding='utf-8'))=={'previous':True}


def test_jev_intent_estimates_do_not_hide_llm_reported_tokens(evaluator,tmp_path):
    """JEV试用估算单列，不能被当作缺失LLM token而抹掉同轮真实token。"""
    settings=Settings(_env_file=None,data_dir=tmp_path/'billing')
    billing=evaluator.LimitedBilling(settings,.2)
    for key,amount,usage in (
        ('jev',0,{'kind':'jev_intent','estimated':True}),
        ('review',.01,{'kind':'jev_query_review','estimated':True}),
        ('llm',.001,{'estimated':False,'prompt_tokens':10,'completion_tokens':20}),
    ):
        billing.reserve_cost(key,amount)
        billing.settle_cost(key,amount,usage)
    result=evaluator.usage_summary(billing)
    assert result['reported_prompt_tokens']==10 and result['reported_completion_tokens']==20
    assert result['usage_errors']==0 and result['tokenized_records']==1
    assert result['jev_intent_records']==1 and result['jev_intent_estimated_cny']==0
    assert result['jev_query_review_records']==1 and result['jev_query_review_estimated_cny']==.01
