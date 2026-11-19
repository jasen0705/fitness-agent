"""聊天中的明确记录指令直接保存可确定的截图实际组，沿用原有来源去重和数值校验。"""
import re
from datetime import date

from .db import encode
from .drop_sets import attach_drop_stages
from .external_records import (
    ExternalRecordsConfirm,
    ExternalRecordsPreview,
    confirm_external_records,
    preview_external_records,
)
from .training_analytics import shanghai_today
from .training_screenshots import ScreenshotObservation


def table_cell(value):
    """来源文本只作为单元格展示，不让竖线、换行或HTML改变表格结构。"""
    return str(value).replace('\\', '\\\\').replace('|', '\\|').replace('\n', ' ').replace('\r', ' ').replace('<', '&lt;').replace('>', '&gt;')


def exclusion_reason(item):
    """逐项解释不计入原因，不把计划、零次或计时项目笼统藏在一个计数里。"""
    if item.get('status') != 'completed':
        return {'planned': '计划组，未记录实际完成', 'incomplete': '未完成', 'unknown': '未注明完成状态'}.get(item.get('status'), '未注明完成状态')
    if item.get('reps_unit') != 'repetitions':
        return '计时项目，未计入次数训练组' if item.get('reps_unit') == 'seconds' else '次数单位未注明'
    if not item.get('observed_text', '').strip():
        return '缺少可辨认的组次原文'
    if item.get('reps') is not None and re.fullmatch(r'0+(?:\.0+)?', str(item['reps']).strip()):
        return '记录为0次，未计入完成组'
    return None


def record_data_fallback(cards, attachment, *, request=None):
    """失败时保留记录作为依据，不让已查询的数据类型覆盖本轮用户目的。"""
    has_records = any(card.get('performances') for card in cards)
    images = (attachment or {}).get('attachments') or [attachment or {}]
    items = [item for image in images for item in (image.get('observation', {}).get('training') or {}).get('items', [])]
    purpose = None
    if request and (has_records or items):
        question = table_cell(' '.join(request.split())[:180])
        purpose = (f'你问的是：“{question}”。这次分析没有完成，暂时不能据此给出可靠结论。'
                '已读取的记录仍保留在下方，读取成功不代表已回答你的问题。'
                '你可以让我重新分析这个问题；不需要重新上传或保存这些记录。')
        if has_records:
            return purpose
    if any(card.get('performances') for card in cards):
        return '按你的历史记录整理如下。这次分析暂时没能完成，记录明细可以正常查看。'
    if not items:
        return None
    lines = ['按你提供的训练记录整理如下。', '', '| 日期 | 动作 | 组次 | 重量 | 次数 / 时长 | 状态 |',
             '| --- | --- | --- | --- | --- | --- |']
    statuses = {'completed': '已完成', 'planned': '计划', 'incomplete': '未完成', 'unknown': '未注明'}
    for item in items:
        weight = item.get('weight')
        weight_text = '未记录' if weight is None else str(weight) + ' ' + (item.get('unit') or '（单位未注明）')
        reps = item.get('reps')
        reps_text = '未记录' if reps is None else str(reps) + {'repetitions': ' 次', 'seconds': ' 秒'}.get(item.get('reps_unit'), '（单位未注明）')
        cells = [item.get('date') or '未记录', item['exercise'], item.get('set_label') or '未注明', weight_text,
                 reps_text, statuses.get(item.get('status'), '未注明')]
        lines.append('| ' + ' | '.join(table_cell(value) for value in cells) + ' |')
    records = '\n'.join(lines)
    return purpose + '\n\n' + records if purpose else records + '\n\n这次分析暂时没能完成，以上按原记录展示。'


