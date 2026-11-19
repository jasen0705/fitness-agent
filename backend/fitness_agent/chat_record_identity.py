"""同一份训练截图换文件上传时，按完整逐组内容识别已有记录。"""
import hashlib
import json
import re
import unicodedata
from collections import defaultdict


def screenshot_signature(rows):
    """完整场次的多重集包含重复组数量；只统一排版和数值写法，不合并不同动作或场次。"""
    values = []
    for row in rows:
        raw = row.get('raw') or row
        exercise = re.sub(r'\s+', '', unicodedata.normalize('NFKC', raw['exercise'])).casefold()
        weight = raw.get('weight')
        value = [raw.get('date'), raw.get('session') or '', exercise,
                 float(weight) if weight is not None else None,
                 (raw.get('unit') or '').casefold() if weight is not None else '', int(float(raw['reps']))]
        if row.get('drop_stages'):
            value.append([(stage['weight'], stage['unit'], stage['reps']) for stage in row['drop_stages']])
        values.append(value)
    return hashlib.sha256(json.dumps(sorted(values, key=lambda item: json.dumps(item)), ensure_ascii=False).encode()).hexdigest()


def matching_screenshot_records(conn, rows, excluded_sources=()):
    """事务内只匹配聊天截图的完整记录，不把一场里的同重量多组去重，也不跨场次拼凑。"""
    signature = screenshot_signature(rows)
    if not excluded_sources:
        alias = conn.execute("SELECT data FROM entities WHERE kind='external_screenshot_aliases' AND id=?", (signature,)).fetchone()
        if alias:
            identities = json.loads(alias[0])['record_ids']
            records = [conn.execute("SELECT data FROM entities WHERE kind='external_sets' AND id=?", (identity,)).fetchone() for identity in identities]
            if records and all(records):
                return [json.loads(row[0]) for row in records]
    sources = defaultdict(list)
    for (data,) in conn.execute("SELECT data FROM entities WHERE kind='external_sets' AND json_extract(data,'$.source.kind')='chat_training_screenshot'"):
        row = json.loads(data)
        if row['source']['id'] in excluded_sources:
            continue
        sources[row['source']['id']].append(row)
    if rows and not excluded_sources:
        digest = rows[0].get('raw', {}).get('screenshot_sha256')
        if digest:
            exact = [row for group in sources.values() for row in group if row['source'].get('sha256') == digest]
            if exact:
                return sorted(exact, key=lambda row: row['row_index'])
    for records in sorted(sources.values(), key=lambda group: max(row['imported_at'] for row in group), reverse=True):
        if len(records) == len(rows) and screenshot_signature(records) == signature:
            return sorted(records, key=lambda row: row['row_index'])
    return []
