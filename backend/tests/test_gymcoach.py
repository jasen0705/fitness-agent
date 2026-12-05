"""GymCoach 接入的本地行为验收：真实上下文和工具流程，模型网络使用脚本替身。"""
import json
from copy import deepcopy
from datetime import date
from uuid import uuid4

import pytest
from fastapi import HTTPException
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app
from test_chat_attachments import approved, training_reading, upload
from test_chat_attachments import setup as attachment_setup

from fitness_agent.db import Database
from fitness_agent.gymcoach import build_coach_payload, coach_guidance
from fitness_agent.agents import FitnessAgent
from fitness_agent.conversation import Message
from fitness_agent.handoff_context import HandoffSelection, select_handoff

app = conversation_app
setup = attachment_setup


def seed(db, identity, day, weight=20):
    """只写合成实际组，保留原始零值与缺失，不创建个人健康资料。"""
    source = {'id': 'synthetic-source', 'name': '合成记录'}
    db.put('external_sessions', identity, {'id': identity, 'date': day, 'source': source})
    db.put('external_sets', identity, {'id': identity, 'session_id': identity, 'date': day,
        'exercise': '合成划船', 'weight': weight, 'unit': 'kg', 'weight_kg': weight, 'reps': 8,
        'row_index': 1, 'source': source})


def coach_provider(responses):
    """启用真实教练路径；即使旧配置开启复查，也不能覆盖直接生成的回答。"""
    provider = ScriptedProvider(responses)
    provider.settings.chat_coach_backend = 'gymcoach'
    provider.settings.chat_review_enabled = True
    return provider


def test_payload_uses_bounded_actual_records_and_keeps_unknowns(tmp_path):
    """时间窗外和归档记录排除，明细省略不丢全窗统计，零与缺失不互换。"""
    db = Database(tmp_path / 'coach.sqlite3')
    seed(db, 'old', '2026-07-01', 90)
    for index in range(100):
        seed(db, f'actual-{index}', '2026-11-02', None if index == 1 else 0)
    seed(db, 'archived', '2026-11-02', 90)
    db.update('external_sessions', 'archived', deleted_at='2026-11-03')
    before = deepcopy(db.list('external_sets'))
    context = build_coach_payload(db, {'current_date': '2026-11-03'})
    assert context['coverage']['recordedSets'] == 100
    assert context['weekCurrent']['recorded_sets'] == 100
    assert context['weekPrevious']['recorded_sets'] == 0
    summary = context['recentProgress']['summary']
    assert summary['missing_weight_sets'] == 1
    assert summary['volume_kg_reps'] == 0
    assert context['recentProgress'].get('records_truncated')
    assert context['latestReadiness'] is None and 'activeProgram' not in context
    assert 'currentSession' not in context and db.list('external_sets') == before


@pytest.mark.parametrize('question', ['明天怎么练比较合适？', '接下来呢？', '照刚才那个情况你建议怎么安排？',
                                     '查一下昨天练了什么', '先别安排，把训练记录给我看看'])
def test_coach_gets_actual_context_and_preserves_generated_answer(app, monkeypatch, question):
    """不同问法走同一原生调用路径；只证明输入与输出通路，不把替身回答算模型质量。"""
    monkeypatch.setattr('fitness_agent.training_analytics.shanghai_today', lambda: date(2026, 11, 3))
    seed(app.state.db, 'latest', '2026-11-02')
    answer = '本轮模型针对当前诉求生成的回答'

    def respond(messages, tools):
        """检查真正送入模型的上下文，并返回普通文本。"""
        assert 'evidence-based strength and hypertrophy coach' in messages[0]['content']
        current = next(json.loads(row['content'])['current_state'] for row in messages
                       if row['role'] == 'user' and row['content'].startswith('{"current_state"'))
        assert current['coachContext']['weekCurrent']['recorded_sets'] == 1
        assert messages[-1]['content'] == question
        return {'role': 'assistant', 'content': answer}

    provider = coach_provider([respond])
    card, steps, _ = run(app.state.db, provider, text=question)
    assert card['text'] == answer and not card['response_incomplete']
    assert card['quality']['status'] == 'not_required'
    assert card['agent_usage']['model_calls'] == 1 and card['quality']['review_calls'] == 0
    assert card['context_manifest']['coach_backend'] == 'gymcoach'
    assert not any(step[0] == 'reviewer' for step in steps)


