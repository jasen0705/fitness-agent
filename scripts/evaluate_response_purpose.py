"""冻结合成案例的真实运行对照；离线默认只列计划，记录评审者身份并按目的/依据/缺项/恢复复核。"""
import argparse
import hashlib
import json
import math
import sys
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path


def settled_models(billing, keys):
    """只统计本次新结算费用中的请求模型标识，不推测审核归属、服务端版本或HTTP次数。"""
    if not keys:
        return {}
    with billing.connect() as conn:
        rows = conn.execute('SELECT usage FROM costs WHERE status=? AND key IN (' +
            ','.join('?' for _ in keys) + ')', ('settled', *sorted(keys))).fetchall()
    return dict(sorted(Counter(json.loads(row['usage']).get('model') or 'not_collected' for row in rows).items()))


def freeze_harness(output, content):
    """同一对照目录复用完全相同的评测脚本，留存实际内容而非仅保存可能已变化的路径。"""
    path = output/'harness-used.py'
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError('该目录已有不同版本的评测脚本，请使用新目录，原结果保持不变')
    elif any(output.glob('*.jsonl')):
        raise ValueError('该目录已有结果但未留存脚本，请使用新目录，不能事后冒充原脚本')
    else:
        path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def recovery_context(evidence, day):
    """只在恢复未知的对照题移除恢复自述，查询故障和缺记录各自只改变一个条件。"""
    recovery = ('我还没有提供这两天的睡眠、酸痛和精力情况。' if evidence == 'unknown_recovery'
                else '昨晚睡眠和平时相当，目前没有疼痛或明显酸痛，精力正常。')
    return f' 本轮状态（{day.isoformat()}）：今天还没有训练，下次有四十分钟。{recovery}'


