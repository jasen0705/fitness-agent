"""饮食查询的显示顺序与后续编号操作共用同一份记录定位。"""
import re

from .chat_training_records import table_cell
from .context_management import history_groups
from .personal_records import LOCAL_OWNER, active_meal_refs
from .system_actions import RECEIPT_TOOLS

MEAL_LIST_LIMIT = 12
MEALS = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐", "other": "其他"}
ORDINAL = re.compile(r"第\s*([0-9０-９一二两三四五六七八九十]+)\s*(?:条|笔|行)|(?:编号|记录号)\s*([0-9０-９]+)|首条|最后一条")
CHINESE_DIGITS = {char: value for value, char in enumerate("零一二三四五六七八九")} | {"两": 2}
DELETE_WORD = re.compile(r'删|移除|去掉|不留|不保留|不用留|不要了')
KEEP_WORD = re.compile(r'(?:别|不要|不用|不|无需|不能)\s*(?:再\s*)?(?:删|移除|去掉)|(?<!不)保留|留着|不动')


def numbered_meal_table(facts):
    """从本轮实际查询生成唯一编号表，正文与持久化顺序同时产生。"""
    if any(fact['tool'] in RECEIPT_TOOLS and fact['result'].get('write') for fact in facts):
        return '', []
    records = {}
    for fact in facts:
        result = fact['result']
        if fact['tool'] == 'system_action' and result.get('action') == 'GET /api/personal-records':
            result = result.get('result', {})
        elif fact['tool'] != 'get_personal_records':
            continue
        for row in result.get('records', []):
            if row['record'].get('kind') == 'meal' and row['record'].get('use_for_planning') and not row['deleted_at']:
                records[row['id']] = row['record']
    if not records:
        return '', []
    chosen = list(records.items())[:MEAL_LIST_LIMIT]
    lines = ['**饮食记录**', '', '| 编号 | 日期 | 餐次 | 食物 |', '| --- | --- | --- | --- |']
    for number, (_, record) in enumerate(chosen, start=1):
        foods = '、'.join(item['name'][:40] for item in record['items'][:6])
        if len(record['items']) > 6:
            foods += ' 等'
        lines.append(f"| 第 {number} 条 | {record['event_date']} | {MEALS[record['meal']]} | {table_cell(foods)} |")
    if len(records) > len(chosen):
        lines.append(f'\n本表列出前 {MEAL_LIST_LIMIT} 条。')
    return '\n'.join(lines), [identity for identity, _ in chosen]


def shown_meal_ids(groups):
    """只信任同一聊天中由系统生成并实际显示的编号表。"""
    return next((group['shown_meal_ids'] for group in reversed(groups) if group.get('shown_meal_ids')), [])


def meal_positions(text):
    """识别显式记录序号，供写入校验使用。"""
    positions = set()
    for match in ORDINAL.finditer(text):
        token = match[1] or match[2]
        if match[0] == '最后一条':
            positions.add(-1)
        elif match[0] == '首条':
            positions.add(1)
        elif token.isdecimal():
            positions.add(int(token))
        elif '十' in token:
            tens, _, units = token.partition('十')
            positions.add(CHINESE_DIGITS.get(tens, 1 if not tens else 0) * 10 + CHINESE_DIGITS.get(units, 0))
        else:
            positions.add(CHINESE_DIGITS.get(token, 0))
    return positions


def validate_meal_position(db, message, action, parameters, quote):
    """编号更正只能写入可见表格对应的记录，不允许改用本轮查询顺序。"""
    if action not in {'PUT /api/personal-records/{identity}', 'POST /api/personal-records/{identity}/{operation}'}:
        return
    if not meal_positions(message.text):
        return
    path = parameters.get('path', {})
    if not isinstance(path, dict) or not isinstance(path.get('identity'), str):
        return  # 正式接口负责路径格式与必填校验。
    identity = path['identity']
    with db.connect() as conn:
        row = conn.execute('SELECT kind FROM personal_records WHERE owner_id=? AND id=?', (LOCAL_OWNER, identity)).fetchone()
    listed = shown_meal_ids(history_groups(db, message))
    if not listed and (row is None or row['kind'] != 'meal'):
        return
    if not listed:
        raise ValueError('上次没有可定位的饮食编号表。请按食物名或餐次确认目标，不能按查询顺序修改。')
    selected = meal_positions(quote)
    if len(selected) != 1:
        raise ValueError('每次操作须引用带有该条编号的用户原话，只包含一个编号。')
    if path.get('operation') == 'delete' and (not DELETE_WORD.search(quote) or KEEP_WORD.search(quote)):
        raise ValueError('删除须引用同一条编号及明确删除意图，保留条目的原话不能用于删除。')
    number = selected.pop()
    if number == -1:
        number = len(listed)
    if not 1 <= number <= len(listed) or listed[number - 1] != identity:
        raise ValueError('编号与上次显示的记录不一致，请按上次饮食编号表重新选择目标。')
    if not active_meal_refs(db, [identity], include_deleted=path.get('operation') == 'restore'):
        raise ValueError('该编号对应的饮食记录当前不可用，请先核对记录状态。')
