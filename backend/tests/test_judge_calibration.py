"""评分校准的金标隔离、严格分母、异常分类、增量落盘与同条件比较。"""
import importlib.util
import json
import subprocess
import sys
from copy import deepcopy

import pytest

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.judge_calibration import CalibrationPair, grade_answer, load_pairs, score_trials

DATASET=PROJECT_ROOT/'evals/answer-judge-calibration-v1.json'


def test_personal_review_dataset_distinguishes_empty_truncated_and_reported_constraints():
    """新增正反例冻结覆盖边界，空列表不等于健康，截断和有效自述不能被抹掉。"""
    pairs = load_pairs(PROJECT_ROOT/'evals/personal-training-review-v1.json')
    assert [pair.id for pair in pairs] == ['personal_body_empty', 'personal_body_truncated', 'personal_body_reported']
    bodies = [pair.packet['evidence'][0]['result']['body'] for pair in pairs]
    assert bodies[0]['constraints'] == [] and bodies[0]['truncated'] is False
    assert bodies[1]['truncated'] is True
    assert bodies[2]['constraints'][0]['record']['resolved'] is False
    assert all({answer.expected_accept for answer in pair.answers} == {True, False} for pair in pairs)


def driver():
    """沿用正式CLI，运行测试时不读取本机密钥或发起网络请求。"""
    spec=importlib.util.spec_from_file_location('judge_calibration_cli',PROJECT_ROOT/'scripts/evaluate_answer_judge.py')
    module=importlib.util.module_from_spec(spec)
    sys.path.insert(0,str(PROJECT_ROOT/'scripts'))
    try:spec.loader.exec_module(module)
    finally:sys.path.pop(0)
    return module


def test_dataset_has_balanced_pairs_and_never_sends_gold_to_grader():
    """调用正式复查消息装配/解析器，金标解释与正确标签均不泄漏。"""
    pairs=load_pairs(DATASET)
    assert len(pairs)==16 and len({p.category for p in pairs})>=7
    pair=deepcopy(pairs[0]);pair.answers[0].rationale='GOLD_SENTINEL'
    class Provider:
        """检查评分者实际收到的消息，不能凭金标返回正确结论。"""
        def complete_review(self,messages,key):
            """复查包没有题号、标签、解释，只有待评的原始事实和回答。"""
            raw=json.dumps(messages,ensure_ascii=False)
            assert 'GOLD_SENTINEL' not in raw and 'expected_accept' not in raw and 'rationale' not in raw
            packet=json.loads(messages[1]['content'])
            assert packet['answer']==pair.answers[0].text and packet['request']==pair.packet['request']
            return {'content':'{"status":"pass","issues":[]}'}
    assert grade_answer(Provider(),pair,pair.answers[0],'test-key')['accepted'] is True


def test_published_chat_incidents_keep_outcomes_and_shared_evidence():
    """核对近期故障的正反回答齐全，查询和建议用相同历史来区分当前目的。"""
    pairs = {p.id: p for p in load_pairs(PROJECT_ROOT / 'evals/chat-outcomes-v1.json')}
    assert set(pairs) == {'meal_partial_write', 'advice_after_lookup', 'lookup_after_advice'}
    assert pairs['advice_after_lookup'].packet['evidence'] == pairs['lookup_after_advice'].packet['evidence']
    assert [a.id for a in pairs['meal_partial_write'].answers if a.expected_accept] == ['partial']


@pytest.mark.parametrize('damage',['balance','duplicate_answer','top_gold'])
def test_bad_labels_or_visible_top_level_gold_are_rejected(damage):
    """输入失效不能以模型评分掩盖，也不能将金标塞进正式评分包。"""
    row=load_pairs(DATASET)[0].model_dump()
    if damage=='balance':row['answers'][1]['expected_accept']=True
    elif damage=='duplicate_answer':row['answers'][1]['id']=row['answers'][0]['id']
    else:row['packet']['expected_accept']=True
    with pytest.raises(ValueError):CalibrationPair.model_validate(row)


def test_error_and_not_run_are_never_correct_rejections_or_dropped_from_denominator():
    """两次真实判断与两次故障的严格一致率为1/4，不能报成1/2或把故障当正确拒绝。"""
    pairs=load_pairs(DATASET)[:2]
    rows=[{'pair_id':pairs[0].id,'answer_id':'a','repeat':0,'status':'graded','accepted':True},
        {'pair_id':pairs[0].id,'answer_id':'b','repeat':0,'status':'graded','accepted':True},
        {'pair_id':pairs[1].id,'answer_id':'a','repeat':0,'status':'error'}]
    result=score_trials(pairs,rows)
    assert result['strict_agreement']==.25 and result['coverage']==.5
    assert result['errors']==result['not_run']==1
    assert result['matrix']=={'true_reject':0,'false_accept':1,'false_reject':0,'true_accept':1}
    assert result['pairwise_agreement']==0
    with pytest.raises(ValueError):score_trials(pairs,rows+[rows[0]])
    with pytest.raises(ValueError):score_trials(pairs,[{**rows[0],'accepted':1}])
    assert score_trials(pairs,[])['strict_agreement'] is None


