"""聊天记账回执只展示本次实际记录，合计与明细使用同一份数据。"""
from collections import defaultdict


def receipt_content(receipt, records, excluded):
    """按动作合并相同重量次数的展示，不合并或改写实际组；保留逐组更正定位。"""
    from .chat_training_records import table_cell

    groups = defaultdict(list)
    for row in records:
        groups[(row['date'], row['exercise'])].append(row)
    days = sorted({row['date'] for row in records})
    dates = '、'.join(f'{int(day[5:7])}月{int(day[8:10])}日' for day in days)
    total = len(records)
    if records:
        header = f'已记录 **{dates}的训练，共 {len(groups)} 个动作、{total} 组**。'
        if not receipt.get('imported_sets') and receipt.get('skipped_sets'):
            header = f'这份训练已记录：**{dates}，共 {len(groups)} 个动作、{total} 组**，本次没有重复保存。'
        elif receipt.get('skipped_sets'):
            header += f"本次新增 {receipt['imported_sets']} 组，已有 {receipt['skipped_sets']} 组未重复保存。"
    else:
        header = (receipt.get('card') or {}).get('text') or ('没有新增训练组，请查看未计入项目。' if excluded else '这张图没有已完成的次数训练组，没有新增记录。')
    summary, details = [], []
    for (day, exercise), values in groups.items():
        combinations = defaultdict(int)
        for index, row in enumerate(values, 1):
            weight = f"{row['weight']:g} {row.get('unit') or '（单位未注明）'}" if row.get('weight') is not None else '重量未记录'
            label = f"{weight} × {row['reps']} 次"
            if row.get('drop_stages'):
                stages = ' → '.join(
                    f"{stage['weight']:g} {stage['unit']} × {stage['reps']} 次"
                    if stage['weight'] is not None else f"重量未记录 × {stage['reps']} 次"
                    for stage in row['drop_stages'])
                label += ' → ' + stages
            combinations[label] += 1
            details.append({key: row.get(key) for key in ('id', 'date', 'exercise', 'weight', 'unit', 'weight_kg', 'reps', 'session_id', 'source_row', 'raw_text', 'revision')})
            details[-1].update(set_index=index, revision=row.get('revision', 1), weight_label=weight,
                               **({'drop_description': label} if row.get('drop_stages') else {}))
        name = exercise if len(days) == 1 else f'{day} · {exercise}'
        summary.append({'exercise': name, 'prescription': '；'.join(combinations),
                        'sets': ' + '.join(str(count) for count in combinations.values()) + ' 组', 'total_sets': len(values)})
    table = ['| 动作 | 重量 × 次数 | 组数 |', '| --- | --- | --- |']
    table += ['| ' + ' | '.join(table_cell(row[key]) for key in ('exercise', 'prescription', 'sets')) + ' |' for row in summary]
    missing = receipt.get('missing_fields', [])
    notice = '还有信息需要补充：' + '、'.join(missing) + '。已保存部分无需重发。' if missing else ''
    return {'text': '\n\n'.join(part for part in (header, '\n'.join(table) if summary else '', notice) if part),
            'write_status': receipt.get('write_status'), 'header': header, 'summary': summary,
            'total_sets': total, 'exercise_count': len(groups), 'records': details,
            'excluded': [{key: item.get(key) for key in ('exercise', 'set_label', 'weight', 'unit', 'reps', 'reason')} for item in excluded],
            'excluded_count': receipt.get('excluded_items', len(excluded)), 'notice': notice}