def record_training_attachment(db, settings, body, source_quote, turn_id=None):
    """主Agent授权同轮图片记账；逐图沿用来源去重，保留部分成功回执供失败恢复。"""
    if source_quote != body.text:
        raise ValueError('记账依据必须是本轮完整用户原话，不能引用图片、旧问题或助手文字')
    from .chat_attachments import attachment_evidence, read_saved_attachment, scoped_source
    if body.attachment_id:
        source = scoped_source(db, body.attachment_id, body.session_id, body.thread_id)
        evidence = attachment_evidence(db, body)
    elif turn_id:
        evidence = read_saved_attachment(db, settings, body, turn_id)
        source = scoped_source(db, evidence['id'], body.session_id, body.thread_id)
    else:
        raise ValueError('请先选择本对话中要记录的训练截图')
    snapshots = evidence.get('attachments') or [evidence]
    turn = db.get('chat_turns', body.request_id)
    if len(snapshots) == 1 and turn.get('attachment_record_result'):
        return turn['attachment_record_result']
    receipts = turn.get('attachment_record_results', {})
    for snapshot in snapshots:
        source = scoped_source(db, snapshot['id'], body.session_id, body.thread_id)
        if source['id'] not in receipts:
            receipts[source['id']] = record_one_training_attachment(db, settings, body, source, snapshot)
        if len(snapshots) == 1:
            result = receipts[source['id']]
        else:
            values = [receipts[value['id']] for value in snapshots if value['id'] in receipts]
            result = {key: sum(value.get(key, 0) for value in values)
                      for key in ('imported_sets', 'skipped_sets', 'excluded_items')}
            for key in ('record_ids', 'saved_sets', 'excluded_details', 'missing_fields', 'date_conflicts'):
                result[key] = [item for value in values for item in value.get(key, [])]
            result['record_ids'] = list(dict.fromkeys(result['record_ids']))
            result['write_status'] = 'saved' if result['record_ids'] else 'needs_confirmation' if result['missing_fields'] else 'not_saved'
            from .chat_record_receipts import receipt_content

            records = [db.get('external_sets', identity) for identity in result['record_ids']]
            result['saved_sets'] = [{key: row[key] for key in ('date', 'exercise', 'weight', 'unit', 'reps')}
                                    for row in records]
            result['card'] = {'type': 'answer', 'text': receipt_content(result, records, result['excluded_details'])['text']}
            if result['date_conflicts']:
                result['card']['text'] += '\n\n另有截图日期与“今天”不一致：' + '、'.join(sorted(set(result['date_conflicts']))) + '。这些图片要按截图日期还是今天记录？'
        db.update('chat_turns', body.request_id, attachment_record_results=receipts, attachment_record_result=result)
    return result


def record_one_training_attachment(db, settings, body, source, evidence):
    """单张截图按既有规则写入，来源行号始终属于原图，不因同轮其他图片改变。"""
    if source['kind'] != 'image':
        raise ValueError('此工具只保存训练截图中的实际组')
    training = evidence['observation'].get('training')
    if training is None:
        return {'write_status': 'not_saved', 'imported_sets': 0, 'skipped_sets': 0, 'record_ids': [],
                'saved_sets': [], 'excluded_items': 1,
                'excluded_details': [{'reason': '图片没有可记录的训练组', 'observed_text': source['filename']}],
                'missing_fields': [], 'card': {'type': 'answer', 'text': '这张图片没有可记录的训练组。'}}
    observation = ScreenshotObservation.model_validate(training)
    dates = sorted({item.date for item in observation.items if item.status == 'completed' and item.date})
    if re.search(r'今天|今日', body.text) and any(day != shanghai_today().isoformat() for day in dates):
        card = {'type': 'answer', 'text': '你说的是今天，截图日期却是' + '、'.join(dates) + '。这次要按截图日期记录，还是按今天记录？我先保留识别结果。'}
        result = {
            'write_status': 'needs_confirmation', 'imported_sets': 0, 'skipped_sets': 0,
            'record_ids': [], 'saved_sets': [], 'missing_fields': ['训练日期'], 'date_conflicts': dates, 'card': card}
        return result
    rows, excluded = [], []
    for index, item in enumerate(observation.items, 1):
        reason = exclusion_reason(item.model_dump())
        if reason:
            excluded.append({**item.model_dump(), 'reason': reason})
            continue
        rows.append({**item.model_dump(), 'screenshot_row': index, 'screenshot_sha256': source['sha256']})
    imported, skipped, records, missing = 0, 0, [], set()
    if rows:
        preview = preview_external_records(db, ExternalRecordsPreview(
            source_name='训练截图:' + source['sha256'], content=encode(rows), format='json',
            mapping={field: field for field in ('date', 'exercise', 'weight', 'reps', 'unit', 'session')}))
        preview['source'].update(kind='chat_training_screenshot', sha256=source['sha256'],
                                 chat_turn_id=body.request_id, model=settings.vision_model)
        preview['rows'], unmatched = attach_drop_stages(preview['rows'])
        excluded.extend(unmatched)
        accepted = []
        for row in preview['rows']:
            row['row_id'] = f"external-screenshot-set:{source['sha256']}:{row['raw']['screenshot_row']}"
            if row['errors'] or row['unit_inferred']:
                missing.update('日期' if '日期' in error else '实际次数' if '次数' in error else '动作或重量'
                               for error in row['errors'])
                if row['unit_inferred']:
                    missing.add('重量单位')
                excluded.append({**row['raw'], 'reason': '；'.join(row['errors']) or '重量单位未注明'})
                continue
            if date.fromisoformat(row['date']) > shanghai_today():
                missing.add('真实训练日期')
                excluded.append({**row['raw'], 'reason': '日期晚于今天'})
                continue
            accepted.append(row['row_id'])
        db.put('external_record_previews', preview['preview_id'], preview)
        if accepted:
            result = confirm_external_records(db, ExternalRecordsConfirm(
                preview_id=preview['preview_id'], accepted_row_ids=accepted))
            imported, skipped, records = result['imported_sets'], result['skipped_sets'], result['records']
            excluded.extend(result.get('superseded_rows', []))
    result = {'write_status': 'saved' if records else 'needs_confirmation' if missing else 'not_saved',
              'imported_sets': imported, 'skipped_sets': skipped, 'record_ids': [row['id'] for row in records],
              'notice': 'saved表示这些record_ids已在历史中。imported_sets是本轮新增数，skipped_sets是此前已存在而去重跳过数；saved与本轮新增0组可以同时成立。',
              'saved_sets': [{key: row[key] for key in ('date', 'exercise', 'weight', 'unit', 'reps')} for row in records],
              'excluded_items': len(excluded), 'excluded_details': excluded, 'missing_fields': sorted(missing)}
    from .chat_record_receipts import receipt_content

    result['card'] = {'type': 'answer', 'text': receipt_content(result, records, excluded)['text']}
    return result


