"""训记记录作为既有安排直接复用：按记录训练名称取完整上次场次，不依赖本地方案。"""
from copy import deepcopy
import json

import pytest
from test_agents import ScriptedProvider, call, run
from test_conversation import app as conversation_app

from fitness_agent.agent_tools import AgentTools, HistoryQuery
from fitness_agent.conversation import Message
from fitness_agent.external_records import (
    ExternalRecordsConfirm,
    ExternalRecordsPreview,
    confirm_external_records,
    preview_external_records,
)

app = conversation_app


def import_records(db, title):
    """通过实际导入链建立记录，训练标题有意义但动作名不包含该标题。"""
    content = ('date,session,exercise,weight,reps,unit\n'
               f'2026-10-01,{title},合成动作甲,80,8,kg\n'
               f'2026-10-30,{title},合成动作乙,0,10,kg\n'
               f'2026-10-30,{title},合成动作乙,0,10,kg\n'
               f'2026-10-30,{title},合成动作甲,,8,kg\n'
               '2026-11-01,另一次训练,合成动作甲,100,6,kg')
    preview = preview_external_records(db, ExternalRecordsPreview(source_name='合成截图记录', content=content, format='csv'))
    confirm_external_records(db, ExternalRecordsConfirm(preview_id=preview['preview_id'],
        accepted_row_ids=[row['row_id'] for row in preview['rows']]))


@pytest.mark.parametrize('title', ['上肢A', '晨间训练', 'Pull routine'])
def test_named_recorded_workout_is_complete_and_reused_without_local_objects(app, title):
    """真实检索按标题取上次全部动作和组，保留顺序/零/缺失，直接回交而不创建本地对象。"""
    db = app.state.db
    import_records(db, title)
    before = deepcopy(db.list('external_sets'))

    def show_record(messages, tools):
        """检查实际工具结果；替身不证明真实模型的语义选路质量。"""
        result = json.loads(messages[-1]['content'])
        assert result['summary']['matched_sessions_count'] == 1
        assert result['summary']['recorded_sets_count'] == 3
        assert [row['name'] for row in result['performances']] == ['合成动作乙', '合成动作甲']
        assert all(row['session_title'] == title and row['date'] == '2026-10-30' for row in result['performances'])
        assert result['performances'][0]['sets'][0]['weight_kg'] == 0
        assert result['performances'][1]['sets'][0]['weight_kg'] is None
        return {'role': 'assistant', 'content': '这次沿用上次记录中的原动作和组次。'}

    provider = ScriptedProvider([call('load_tools', {'names': ['get_history']}),
        call('get_history', {'query': title, 'limit': 1}), show_record])
    provider.settings.chat_coach_backend = 'gymcoach'
    provider.settings.chat_tool_mode = 'progressive'
    result, _, _ = run(db, provider, text=f'按照上次{title}的来')
    assert result['agent_usage'] == {'model_calls': 3, 'tool_calls': 2, 'delegations': 0}
    assert not any(db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'personal_training_proposals'))
    assert db.list('external_sets') == before


def test_recorded_title_search_preserves_action_search_and_excludes_archived_sessions(app):
    """动作检索仍按动作取数；原场次归档后不把其残留组当成上次训练。"""
    db = app.state.db
    import_records(db, '上肢A')
    tools = AgentTools(db, Message(text='沿用历史', request_id='recorded-workout-test'), [])
    action = tools.history(HistoryQuery(query='合成动作甲', limit=1))
    assert action['performances'][0]['date'] == '2026-11-01'
    latest = tools.history(HistoryQuery(query='上肢A', limit=1))['performances'][0]['session_id']
    db.update('external_sessions', latest, deleted_at='2026-11-03')
    older = tools.history(HistoryQuery(query='上肢A', limit=1))
    assert older['summary']['recorded_sets_count'] == 1
    assert older['performances'][0]['date'] == '2026-10-01'