def test_failed_prefill_is_not_empty_history_and_tools_can_recover(app, monkeypatch):
    """预装读取失败仍保留本轮问题，随后由真实历史工具补查，不返回伪造的空表。"""
    def fail(db, context):
        """模拟已知读取失败，不请求任何外部模型。"""
        raise HTTPException(503, '合成数据库读取失败')

    monkeypatch.setattr('fitness_agent.gymcoach.build_coach_payload', fail)
    seed(app.state.db, 'known', '2026-11-02')

    def recovered(messages, tools):
        """模型收到真实工具结果后仍有机会回答原始问题。"""
        result = json.loads(messages[-1]['content'])
        assert result['summary']['recorded_sets_count'] == 1
        return {'role': 'assistant', 'content': '根据已经读到的一组记录继续分析。'}

    provider = coach_provider([call('get_history'), recovered])
    card, _, _ = run(app.state.db, provider, text='结合以前记录分析一下')
    assert '继续分析' in card['text']
    assert any(row['tool'] == 'coach_context' and not row['success'] for row in card['trace'])
    assert len(app.state.db.list('external_sets')) == 1


@pytest.mark.parametrize('has_history', [False, True])
@pytest.mark.parametrize('question, show_records', [('我明天练背', False), ('那接下来呢？', False), ('查一下前几次都练了什么', True)])
def test_empty_saved_arrangements_preserve_history_and_do_not_require_creation(app, question, show_records, has_history):
    """真实空目录不阻断后续查记录或回答，且不自动建安排；不验证替身的语义判断能力。"""
    if has_history:
        seed(app.state.db, 'previous', '2026-11-02')

    def read_history(messages, tools):
        """空安排只表达目录状态，原始问题仍保留，历史读取可以继续。"""
        catalog = json.loads(messages[-1]['content'])
        assert catalog['sheets_page']['total'] == 0 and catalog['active_sessions'] == []
        assert '不是训练历史' in catalog['notice'] and '不要求用户先保存安排' in catalog['notice']
        assert any(row['role'] == 'user' and row['content'] == question for row in messages)
        return call('get_history', {'show_records': show_records}, call_id='history-after-empty-catalog')

    def respond(messages, tools):
        """按真实查询结果生成脚本回复，区分无匹配记录与未保存安排。"""
        history = json.loads(messages[-1]['content'])
        assert history['summary']['recorded_sets_count'] == int(has_history)
        return {'role': 'assistant', 'content': '已经读到实际记录。' if has_history else '本次查询没有匹配的实际记录。'}

    provider = coach_provider([call('get_training_state'), read_history, respond])
    card, _, _ = run(app.state.db, provider, text=question)
    assert card['agent_usage']['model_calls'] == 3 and not card['response_incomplete']
    assert not app.state.db.list('sheets') and not app.state.db.list('sessions')
    assert len(app.state.db.list('external_sets')) == int(has_history)
    history_cards = [child for child in card['cards'] if child.get('performances')]
    assert len(history_cards) == int(has_history and show_records)


def test_coach_recording_uses_real_receipt_and_retries_do_not_duplicate(setup):
    """新教练路径保留真实截图写入、重复请求幂等与逐组零值，不复制上游只读限制。"""
    app, client, _, providers, perception, settings = setup
    settings.chat_coach_backend = 'gymcoach'
    settings.chat_review_enabled = True
    perception.reading, perception.record = training_reading(), True
    attachment = upload(client).json()
    body = approved(client, attachment, text='记录一下吧')
    response = client.post('/api/chat', json=body)
    assert response.status_code == 200, response.text
    rows = deepcopy(app.state.db.list('external_sets'))
    assert len(rows) == 4 and any(row['weight'] == 0 for row in rows)
    assert any(row['weight'] is None for row in rows)
    assert client.post('/api/chat', json=body).status_code == 200
    assert app.state.db.list('external_sets') == rows
    receipt = app.state.db.get('chat_turns', body['request_id'])['attachment_record_result']
    assert receipt['write_status'] == 'saved' and len(receipt['record_ids']) == 4
    assert all('You are advisory only.' not in model.seen[0][0][0]['content'] for model in providers)


