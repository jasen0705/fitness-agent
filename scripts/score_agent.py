"""只读冻结题目和主评测观测，离线重评分；不重新生成、不访问业务库或调用模型。"""
import argparse
import hashlib
import json
import time
from dataclasses import fields
from pathlib import Path

from evaluate_agent import source_fingerprints
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import fingerprint
from fitness_agent.evaluation import (
    Scenario,
    build_report,
    evaluate_run,
    public_data,
    strict_answer,
)
from pydantic import TypeAdapter, ValidationError


def rescore(source, cases, *, source_sha256, cases_sha256):
    """核对完整集合、原题指纹与检查覆盖后，按当前规则重新核对冻结观测。"""
    if not isinstance(source, dict) or source.get('schema_version') != 2 or source.get('mode') not in {'live', 'offline'}:
        raise ValueError('只支持schema2原始主评测报告，不对重评分报告递归计分')
    if not isinstance(cases, list) or not cases or not isinstance(source.get('results'), list):
        raise ValueError('题目或结果清单缺失')
    definitions, adapter = {}, TypeAdapter(Scenario)
    allowed = {field.name for field in fields(Scenario)}
    for raw in cases:
        if not isinstance(raw, dict) or set(raw)-allowed:
            raise ValueError('冻结题目含未知字段')
        try:
            scenario = adapter.validate_json(json.dumps(raw, allow_nan=False), strict=True)
        except (ValidationError, ValueError, TypeError) as error:
            raise ValueError('冻结题目字段无效') from error
        if not scenario.id.strip() or not scenario.prompts or scenario.id in definitions:
            raise ValueError('题目编号重复、为空或没有请求')
        definitions[scenario.id] = raw, scenario
    original = {}
    for row in source['results']:
        if not isinstance(row, dict) or not isinstance(row.get('scenario_id'), str) or row['scenario_id'] in original:
            raise ValueError('结果编号缺失或重复')
        original[row['scenario_id']] = row
    if original.keys() != definitions.keys():
        raise ValueError('题目和结果必须完整对应，不能缺题或混入未知结果')
    results, changes = [], []
    for identity, (raw, scenario) in definitions.items():
        old = original[identity]
        if old.get('definition_sha256') != fingerprint(raw):
            raise ValueError('原题指纹不匹配，不能用新题或新金标解释旧输出')
        turns, observations = old.get('turns'), old.get('observations')
        if (not isinstance(turns, list) or not all(isinstance(turn, dict) for turn in turns)
                or len(turns) > len(scenario.prompts)
                or tuple(turn.get('prompt') for turn in turns) != scenario.prompts[:len(turns)] or not isinstance(observations, dict)):
            raise ValueError('冻结请求或业务观测缺失/不匹配')
        started = time.perf_counter()
        current = evaluate_run(scenario, turns, observations)
        previous_checks = old.get('checks')
        if not isinstance(previous_checks, list) or not all(isinstance(row, dict) and isinstance(row.get('id'), str) for row in previous_checks):
            raise ValueError('原检查清单无效')
        before = {row['id']: row.get('status') for row in previous_checks}
        if len(before) != len(previous_checks):
            raise ValueError('原检查编号重复')
        after = {row['id']: row['status'] for row in current['checks']}
        if before.keys()-after.keys():
            raise ValueError('当前评分器不能覆盖原检查项；自定义评分报告须先人工迁移')
        current['recorded_execution_metrics'] = public_data(old.get('metrics', {}))
        current['source_definition_sha256'] = old['definition_sha256']
        current['source_content_review_status'] = (old.get('content_review') or {}).get('status')
        current['metrics'] = {'model_calls': 0, 'tool_calls': 0, 'delegations': 0, 'cost_cny': 0,
                              'scoring_latency_ms': round((time.perf_counter()-started)*1000, 2)}
        changes.append({'scenario_id': identity, 'before': old.get('deterministic_status'),
            'after': current['deterministic_status'],
            'changed_checks': sorted(key for key in before if before[key] != after[key]),
            'new_checks': sorted(after.keys()-before.keys())})
        results.append(current)
    sources = source_fingerprints()
    scorer_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    configuration = {'controls': {'source_report_sha256': source_sha256, 'cases_sha256': cases_sha256,
        'evaluator_sha256': hashlib.sha256((PROJECT_ROOT/'backend/fitness_agent/evaluation.py').read_bytes()).hexdigest(),
        'scoring_sources_sha256': fingerprint(sources), 'scorer_sha256': scorer_hash}, 'source_sha256': sources,
        'techniques': {'scoring': 'current_deterministic_checks_on_frozen_observations'}}
    report = build_report(results, 'rescore', configuration=configuration)
    report.update(scope='仅重新核对冻结观测，不验证当前数据库、授权或实际执行状态；不继承原内容审查通过结论。',
        source_mode=source['mode'], coverage_complete=True, scoring_comparison=changes,
        source_recorded_cost_cny=public_data(source.get('cost_cny')), cost_cny=0, formal_business_integrity='not_accessed',
        independent_test_set=False, scorer_sha256=scorer_hash)
    return report


def main():
    """输入和输出均显式指定；完整核对后才新建输出，不覆盖任何已有文件。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='原始schema2主评测报告')
    parser.add_argument('--cases', type=Path, required=True, help='同轮冻结cases.json，不从当前SCENARIOS补题')
    parser.add_argument('--output', type=Path, required=True, help='必须是尚不存在的新文件')
    args = parser.parse_args()
    if args.output.exists() or args.output.resolve() in {args.input.resolve(), args.cases.resolve()}:
        parser.error('输出必须新建，不能覆盖原报告、题目或已有结果')
    try:
        source_bytes, case_bytes = args.input.read_bytes(), args.cases.read_bytes()
        report = rescore(strict_answer(source_bytes), strict_answer(case_bytes),
            source_sha256=hashlib.sha256(source_bytes).hexdigest(), cases_sha256=hashlib.sha256(case_bytes).hexdigest())
        payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+'\n'
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as error:
        detail = str(error) if isinstance(error, ValueError) else type(error).__name__
        parser.error(f'无法重评分：{detail}；请检查冻结输入、题目与检查覆盖')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        stream.write(payload)
    print(json.dumps({'output': str(args.output), 'business': report['deterministic_summary'],
                      'content': report['summary'], 'cost_cny': 0}, ensure_ascii=False))
    return int(bool(report['deterministic_summary']['failed']))


if __name__ == '__main__':
    raise SystemExit(main())
