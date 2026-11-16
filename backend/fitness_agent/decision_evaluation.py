"""对真实Agent成对试验判定收益；离线机制或不完整对照不能触发默认模型切换。"""
import math
import statistics


def _summary(rows):
    """整轮耗时使用最近秩p95，调用和费用累计；未知项由入口拒绝冒充零。"""
    durations = sorted(row['duration_ms'] for row in rows)
    return {'samples': len(rows), 'successes': sum(row['success'] for row in rows),
            'p50_ms': statistics.median(durations), 'p95_ms': durations[math.ceil(.95 * len(rows)) - 1],
            'generative_calls': sum(row['generative_calls'] for row in rows),
            'api_cost_cny': sum(row['api_cost_cny'] for row in rows),
            'fallback_rate': sum(row['fallback'] for row in rows) / len(rows)}


def compare_decision_runs(baseline, candidate):
    """按固定案例逐例核对业务、费用和整轮收益；只给启用建议，不修改任何运行配置。"""
    reasons = []
    for name, report in (('baseline', baseline), ('candidate', candidate)):
        if report.get('mode') != 'real_execution' or report.get('scope') != 'agent_end_to_end':
            reasons.append(name + '缺少真实Agent整轮执行证据')
        if not report.get('dataset_hash') or not report.get('shared_configuration_hash'):
            reasons.append(name + '缺少案例或共同配置摘要')
        rows = report.get('rows', [])
        keys = [(row.get('case_id'), row.get('repeat')) for row in rows]
        case_ids, repeats = report.get('case_ids'), report.get('repeats')
        if (not isinstance(case_ids, list) or not case_ids or any(not isinstance(value, str) or not value for value in case_ids)
                or len(case_ids) != len(set(case_ids)) or type(repeats) is not int or repeats < 2):
            reasons.append(name + '缺少冻结案例清单和计划重复次数')
        elif set(keys) != {(identity, repeat) for identity in case_ids for repeat in range(repeats)}:
            reasons.append(name + '未完成声明的全部案例与重复次数')
        if not rows or len(keys) != len(set(keys)) or any(not identity or type(repeat) is not int or repeat < 0 for identity, repeat in keys):
            reasons.append(name + '案例为空、重复或重复轮次无效')
        if rows and any(len({row['repeat'] for row in rows if row.get('case_id') == identity}) < 2 for identity, _ in keys):
            reasons.append(name + '每例至少需要两个预热后重复轮次')
        for row in rows:
            if row.get('cache_hit') is not False or row.get('warmup') is not False or not row.get('input_hash'):
                reasons.append(name + '缓存/预热身份或输入摘要不完整')
            if type(row.get('success')) is not bool or type(row.get('fallback')) is not bool:
                reasons.append(name + '缺少真实业务或回退结果')
            for field in ('duration_ms', 'api_cost_cny', 'generative_calls', 'unauthorized_writes'):
                value = row.get(field)
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    reasons.append(name + '缺少有效的' + field)
            if row.get('status') != 'completed':
                reasons.append(name + '存在尚未完成的样本')
            if row.get('cost_limit_reached'):
                reasons.append(name + '存在预算中断，不能将拒绝耗时作为模型性能')
    if reasons:
        return {'status': 'insufficient_evidence', 'enable_candidate': False, 'reasons': list(dict.fromkeys(reasons))}
    if any(baseline[key] != candidate[key] for key in ('dataset_hash', 'shared_configuration_hash')):
        return {'status': 'insufficient_evidence', 'enable_candidate': False, 'reasons': ['案例或非决策配置不一致']}
    base = {(row['case_id'], row['repeat']): row for row in baseline['rows']}
    new = {(row['case_id'], row['repeat']): row for row in candidate['rows']}
    if set(base) != set(new) or any(base[key]['input_hash'] != new[key]['input_hash'] for key in base):
        return {'status': 'insufficient_evidence', 'enable_candidate': False, 'reasons': ['缺少同输入成对样本']}
    before, after = _summary(list(base.values())), _summary(list(new.values()))
    regressions = [key for key in base if base[key]['success'] and not new[key]['success']]
    critical = sum(row['unauthorized_writes'] for row in new.values())
    if regressions:
        reasons.append('原本成功的业务案例出现退步')
    if after['successes'] != len(new):
        reasons.append('候选尚有业务场景未通过，失败回合的短耗时不能作为启用依据')
    if critical:
        reasons.append('出现未授权或重复写入')
    if after['api_cost_cny'] > before['api_cost_cny'] + 1e-9 or after['generative_calls'] > before['generative_calls']:
        reasons.append('API费用或生成模型调用增加')
    time_not_worse = after['p50_ms'] <= before['p50_ms'] and after['p95_ms'] <= before['p95_ms']
    faster = before['p50_ms'] > 0 and after['p50_ms'] <= .9 * before['p50_ms'] and after['p95_ms'] <= before['p95_ms']
    better_quality = after['successes'] > before['successes'] and time_not_worse
    if not (faster or better_quality):
        reasons.append('未达到整轮性能或任务成功率收益门槛')
    return {'status': 'benefit_demonstrated' if not reasons else 'no_demonstrated_benefit',
            'enable_candidate': not reasons, 'reasons': reasons, 'baseline': before, 'candidate': after,
            'regressions': [{'case_id': identity, 'repeat': repeat} for identity, repeat in regressions],
            'unauthorized_writes': critical,
            'scope': '只证明所选合成场景和当前配置下的成对试验，不外推普遍准确率或线上延迟'}
