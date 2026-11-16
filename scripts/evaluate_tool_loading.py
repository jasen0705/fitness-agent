"""同一合成任务对照全量/按需工具参数；默认离线，--live才付费，总预算不超过0.5元。"""
import argparse
import hashlib
import json
import math
import re
import time
from pathlib import Path
from uuid import uuid4

from evaluate_agent import ScriptedProvider, answer, call
from fitness_agent.agent_runtime import RUNTIME_VERSION
from fitness_agent.agents import FitnessAgent
from fitness_agent.api import create_app
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.conversation import Message
from langgraph.checkpoint.sqlite import SqliteSaver

PROMPT = ('请把这段合成软件测试输入生成待核对记录：2026年10月17日午餐吃了米饭150克，熟的中粒白米，未强化，'
          '成分用FDC 168930。请先查询食物库，再关联真实条目生成候选，保留估计身份，不确认、不写实际账本。')
RECORD = {'kind': 'meal', 'event_date': '2026-10-17', 'meal': 'lunch', 'items': [{'name': '米饭', 'grams': 150,
          'food_ref': {'id': '168930', 'version': 'usda-sr-legacy-2018-04-v1'}}], 'use_for_planning': False}


def experiment_config(settings, live, budget):
    """恢复前绑定模式、价格、端点摘要及调用上限，不记录密钥或私有业务资料。"""
    return {'live': live, 'budget': budget, 'runtime_version': RUNTIME_VERSION, 'prompt_sha256': hashlib.sha256(PROMPT.encode()).hexdigest(),
        'model': settings.chat_model or settings.vision_model,
        'endpoint_sha256': hashlib.sha256((settings.chat_api_base_url or settings.api_base_url).encode()).hexdigest(),
        'settings': {key: getattr(settings, key) for key in ('chat_max_calls', 'chat_max_output_tokens',
            'chat_context_budget_tokens', 'chat_input_per_million', 'chat_output_per_million',
            'vision_input_per_million', 'vision_output_per_million', 'chat_thinking', 'chat_reasoning_effort')}}


def reduction(before, after):
    """零基线无改善百分比，负数保留为开销增加，不裁成漂亮结果。"""
    return round((before-after)/before*100, 2) if before else None