def test_upstream_prompt_is_adapted_to_actual_tools():
    """运行时确实加载上游提示词；不存在的产品入口与只读承诺不会进入当前模型。"""
    prompt = coach_guidance()
    assert 'Be concise and practical' in prompt
    assert 'Reply in the language the trainee writes in' in prompt
    assert 'You are advisory only.' not in prompt and 'Programs page' not in prompt
    assert 'successful write receipt' in prompt


def test_coach_context_handoff_is_explicit_available_and_copied():
    """新增教练快照可按声明交接；不默认共享，不接受不存在字段，也不能改回父状态。"""
    state = {'current_date': '2026-11-03', 'coachContext': {'coverage': {'recordedSets': 1}}}
    empty = select_handoff(HandoffSelection(), state, [], [])
    assert 'coachContext' not in empty['current_state']
    selected = select_handoff(HandoffSelection(state_keys=['coachContext']), state, [], [])
    selected['current_state']['coachContext']['coverage']['recordedSets'] = 9
    assert state['coachContext']['coverage']['recordedSets'] == 1
    with pytest.raises(ValueError, match='当前不可用'):
        select_handoff(HandoffSelection(state_keys=['coachContext']), {}, [], [])


@pytest.mark.parametrize('question', ['根据上次记录准备训练候选，我明天练背',
                                     '按已经练过的内容拟一份可确认的安排，先别采用',
                                     '就照前面的记录建个候选吧'])
def test_new_candidate_needs_no_saved_template_and_keeps_unknown_execution_values(app, monkeypatch, question):
    """真实新建工具链从零生成候选；替身指定委派，不据此声称模型已经学会选路。"""
    monkeypatch.setattr('fitness_agent.training_analytics.shanghai_today', lambda: date(2026, 11, 3))
    seed(app.state.db, 'previous', '2026-11-02')

    def read_context(messages, tools):
        """子角色能收到显式共享的快照，并首轮获得三个个人候选工具。"""
        shared = json.loads(messages[1]['content'])
        assert shared['user_request'] == question
        assert shared['current_state']['coachContext']['coverage']['recordedSets'] == 1
        assert {item['function']['name'] for item in tools} == {
            'get_personal_training_context', 'get_personal_training_proposal', 'propose_personal_training'}
        return call('get_personal_training_context', {'exercises': [{'name': '合成划船'}]})

    def create_candidate(messages, tools):
        """根据本轮真实上下文绑定版本；缺失负荷不从历史数字自行补成执行参数。"""
        context = json.loads(messages[-1]['content'])
        assert context['history'][0]['recorded_sets'] == 1
        return call('propose_personal_training', {
            'plan': {'title': '合成训练候选', 'items': [{'name': '合成划船', 'weight_kg': None}]},
            'start_date': context['query']['start_date'], 'end_date': context['query']['end_date'],
            'context_version': context['context_version'], 'source_quote': question,
            'reason': '按本人要求从实际记录准备候选', 'fallback': '核对缺失参数后再执行',
        })

    provider = coach_provider([
        call('delegate', {'agent': 'training', 'operation': 'personal_training', 'task': question,
                          'context': {'state_keys': ['coachContext']}}),
        read_context, create_candidate, {'role': 'assistant', 'content': '候选已生成，未知参数留空。'},
        {'role': 'assistant', 'content': '已生成可编辑候选，尚未采用或开始。'},
    ])
    provider.settings.chat_tool_mode = 'progressive'
    agent = FitnessAgent(provider, app.state.db, Message(text=question, request_id=str(uuid4())), lambda *args: None)
    card = agent.run()
    assert card['agent_usage']['model_calls'] == 5
    assert not any(row.get('success') is False for row in card['trace'])
    candidate = card['cards'][0]['personal_training']
    assert candidate['status'] == 'pending' and candidate['plan']['items'][0]['weight_kg'] is None
    assert len(app.state.db.list('personal_training_proposals')) == 1
    assert not any(app.state.db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))
