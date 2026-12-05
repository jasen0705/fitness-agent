"""失败恢复保留本轮目的及原记录；脚本只证明调用链，不证明模型理解质量。"""
import json
from copy import deepcopy

import pytest
from test_agents import call, run
from test_answer_quality import answer, reviewing, verdict
from test_answer_quality import app as conversation_app

app = conversation_app

from fitness_agent.conversation import public_turn
from fitness_agent.external_records import (
    ExternalRecordsConfirm,
    ExternalRecordsPreview,
    confirm_external_records,
    preview_external_records,
)


@pytest.fixture
def actual_history(app):
    """为建议和查记录使用同一份真实可读的合成历史。"""
    db = app.state.db
    preview = preview_external_records(db, ExternalRecordsPreview(source_name='合成记录',
        content='日期,动作,重量,次数,单位\n2026-10-14,划船,0,8,kg', format='csv'))
    confirm_external_records(db, ExternalRecordsConfirm(preview_id=preview['preview_id'],
        accepted_row_ids=[row['row_id'] for row in preview['rows']]))
    return db


@pytest.mark.parametrize('user_query, show_records', [
    ('看下训练记录，帮我想想下次怎么安排', False), ('照前面的情况继续吗？', False),
    ('我想听你分析一下该继续还是休息', False), ('那你怎么看？', False),
    ('查询上一场训练', True), ('先不安排，把已经完成的列出来', True),
])
@pytest.mark.parametrize('failure', ['blocked', 'unverified'])
def test_failure_does_not_replace_current_purpose_with_record_lookup(actual_history, user_query, show_records, failure):
    """失败后只展示显式选择交付的记录；所有调用仍保有同样的证据。"""
    db = actual_history
    before = deepcopy(db.list('external_sets'))
    provider = reviewing([call('get_history', {'show_records': True} if show_records else {}), answer('UNSUPPORTED_ACTION_MARKER'),
                          verdict('block') if failure == 'blocked' else answer('{bad')])
    card, _, stored = run(db, provider, text=user_query)
    assert user_query in card['text']
    assert ('明细见下表' in card['text']) is show_records
    assert ('重新分析这个问题' in card['text']) is not show_records
    assert 'UNSUPPORTED_ACTION_MARKER' not in card['text']
    assert card['response_incomplete'] and card['quality']['status'] == failure
    assert len(card['cards']) == int(show_records)
    tool_evidence = next(json.loads(row['content']) for row in provider.seen[1][0] if row['role'] == 'tool')
    assert tool_evidence['summary']['recorded_sets_count'] == 1
    turn = {'id': 'synthetic-failure', 'text': user_query, 'card': card}
    for _ in range(2):
        turn = public_turn(db, turn)
        assert user_query in turn['card']['text'] and turn['card']['response_incomplete']
    assert db.list('external_sets') == before
    assert stored[-1][-1]['content'] == card['text']


@pytest.mark.parametrize('query, show_records', [
    ('根据已有信息分析下一步', False), ('把上次完成的逐组给我看看', True),
    ('那上一次也列一下', True), ('比较最近两次的训练记录', False),
])
def test_history_evidence_and_delivered_card_are_independent(actual_history, query, show_records):
    """不同目的使用相同的结构化证据；只有显式工具参数使主 Agent 交付表格。"""
    answer_text = '查到一组实际记录。' if show_records else '我还缺少会影响判断的当前恢复情况，你现在感觉怎样？'
    provider = reviewing([call('get_history', {'show_records': show_records}), answer(answer_text), verdict()])
    card, _, _ = run(actual_history, provider, text=query)
    assert card['text'] == answer_text and not card['response_incomplete']
    assert len(card['cards']) == int(show_records)
    if show_records:
        assert card['cards'][0]['show_training_records'] is True
        assert card['cards'][0]['performances'][0]['sets'][0]['reps'] == 8
    assert card['quality']['status'] == 'passed'