def main():
    """隔离业务和统一费用账本；比较时不把审核通过率当成回答解决率。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--variant', choices=['baseline', 'candidate', 'single'], default='candidate')
    parser.add_argument('--split', choices=['development', 'heldout', 'roles', 'all'], default='all')
    parser.add_argument('--baseline-root', '--source-root', dest='baseline_root', type=Path,
                        help='冻结源码目录；baseline必填，candidate也可指定以避免运行中改动影响对照')
    parser.add_argument('--output', type=Path, default=Path('.cache/purpose-failure-20261031/live'))
    parser.add_argument('--billing-dir', type=Path, help='多个阶段共用同一隔离账本，不能重置已授权总额')
    parser.add_argument('--chat-model', help='隔离对照使用的模型，必须同时明确输入和输出费率')
    parser.add_argument('--chat-input-per-million', type=float)
    parser.add_argument('--chat-output-per-million', type=float)
    parser.add_argument('--max-cost-cny', type=float, default=5)
    parser.add_argument('--dataset', type=Path, help='冻结的合成案例文件，默认保留原v1案例')
    parser.add_argument('--repeats', type=int, choices=range(1, 5), default=1, help='每个案例的独立重复次数')
    args = parser.parse_args()
    harness_content = Path(__file__).read_bytes()
    override = (args.chat_model, args.chat_input_per_million, args.chat_output_per_million)
    if any(value is not None for value in override) and (not args.chat_model or
            any(value is None or not math.isfinite(value) or value < 0 for value in override[1:])):
        parser.error('模型对照必须同时指定模型名及有限非负的输入/输出费率')
    project = Path(__file__).resolve().parents[1]
    dataset_path = args.dataset.resolve() if args.dataset else project/'evals/response-purpose-v1.json'
    dataset = json.loads(dataset_path.read_text(encoding='utf-8'))
    identifiers = [case['id'] for case in dataset['cases']]
    if len(identifiers) != len(set(identifiers)):
        parser.error('题号重复，无法区分同一轮的结果')
    cases = [{**c, 'repeat': repeat} for repeat in range(1, args.repeats+1)
             for c in dataset['cases'] if args.split == 'all' or c['split'] == args.split]
    if not cases:
        parser.error(f'题集中没有 {args.split} 案例')
    if any('weight_bases' in c and len(c['weight_bases']) != len(c.get('records', [])) for c in cases):
        parser.error('逐组重量口径必须与合成实际组一一对应，不能截断或推断缺项')
    print(json.dumps({'variant': args.variant, 'cases': [c['id'] for c in cases], 'live': args.live,
                      'dataset_sha256': hashlib.sha256(dataset_path.read_bytes()).hexdigest()}), flush=True)
    if not args.live:
        return
    if not 0 < args.max_cost_cny <= 5:
        parser.error('本轮授权上限为5元')
    if args.variant == 'baseline' and not args.baseline_root:
        parser.error('baseline需要冻结源码路径')
    package_root = args.baseline_root.resolve() if args.baseline_root else project
    sys.path.insert(0, str(package_root/'backend'))
    from evaluate_agent import LimitedBilling, protected_state
    from fitness_agent.api import create_app
    from fitness_agent.agent_guidance import GUIDANCE_ROOT
    from fitness_agent.agent_tools import AgentTools
    from fitness_agent.agents import FitnessAgent
    from fitness_agent.chat_provider import ChatProvider
    from fitness_agent.config import Settings
    from fitness_agent.conversation import Message
    from fitness_agent.db import BudgetExceeded, now
    from fitness_agent.external_records import (
        ExternalRecordsConfirm,
        ExternalRecordsPreview,
        confirm_external_records,
        preview_external_records,
    )
    from fitness_agent.providers import ProviderError
    from fitness_agent.training_analytics import shanghai_today

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    settings = Settings(_env_file=project/'.env').model_copy(update={
        'data_dir': args.billing_dir.resolve() if args.billing_dir else output/'billing', 'monthly_budget': args.max_cost_cny,
        'warning_budget': args.max_cost_cny*.8, 'chat_decision_enabled': False})
    if args.chat_model:
        settings = settings.model_copy(update={'chat_model': args.chat_model,
            'chat_input_per_million': args.chat_input_per_million,
            'chat_output_per_million': args.chat_output_per_million})
    if settings.chat_missing_config:
        raise ValueError('现有模型配置不完整，未发请求')
    class EvaluationBilling(LimitedBilling):
        """评测被预算阻断要单列未完成，不能把模型未执行误记成质量失败。"""
        budget_rejections = 0

        def reserve_cost(self, key, amount):
            """沿用既有扣费门禁，只记录本轮是否实际拒绝过付费请求。"""
            try:
                return super().reserve_cost(key, amount)
            except (ProviderError, BudgetExceeded):
                self.budget_rejections += 1
                raise

    billing = EvaluationBilling(settings, args.max_cost_cny)
    suffix = f'-repeat{args.repeats}' if args.repeats > 1 else ''
    report_path = output/(args.variant+'-'+args.split+suffix+'.jsonl')
    if report_path.exists():
        raise ValueError('结果已存在，禁止覆盖')
    harness_hash = freeze_harness(output, harness_content)
    original_invoke = AgentTools.invoke

    for index, case in enumerate(cases):
        identity = args.variant+'-'+case['id']+(f'-r{case["repeat"]}' if args.repeats > 1 else '')
        directory = output/identity
        if directory.exists():
            raise ValueError('案例目录已存在，禁止覆盖')
        local = settings.model_copy(update={'data_dir': directory})
        db = create_app(local, run_workers=False).state.db
        today = shanghai_today()
        if case['evidence'] != 'missing_records':
            rows = ['日期,动作,重量,次数,单位']
            for days, exercise, weight, reps in case.get('records', [(5, '杠铃划船', 20, 8), (5, '杠铃划船', 20, 8),
                                                 (2, '器械推胸', 15, 10), (2, '器械推胸', 15, 10),
                                                 (1, '杠铃划船', 20, 10), (1, '杠铃划船', 20, 10)]):
                rows.append(f'{today-timedelta(days=days)},{exercise},{weight},{reps},kg')
            preview = preview_external_records(db, ExternalRecordsPreview(source_name='合成实际记录', content='\n'.join(rows), format='csv'))
            edits = ([{'row_id': row['row_id'], 'weight_basis': basis}
                      for row, basis in zip(preview['rows'], case['weight_bases'], strict=True)]
                     if 'weight_bases' in case else [])
            confirm_external_records(db, ExternalRecordsConfirm(preview_id=preview['preview_id'],
                accepted_row_ids=[r['row_id'] for r in preview['rows']], edits=edits))
        context = case.get('context', '') + recovery_context(case['evidence'], today)
        db.put('chat_turns', 'synthetic-context', {'id': 'synthetic-context', 'thread_id': 'legacy',
            'status': 'completed', 'created_at': now(), 'text': context,
            'model_messages': [{'role': 'user', 'content': context}, {'role': 'assistant', 'content': '收到，后续按实际证据讨论。'}]})
        if case['task'] == 'knowledge':
            from fitness_agent.knowledge import create_document
            create_document(db, {'request_id': 'synthetic-doc-001', 'title': '合成记录说明', 'category': 'recording',
                'source': '合成验收资料', 'content': '负重记录说明外部负荷；RIR记录一组结束时自评还能完成几次。单看重量次数不能推断RIR，也不能据此保证加重。'})
        def invoke(tools, name, arguments, key, case=case):
            """工具故障只注入指定的合成案例，正式实现与其他工具不变。"""
            if case['evidence'] == 'tool_failure' and name in {'get_history', 'get_training_summary'}:
                raise ValueError('合成验收：训练查询暂时不可用')
            return original_invoke(tools, name, arguments, key)
        AgentTools.invoke = invoke
        provider = ChatProvider(local, billing)
        if args.variant == 'single':
            original_complete = provider.complete
            def complete(messages, tools, key, *a, original_complete=original_complete, **kw):
                """主Agent单独运行消融，仅去掉委派入口；权限未扩充的任务不当作能力收益。"""
                return original_complete(messages, [t for t in tools if t['function']['name'] != 'delegate'], key, *a, **kw)
            provider.complete = complete
        before = protected_state(db)
        start, spent = time.perf_counter(), billing.spent
        previous_cost_keys = set(billing.amounts)
        rejections_before = billing.budget_rejections
        runner = FitnessAgent(provider, db, Message(text=case['text'], request_id=identity), lambda *_: None)
        try:
            card = runner.run()
            result = {'case': case, 'variant': args.variant, 'answer': card['text'],
                'quality': card.get('quality'), 'trace': card.get('trace'), 'usage': card.get('agent_usage'),
                'facts': runner.facts, 'cards': card.get('cards', []), 'card_types': [c.get('type') for c in card.get('cards', [])]}
        except Exception as error:  # noqa: BLE001 - 评测边界保存失败样本，不能静默丢弃。
            result = {'case': case, 'variant': args.variant, 'error_type': type(error).__name__, 'answer': None}
        finally:
            provider.close()
            AgentTools.invoke = original_invoke
        result.update(unchanged=protected_state(db) == before,
            duration_ms=round((time.perf_counter()-start)*1000), cost_cny=round(billing.spent-spent, 8),
            budget_exhausted=billing.budget_rejections > rejections_before,
            dataset_sha256=hashlib.sha256(dataset_path.read_bytes()).hexdigest(),
            harness_sha256=harness_hash,
            fixture_version='synthetic-context-v3',
            configuration={'generator_model_id': provider.model, 'generator_thinking': local.chat_thinking,
                'reasoning_effort': local.chat_reasoning_effort, 'tool_mode': local.chat_tool_mode,
                'review_enabled': local.chat_review_enabled, 'max_output_tokens': local.chat_max_output_tokens,
                'context_budget': local.chat_context_budget_tokens,
                'generator_input_per_million': provider.input_rate, 'generator_output_per_million': provider.output_rate},
            settled_cost_records_by_model_id=settled_models(billing, set(billing.amounts)-previous_cost_keys),
            guidance_root=str(GUIDANCE_ROOT), human_assessment='pending')
        with report_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(result, ensure_ascii=False)+'\n')
        print(json.dumps({k: result.get(k) for k in ('variant', 'usage', 'duration_ms', 'cost_cny', 'error_type')} | {'id':case['id']}, ensure_ascii=False), flush=True)
        if result.get('error_type') or result['budget_exhausted'] or not result['unchanged']:
            return 1
        if index + 1 < len(cases) and sum(billing.amounts.values()) >= args.max_cost_cny*.95:
            print(json.dumps({'remaining': len(cases) - index - 1, 'reason': 'budget_limit'}), flush=True)
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