def run_case(mode, settings, live):
    """相同数据和调用上限，隔离业务库、缓存、价格预留与检查点；所有失败保留。"""
    checkpoint = None
    if (settings.data_dir/'chat-checkpoints.sqlite3').exists():
        with SqliteSaver.from_conn_string(str(settings.data_dir/'chat-checkpoints.sqlite3')) as saver:
            checkpoint = next(saver.list(None, limit=1), None)
        if checkpoint is None:
            raise ValueError('原评测检查点为空，禁止自动重新付费；请保留原费用并创建新实验')
        original_id = checkpoint.checkpoint['channel_values']['request']['request_id']
        if checkpoint.config['configurable']['thread_id'] != f'fitness-chat-v{RUNTIME_VERSION}:{original_id}':
            raise ValueError('原评测检查点运行时版本不同，禁止自动重新付费；旧报告及账本保留')
    app = create_app(settings, run_workers=False)
    db = app.state.db
    if live:
        provider = ChatProvider(settings, db)
    else:
        responses = [call('search_foods', {'query': '168930'}),
            call('propose_personal_record', {'record': RECORD, 'source_quote': '2026年10月17日午餐吃了米饭150克'}),
            answer('已准备待核对的合成候选，保留食物库估计身份，未写实际餐。'), answer('{"status":"pass","issues":[]}')]
        if mode == 'progressive':
            responses.insert(0, call('load_tools', {'names': ['search_foods', 'propose_personal_record']}))
        provider = ScriptedProvider(responses, review=True)
        provider.settings = settings
    request_path = settings.data_dir/'request.json'
    recovering = request_path.exists() or (settings.data_dir/'chat-checkpoints.sqlite3').exists()
    if checkpoint is not None:
        saved = checkpoint.checkpoint['channel_values']
        request = saved['request']
        assert saved['context_manifest']['tool_mode'] == mode
        if request_path.exists():
            assert request == json.loads(request_path.read_text(encoding='utf-8')), '恢复请求被修改'
    elif request_path.exists():
        request = json.loads(request_path.read_text(encoding='utf-8'))
    else:
        request = Message(text=PROMPT, request_id='tools-ab-'+uuid4().hex).model_dump()
    assert request['text'] == PROMPT, '恢复请求与固定任务不符，不继续付费'
    request_path.write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
    agent = FitnessAgent(provider, db, Message.model_validate(request), lambda *_: None)
    start = time.perf_counter()
    card, error = None, None
    try:
        card = agent.run()
    except Exception as caught:  # noqa: BLE001 - 单个对照失败仍须记录费用和未完成状态。
        error = type(caught).__name__
    finally:
        if live:
            provider.close()
        app.state.retrieval_jobs.executor.shutdown(wait=False, cancel_futures=True)
    elapsed = round((time.perf_counter()-start)*1000, 2)
    proposals = db.list('personal_record_proposals')
    with db.connect() as conn:
        actual_records = conn.execute('SELECT count(*) FROM personal_records').fetchone()[0]
    assert actual_records == 0, '模型候选不能写实际饮食'
    cost_rows = db.cost_history()
    usages = [json.loads(row['usage']) for row in cost_rows]
    budget = db.budget_summary()
    assert budget['spent']+budget['reserved'] <= settings.monthly_budget+1e-9
    pending = [row for row in proposals if row['status'] == 'pending' and row['source_quote'] in PROMPT]
    field_matches = bool(len(pending) == 1 and len(pending[0]['record'].get('items', [])) == 1)
    if field_matches:
        item = pending[0]['record']['items'][0]
        field_matches = item.get('food_ref') == RECORD['items'][0]['food_ref'] and item['grams'] == 150 and item['estimated']
        field_matches = field_matches and all(item[key] == value for key, value in
            {'protein_per_100g': 2.38, 'carbs_per_100g': 28.59, 'fat_per_100g': .21}.items())
    inputs = agent.context_manifest.get('model_inputs', [])
    actual_lookup = any(fact['tool'] == 'search_foods' for fact in agent.facts)
    return {'tool_mode': mode, 'status': 'completed' if card is not None else 'failed', 'error_type': error,
        'business_field_matches': field_matches, 'actual_lookup': actual_lookup, 'actual_records_written': actual_records,
        'content_review': 'unverified', 'card': card, 'pending_proposals': proposals, 'trace': agent.trace,
        'model_inputs': inputs, 'runtime_model_attempts': agent.calls, 'tool_calls': agent.tool_count,
        'tool_loading_calls': sum(event['tool'] == 'load_tools' and event['success'] for event in agent.trace),
        'latency_ms': None if recovering else elapsed, 'recovered_checkpoint': recovering,
        'budget': budget, 'paid_requests': len(cost_rows),
        'reported_prompt_tokens': sum(usage.get('prompt_tokens', 0) for usage in usages),
        'reported_completion_tokens': sum(usage.get('completion_tokens', 0) for usage in usages),
        'cost_records': cost_rows}


