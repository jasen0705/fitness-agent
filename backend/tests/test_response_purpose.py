"""失败恢复保留本轮目的及原记录；脚本只证明调用链，不证明模型理解质量。"""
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


@pytest.mark.parametrize('user_query', [
    '接下来怎么安排比较合适？', '照前面的情况继续吗？', '我想听你分析一下该继续还是休息',
    '那你怎么看？', '查询上一场训练', '先不安排，把已经完成的列出来',
])
@pytest.mark.parametrize('failure', ['blocked', 'unverified'])
def test_failure_does_not_replace_current_purpose_with_record_lookup(app, user_query, failure):
    """同一证据可服务不同任务；失败时不执行关键词路由、不泄露被拒正文、不丢记录。"""
    db = app.state.db
    preview = preview_external_records(db, ExternalRecordsPreview(source_name='合成记录',
        content='日期,动作,重量,次数,单位\n2026-10-14,划船,0,8,kg', format='csv'))
    confirm_external_records(db, ExternalRecordsConfirm(preview_id=preview['preview_id'],
        accepted_row_ids=[row['row_id'] for row in preview['rows']]))
    before = deepcopy(db.list('external_sets'))
    provider = reviewing([call('get_history'), answer('UNSUPPORTED_ACTION_MARKER'),
                          verdict('block') if failure == 'blocked' else answer('{bad')])
    card, _, stored = run(db, provider, text=user_query)
    assert user_query in card['text'] and '重新分析这个问题' in card['text']
    assert '按你的历史记录整理如下' not in card['text']
    assert 'UNSUPPORTED_ACTION_MARKER' not in card['text']
    assert card['response_incomplete'] and card['quality']['status'] == failure
    assert any(child.get('performances') for child in card['cards'])
    turn = {'id': 'synthetic-failure', 'text': user_query, 'card': card}
    for _ in range(2):
        turn = public_turn(db, turn)
        assert user_query in turn['card']['text'] and turn['card']['response_incomplete']
    assert db.list('external_sets') == before
    assert stored[-1][-1]['content'] == card['text']


def test_successful_analysis_is_not_replaced_by_its_supporting_history(app):
    """审核成功保留主Agent分析，查询取证不强制切换成历史展示。"""
    provider = reviewing([call('get_history'), answer('我还缺少会影响判断的当前恢复情况，你现在感觉怎样？'), verdict()])
    card, _, _ = run(app.state.db, provider, text='根据已有信息分析下一步')
    assert '恢复情况' in card['text'] and not card['response_incomplete']
    assert card['quality']['status'] == 'passed'
