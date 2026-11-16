"""训练统计的模型输入投影：全窗汇总保真，超大明细显式缩成有界表。"""
import json

from .context_management import fingerprint

PROJECTION_VERSION = "training-context-v3"


def history_for_model(result, *, max_chars=9000):
    """按UTF-8字节约束大历史，保留实际组、口径、来源及遗漏计数，匹配运行时预算口径。"""
    if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) <= max_chars or 'performances' not in result:
        return result
    projected = {key: value for key, value in result.items() if key != 'performances'}
    projected['performances'] = []
    count = sum(len(item['sets']) for item in result['performances'])
    projection = {'source_version': fingerprint(result), 'source_sets': count, 'included_sets': 0, 'omitted_sets': count,
                  'notice': '统计仍对应完整查询；明细为有界前缀，重复原文只留在记录卡与原始证据。需要其余明细时缩小动作/会话范围，不把省略当未训练。'}
    projected['model_projection'] = projection
    fields = ('id', 'set_index', 'kind', 'weight', 'unit', 'weight_kg', 'reps', 'duration_seconds', 'rir', 'rpe', 'weight_basis', 'notes', 'source_row')
    for item in result['performances']:
        compact = {key: value for key, value in item.items() if key != 'sets'}
        compact['sets'] = []
        compact['sets_count'] = len(item['sets'])
        compact['omitted_sets'] = len(item['sets'])
        projected['performances'].append(compact)
        for row in item['sets']:
            kept = {key: row[key] for key in fields if key in row}
            notes = {key: value for key, value in row.get('raw', {}).items()
                     if key in {'备注', 'notes', 'note', '感受', 'RIR', 'RPE'}}
            if notes:
                kept['source_notes'] = notes
            compact['sets'].append(kept)
            if len(json.dumps(projected, ensure_ascii=False).encode('utf-8')) > max_chars:
                compact['sets'].pop()
                if not compact['sets']:
                    projected['performances'].pop()
                return projected
            projection['included_sets'] += 1
            projection['omitted_sets'] -= 1
            compact['omitted_sets'] -= 1
    return projected


def training_for_model(result, *, max_chars=9000):
    """沿用max_chars调用名但按UTF-8字节限明细，保留完整统计、口径、版本与遗漏数量。"""
    if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) <= max_chars or "summary" not in result:
        return result
    sections = ("buckets", "exercises", "records")
    projected = {key: value for key, value in result.items() if key not in sections}
    projected["model_projection"] = {
        "version": PROJECTION_VERSION, "source_version": fingerprint(result),
        "notice": "summary覆盖全窗；明细仅有界前缀，省略不等于未训练，0/null不变。需要明细时缩小range/query；原始证据保留。",
        "sections": {key: {"source_rows": len(result.get(key, [])), "included_rows": 0,
                           "omitted_rows": len(result.get(key, []))} for key in sections}}
    projected["detail_tables"] = {}
    for key in sections:
        rows = result.get(key, [])
        columns = list(dict.fromkeys(field for row in rows for field in row))
        projected["detail_tables"][key] = {"columns": columns, "rows": []}
    # 只向有内容的区段分配明细额度，空区段不占份额；完整元数据不因预算而删值。
    available = max(0, max_chars-len(json.dumps(projected, ensure_ascii=False).encode('utf-8'))-30)
    weights = {key: share for key, share in zip(sections, (.5, .25, .25), strict=True) if result.get(key)}
    total_weight = sum(weights.values())
    spare = 0
    for key in sections:
        table = projected["detail_tables"][key]
        quota = (int(available*weights.get(key, 0)/total_weight) if total_weight else 0) + spare
        used = 0
        for row in result.get(key, []):
            values = [row.get(field) for field in table["columns"]]
            size = len(json.dumps(values, ensure_ascii=False).encode('utf-8'))+2
            if used+size > quota:
                break
            table["rows"].append(values)
            used += size
        spare = quota-used
        count = len(table["rows"])
        projected["model_projection"]["sections"][key].update(
            included_rows=count, omitted_rows=len(result.get(key, []))-count)
        if not count:
            del projected['detail_tables'][key]
    if not projected['detail_tables']:
        del projected['detail_tables']
    if len(json.dumps(projected, ensure_ascii=False).encode('utf-8')) > max_chars:
        # 说明可省，完整统计、来源和遗漏计数不能省；极小额度仍由实际调用预算检查。
        projected['model_projection'].pop('notice', None)
    return projected