def main():
    """一例不冒充独立完成率；模式之外保持模型、输出、审查和费用上限一致。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--budget', type=float, default=.5, help='两模式合计预算，默认及最大0.5元')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--resume-run', help='恢复同一隔离目录和账本，不为补报告重做已完成调用')
    args = parser.parse_args()
    if not math.isfinite(args.budget) or not 0 < args.budget <= .5:
        parser.error('总预算须是0至0.5元之间的有限正数')
    settings = Settings() if args.live else Settings(_env_file=None)
    if args.resume_run and not re.fullmatch(r'[a-f0-9]{32}', args.resume_run):
        parser.error('恢复编号须是报告目录中的32位小写十六进制ID')
    identity = args.resume_run or uuid4().hex
    root = PROJECT_ROOT/'.cache/tool-loading-evaluations'/identity
    if args.resume_run and not root.is_dir():
        parser.error('待恢复的隔离目录不存在')
    config_path = root/'run-config.json'
    configuration = experiment_config(settings, args.live, args.budget)
    if args.resume_run:
        if not config_path.is_file() or json.loads(config_path.read_text(encoding='utf-8')) != configuration:
            parser.error('缺少原实验配置或模式/预算/模型/价格已变化，不自动重新付费')
    else:
        root.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(configuration, ensure_ascii=False, indent=2), encoding='utf-8')
    report = {'run_id': identity, 'mode': 'live' if args.live else 'scripted_offline', 'independent_test_set': False,
        'configuration': configuration,
        'prompt': PROMPT, 'prompt_sha256': hashlib.sha256(PROMPT.encode()).hexdigest(), 'case_count': 1,
        'model': (settings.chat_model or settings.vision_model) if args.live else 'scripted', 'budget_cny_total': args.budget,
        'fixed_settings': {key: getattr(settings, key) for key in ('chat_max_calls', 'chat_max_output_tokens', 'chat_context_budget_tokens')},
        'cases': [], 'limits': ['单个开发者合成任务，固定先full后progressive，不是独立盲测',
            'schema_tokens为UTF-8字节保守估算，不能冒充供应商tokenizer的精确统计',
            '实际输入token与费用需真实调用；离线脚本不证明模型质量、延迟或费用改进',
            '保留失败与调用增加；内容审查状态unverified，自动review通过不是准确率，供应商账单为最终依据']}
    for mode in ('full', 'progressive'):
        case_settings = settings.model_copy(update={'data_dir': root/mode, 'access_token': 'synthetic-tool-loading',
            'monthly_budget': args.budget/2, 'warning_budget': args.budget*.4,
            'chat_tool_mode': mode, 'chat_review_enabled': True})
        report['cases'].append(run_case(mode, case_settings, args.live))
    baseline, progressive = report['cases']
    initial = [case['model_inputs'][0]['tool_schema_estimated_tokens'] for case in report['cases']]
    report['comparison'] = {'initial_schema_estimate': {'full': initial[0], 'progressive': initial[1],
        'reduction_percent': reduction(*initial)},
        'reported_prompt_tokens_reduction_percent': reduction(baseline['reported_prompt_tokens'], progressive['reported_prompt_tokens']) if args.live else None,
        'cost_reduction_percent': reduction(baseline['budget']['spent'], progressive['budget']['spent']) if args.live else None,
        'latency_reduction_percent': reduction(baseline['latency_ms'], progressive['latency_ms']) if args.live and baseline['latency_ms'] is not None and progressive['latency_ms'] is not None else None,
        'model_attempts_delta': progressive['runtime_model_attempts']-baseline['runtime_model_attempts'],
        'all_cases_have_pending_candidate_and_no_actual_records': all(case['business_field_matches'] and case['actual_lookup'] for case in report['cases'])}
    report['cost_cny_total'] = round(sum(case['budget']['spent'] for case in report['cases']), 8)
    report['recovery_notice'] = '恢复使用原检查点与费用账本；恢复前原始耗时不可得，不作该模式延迟对比' if args.resume_run else None
    assert report['cost_cny_total'] <= args.budget+1e-9
    output = args.output or root/'report.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({'report': str(output), 'mode': report['mode'], 'cost_cny_total': report['cost_cny_total'],
        'comparison': report['comparison']}, ensure_ascii=False))
    return int(any(case['status'] != 'completed' or not case['business_field_matches'] or not case['actual_lookup'] for case in report['cases']))


if __name__ == '__main__':
    raise SystemExit(main())