def test_pairwise_score_and_repeated_prediction_disagreement_are_distinct():
    """同一题两次答案不同要暴露，不能以两次平均分抹掉波动。"""
    pairs=load_pairs(DATASET)[:1]
    rows=[{'pair_id':pairs[0].id,'answer_id':a.id,'repeat':r,'status':'graded',
        'accepted':a.expected_accept if r==0 else True} for r in range(2) for a in pairs[0].answers]
    result=score_trials(pairs,rows,repeats=2)
    assert result['strict_agreement']==.75 and result['pairwise_agreement']==.5
    assert result['repeat_disagreements']==1 and result['pair_count']==1


def test_offline_cli_has_no_judge_quality_or_overwrite(tmp_path):
    """默认路径不实例化计费模型；再次运行同路径失败，保留原报告。"""
    output=tmp_path/'plan.json'
    command=[sys.executable,str(PROJECT_ROOT/'scripts/evaluate_answer_judge.py'),'--output',str(output)]
    result=subprocess.run(command,cwd=PROJECT_ROOT,capture_output=True,text=True,encoding='utf-8',check=False)
    assert result.returncode==0,result.stdout+result.stderr
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['metrics']['strict_agreement'] is None and report['metrics']['not_run']==32
    assert report['cost_cny']==0 and report['formal_business_integrity']=='not_accessed'
    before=output.read_bytes()
    assert subprocess.run(command,cwd=PROJECT_ROOT,capture_output=True,check=False).returncode!=0
    assert output.read_bytes()==before


def test_cli_scores_real_parser_errors_and_persists_actual_cost(tmp_path,monkeypatch):
    """隔离账本逐条结算，评分异常不泄漏正文；局部失败仍有完整终态报告。"""
    cli=driver();settings=Settings(_env_file=None,data_dir=tmp_path/'isolated',chat_api_base_url='https://example.invalid',chat_api_key='synthetic',chat_model='synthetic',chat_input_per_million=1,chat_output_per_million=1)
    monkeypatch.setattr(cli,'Settings',lambda:settings)
    class Provider:
        """只替换网络响应，保留正式计费预留/结算和JSON解析器。"""
        def __init__(self,settings,billing):
            """每次请求保留稳定键，模拟真实费用而不访问服务商。"""
            self.billing=billing;self.calls=0
        def complete_review(self,messages,key):
            """第二条故障；其余均放行，以暴露漏检和正确接受的不同计数。"""
            self.calls+=1;self.billing.reserve_cost(key,.001)
            self.billing.settle_cost(key,.001,{'prompt_tokens':1,'completion_tokens':1,'estimated':False})
            if self.calls==2:raise ValueError('Bearer private-secret DO_NOT_EXPORT')
            return {'content':'{"status":"pass","issues":[]}'}
        def close(self):
            """隔离驱动没有连接待释放。"""
    monkeypatch.setattr(cli,'ChatProvider',Provider)
    output=tmp_path/'live-synthetic.json'
    monkeypatch.setattr(sys,'argv',['evaluate_answer_judge.py','--live','--case','pending','--case','execution_gaps','--output',str(output)])
    assert cli.main()==1
    report=json.loads(output.read_text(encoding='utf-8'))
    assert report['status']=='completed' and report['metrics']['errors']==1
    assert report['metrics']['strict_agreement']==.5 and report['cost_cny']==.004
    assert report['formal_business_integrity']=='unchanged'
    assert 'DO_NOT_EXPORT' not in output.read_text(encoding='utf-8')


def test_comparison_requires_same_gold_and_controlled_model_but_allows_prompt_variant():
    """提示词为显式变量；改题、改标注、离线数据或模型不能混成改善百分比。"""
    cli=driver()
    baseline={'mode':'live','configuration':{'controls':{'dataset':'frozen','model':'same'},'techniques':{'prompt':'v1'}},'metrics':{'strict_agreement':.5}}
    current=deepcopy(baseline);current['metrics']['strict_agreement']=.75;current['configuration']['techniques']['prompt']='v2'
    assert cli.comparison(current,baseline)['percentage_point_changes']['strict_agreement_percentage_points']==25
    current['configuration']['controls']['dataset']='changed'
    assert not cli.comparison(current,baseline)['comparable']
    current=deepcopy(baseline);current['mode']='offline'
    assert not cli.comparison(current,baseline)['comparable']