def with_record_receipt(card, receipt, db=None, turn=None):
    """保存回执独立于分析结果展示；分析失败不质疑或覆盖已提交的数据。"""
    if not receipt:
        return card
    card = {**(card or {'type': 'answer', 'text': ''})}
    from .chat_record_receipts import receipt_content

    records = [db.get('external_sets', identity) for identity in receipt.get('record_ids', [])] if db else receipt.get('saved_sets', [])
    records = list({row.get('id', str(index)): row for index, row in enumerate(records) if row}.values())
    excluded = receipt.get('excluded_details')
    if excluded is None:
        items = (((turn or {}).get('attachment') or {}).get('observation', {}).get('training') or {}).get('items', [])
        excluded = [{**item, 'reason': reason} for item in items if (reason := exclusion_reason(item))]
    content = receipt_content(receipt, records, excluded)
    if db and not records and receipt.get('record_ids') and all(db.get('external_duplicate_sets', identity) for identity in receipt['record_ids']):
        content.update(text='这份旧截图记录已归档，历史统计以保留的版本为准。',
                       header='这份旧截图记录已归档，历史统计以保留的版本为准。', write_status='archived')
    if db and records:
        from .chat_record_identity import matching_screenshot_records

        with db.connect() as conn:
            if matching_screenshot_records(conn, records, {row['source']['id'] for row in records}):
                content['duplicate_warning'] = '历史中还存在这份训练的重复截图记录，尚未合并；本次表格仅展示这份记录。'
    def without_history(child):
        """本次回执不混入全库历史；原始查询仍在运行详情和历史查询中保留。"""
        return {**child, 'cards': [without_history(row) for row in child.get('cards', []) if row.get('type') not in {'record_receipt', 'record_feedback'} and not row.get('performances')]}
    children = without_history(card)['cards']
    feedback = card.get('text', '')
    card['text'] = ''
    if feedback and feedback.strip() != receipt['card']['text'].strip() and (card.get('quality') or {}).get('status') not in {'unverified', 'blocked'}:
        children.append({'type': 'record_feedback', 'text': feedback})
    card['cards'] = [{'type': 'record_receipt', 'text': content['text'],
                     'record_receipt': {**content, 'imported_sets': receipt.get('imported_sets', 0),
                                        'skipped_sets': receipt.get('skipped_sets', 0)}}, *children]
    return card
