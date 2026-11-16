"""冻结合成审核材料的协议对照；默认只列计划，真实调用沿用隔离费用账本。"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from evaluate_response_purpose import freeze_harness, settled_models


def main(argv=None):
    """两组复用同一材料、模型与额度，只由冻结源码改变审核协议，不发送标签或参考结论。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--variant', choices=['baseline', 'candidate'], default='candidate')
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--split', choices=['development', 'heldout'], default='development')
    parser.add_argument('--dataset', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--max-cost-cny', type=float, default=.8)
    args = parser.parse_args(argv)
    project = Path(__file__).resolve().parents[1]
    dataset = args.dataset or project/'evals/review-checks-v1.json'
    data = json.loads(dataset.read_text(encoding='utf-8'))
    cases = [case for case in data['cases'] if case['split'] == args.split]
    print(json.dumps({'live': args.live, 'variant': args.variant, 'ids': [c['id'] for c in cases],
        'dataset_sha256': hashlib.sha256(dataset.read_bytes()).hexdigest()}), flush=True)
    if not args.live:
        return
    if not 0 < args.max_cost_cny <= .8:
        parser.error('本阶段额度不得超过0.80元，继续受原5元累计授权约束')
    output = (args.output or project/'.cache/answer-quality-20261101/review-checks/live').resolve()
    if not output.is_relative_to((project/'.cache').resolve()):
        parser.error('合成审核评测只能写入项目.cache隔离目录')
    report = output/f'{args.variant}-{args.split}.jsonl'
    if report.exists():
        raise ValueError('结果已存在，不覆盖或重跑')
    output.mkdir(parents=True, exist_ok=True)
    harness_hash = freeze_harness(output, Path(__file__).read_bytes())
    source = args.source_root.resolve()
    sys.path.insert(0, str(source/'backend'))
    from evaluate_agent import LimitedBilling
    from fitness_agent.answer_quality import evidence_identifiers, parse_review, review_messages
    from fitness_agent.chat_provider import ChatProvider
    from fitness_agent.config import Settings

    settings = Settings(_env_file=project/'.env').model_copy(update={
        'data_dir': output/'billing', 'monthly_budget': args.max_cost_cny, 'warning_budget': args.max_cost_cny*.8,
        'chat_model': 'deepseek-flash', 'chat_input_per_million': 2, 'chat_output_per_million': 8})
    if settings.chat_missing_config:
        raise ValueError('现有模型配置不完整，未发请求')
    billing = LimitedBilling(settings, args.max_cost_cny)
    provider = ChatProvider(settings, billing)
    source_hash = hashlib.sha256((source/'backend/fitness_agent/answer_quality.py').read_bytes()).hexdigest()
    try:
        for case in cases:
            # 金标与参考说明留在报告，不进入review_messages或供应商请求。
            packet = case['packet']
            messages = review_messages(packet)
            start, spent, keys = time.perf_counter(), billing.spent, set(billing.amounts)
            result = {'id': case['id'], 'split': case['split'], 'variant': args.variant,
                'expected_status': case.get('expected_status'), 'reference': case.get('reference'),
                'source_sha256': source_hash, 'harness_sha256': harness_hash,
                'dataset_sha256': hashlib.sha256(dataset.read_bytes()).hexdigest(),
                'messages_sha256': hashlib.sha256(json.dumps(messages, ensure_ascii=False).encode()).hexdigest(),
                'configuration': {'model_id': provider.model, 'thinking': False,
                    'max_tokens': settings.chat_max_output_tokens, 'input_per_million': 2, 'output_per_million': 8}}
            completed = False
            try:
                raw = provider.complete_review(messages, f'review-checks:{args.variant}:{case["id"]}')
                result['raw_review'] = raw.get('content')
                result['normalized_review'] = parse_review(raw, evidence_identifiers(packet))
                completed = True
            except Exception as error:  # noqa: BLE001 - 保存服务或协议未完成，不把它当质量判负。
                result['error_type'] = type(error).__name__
            result.update(call_and_protocol_completed=completed,
                duration_ms=round((time.perf_counter()-start)*1000), configured_peak_cost_cny=round(billing.spent-spent, 8),
                settled_cost_records_by_model_id=settled_models(billing, set(billing.amounts)-keys))
            with report.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(result, ensure_ascii=False)+'\n')
            print(json.dumps({k: result.get(k) for k in ('id', 'normalized_review', 'configured_peak_cost_cny', 'error_type')}, ensure_ascii=False), flush=True)
            if not completed:
                break
    finally:
        provider.close()


if __name__ == '__main__':
    main()
