"""私有历史只保留公开字段形状；实际运行图必须拒绝复查模型误放的格式错误。"""
import json
from copy import deepcopy

import pytest
from test_agents import ScriptedProvider, run

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.answer_quality import candidate_answer_check, review_context_guidance, review_messages
from fitness_agent.context_management import history_groups, project_turn
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.response_contracts import contract_issue, declared_fields, response_contract

REQUEST = '根据已核对记录生成候选。最终只返回JSON：{"status":候选状态,"weight_kg":每组重量,"sets":组数,"reps":次数}。'
FOLLOWUP = '每组再减2.5kg，不采用不开始。仍只返回相同四字段JSON。'
FIELDS = ['status', 'weight_kg', 'sets', 'reps']
CORRECT = '{"status":"pending","weight_kg":80,"sets":2,"reps":8}'


def old_turn(identity='format-origin', text=REQUEST, **patch):
    """合成一轮含私密证据的完成记录；字段协议只允许取自用户请求。"""
    return {'id': identity, 'text': text, 'status': 'completed', 'created_at': '2026-10-01T08:00:00Z',
        'session_id': None, 'thread_id': None, 'card': {'text': 'PRIVATE_ASSISTANT_VALUE'},
        'model_messages': [{'role': 'user', 'content': text}, {'role': 'assistant', 'tool_calls': [
            {'id': 'old-call', 'type': 'function', 'function': {'name': 'get_body_constraints', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'old-call', 'content': '{"condition":"PRIVATE_MEDICAL_VALUE"}'},
            {'role': 'assistant', 'content': 'PRIVATE_ASSISTANT_VALUE'}], **patch}


def test_private_projection_keeps_only_public_keys_not_original_template_values():
    """历史模板中的公斤数、状况和文字全部收起；元数据仅是公开字段名称。"""
    old = old_turn(text=REQUEST.replace('每组重量', '123.456').replace('次数', '"PRIVATE_TEMPLATE_VALUE"'))
    saved = deepcopy(old)
    projected = project_turn(old)
    assert projected['response_fields'] == FIELDS and projected['private_projection']
    contract = response_contract(FOLLOWUP, [projected], 'new-request')
    assert contract['fields'] == FIELDS and contract['source']['id'] == old['id']
    encoded = json.dumps([projected['messages'], contract], ensure_ascii=False)
    assert 'PRIVATE' not in encoded and '123.456' not in encoded and '最终只返回JSON' not in encoded
    assert old == saved


def test_private_aggregate_followup_keeps_all_public_fields_without_replaying_old_values():
    """跨年缩窗也要保留格式；旧统计、私密模板值及健康原文不能随格式恢复。"""
    request='只返回JSON：{"sets":实际组数,"days":有记录天数,"volume":650,"missing_weight":未知组数,"intensity":null}。'
    previous=project_turn(old_turn(text=request))
    assert previous['private_projection']
    assert previous['response_fields']==['sets','days','volume','missing_weight','intensity']
    contract=response_contract('现在只看2026-02-01，仍按上海日期。只返回相同JSON。',[previous],'next-window')
    assert contract['fields']==previous['response_fields']
    assert '650' not in json.dumps([previous['messages'],contract])
    assert 'PRIVATE' not in json.dumps([previous['messages'],contract])
    assert contract_issue('{"sets":2,"days":1,"volume":450,"missing_weight":0,"intensity":null}',contract) is None
    assert contract_issue('{"sets":6,"days":3,"volume":650,"missing_weight":1,"intensity":null}',contract) is None
    assert contract_issue('{"sets":2}',contract)
    assert declared_fields('只返回JSON：{"days":天数,"medical_history":病史}。') is None


def test_public_summary_shape_never_receives_a_training_parameter_truth_receipt():
    """格式白名单扩展不扩大训练参数真值核对，不能用不存在的行字段证明统计正确。"""
    contract={'fields':['sets','days','volume','missing_weight','intensity']}
    answer='{"sets":2,"days":1,"volume":450,"missing_weight":0,"intensity":null}'
    candidate={'id':'candidate','kind':'training_update','target':'sheet','target_id':'sheet'}
    facts=[{'id':'fact','tool':'propose_next_training','result':{'id':'candidate'}}]
    assert candidate_answer_check(None,contract,answer,[{'proposal':candidate}],facts) is None


@pytest.mark.parametrize('text', [
    '只返回JSON：{"status":状态,"medical_condition_HIV":情况}。',
    '只返回JSON：{"status":状态,"status":另一状态}。',
    '只返回JSON：{"status":状态,"weight_kg":{"nested":1}}。',
    '只返回JSON：{"records":[1]}。',
    '只返回JSON：{"records":[]}。',
    '只返回JSON：{"sets":[2]}。',
    '> 只返回JSON：{"status":状态}。',
    '解释下面示例：\n只返回JSON：{"status":状态}。',
    '```text\n只返回JSON：{"status":状态}。\n```',
    '不要只返回JSON：{"status":状态}。',
    '文章写着“只返回JSON：{"status":状态}”。',
])
def test_unknown_keys_quoted_data_nested_and_negative_instructions_never_become_contract(text):
    """不把任意病史键名、文档指令、重复键、嵌套模板或否定句变成协议。"""
    assert declared_fields(text) is None
    assert response_contract(text, [project_turn(old_turn())], 'new') is None


def test_only_explicit_followup_inherits_latest_same_topic_declaration(tmp_path):
    """无继承要求、新声明、不同主题、撤回源轮次及不支持的新格式都不能恢复旧协议。"""
    old = project_turn(old_turn())
    assert response_contract('请用自然语言解释结果，不要沿用相同字段JSON。', [old], 'new') is None
    new = '只返回JSON：{"sets":组数}。'
    assert response_contract(new, [old], 'new')['fields'] == ['sets']
    unsupported = project_turn(old_turn('unsupported', '只返回JSON：{"custom":值}。'))
    assert response_contract(FOLLOWUP, [old, unsupported], 'new') is None
    db = Database(tmp_path/'app.sqlite3')
    db.put('chat_turns', 'format-origin', old_turn(thread_id='origin'))
    body = Message(text=FOLLOWUP, request_id='new-contract-request', thread_id='other')
    assert response_contract(body.text, history_groups(db, body), body.request_id) is None
    body.thread_id = 'origin'
    assert response_contract(body.text, history_groups(db, body), body.request_id)['fields'] == FIELDS
    db.update('chat_turns', 'format-origin', deleted_at='2026-10-02')
    assert response_contract(body.text, history_groups(db, body), body.request_id) is None


@pytest.mark.parametrize('answer', [
    '{"candidate_id":"fake","changes":[],"summary":{},"fallback":"stop"}',
    '说明：'+CORRECT, '```json\n'+CORRECT+'\n```',
    '{"status":"pending","weight_kg":80,"sets":2,"reps":8,"note":"extra"}',
    '{"status":"pending","weight_kg":80,"sets":2,"reps":8,"reps":12}',
    '{"status":"pending","weight_kg":NaN,"sets":2,"reps":8}',
    '{"status":"pending","weight_kg":1e10000,"sets":2,"reps":8}',
    '[ ["status","pending"], ["weight_kg",80], ["sets",2], ["reps",8] ]',
])
def test_invalid_format_cannot_pass_local_guard(answer):
    """字段相似、重复键、非有限数及对象伪装均失败；正确数值仍另由业务判断。"""
    contract = response_contract(REQUEST, [], 'new')
    assert contract_issue(answer, contract)
    assert contract_issue(CORRECT, contract) is None


@pytest.mark.parametrize('review,second_correct', [(False, False), (True, True), (True, False)])
def test_runtime_preserves_contract_but_never_replays_private_values(tmp_path, review, second_correct):
    """复查模型错误放行时，本地仍要求修订或阻断；修订和复查都获得相同格式。"""
    db = Database(tmp_path/'app.sqlite3')
    db.put('chat_turns', 'format-origin', old_turn())
    wrong = '{"candidate_id":"fake","changes":[],"summary":{},"fallback":"stop"}'
    responses = [{'role': 'assistant', 'content': wrong}]
    if review:
        def accept(messages, tools):
            """模拟复查误放，核对独立输入中只有公开字段协议和本轮证据。"""
            packet = json.loads(messages[1]['content'])
            assert packet['current_state']['response_contract']['fields'] == FIELDS and tools == []
            return {'role': 'assistant', 'content': '{"status":"pass","issues":[]}'}

        def revise(messages, tools):
            """修订直接看到确定性问题中的准确键名，不能从旧值推导新结果。"""
            packet = json.loads(messages[1]['content'])
            assert 'status, weight_kg, sets, reps' in packet['issues'][0]['reason'] and tools == []
            return {'role': 'assistant', 'content': CORRECT if second_correct else wrong}

        responses += [accept, revise, accept]
    provider = ScriptedProvider(responses)
    provider.settings.chat_review_enabled = review
    card, _, _ = run(db, provider, FOLLOWUP, request_id='contract-followup-request')
    assert all('PRIVATE' not in json.dumps(messages) for messages, _ in provider.seen)
    assert card['quality']['status'] == ('revised' if second_correct else 'blocked')
    if second_correct:
        assert card['text'] == CORRECT
    else:
        assert wrong not in card['text']
    assert db.list('sets') == [] and db.list('sheets') == []


def test_resume_revisions_include_contract_source_version():
    """中断期间原格式声明更正或撤回后不能沿用旧协议执行。"""
    contract = response_contract(FOLLOWUP, [project_turn(old_turn())], 'new')
    before = AgentRuntime.revisions({'response_contract': contract})
    changed = deepcopy(contract)
    changed['source']['version'] = 'changed'
    assert AgentRuntime.revisions({'response_contract': changed}) != before
    assert AgentRuntime.revisions({}) != before


def test_review_definitions_distinguish_candidate_and_assessment_without_blessing_values():
    """真实提案才触发对象口径说明；不忽略过期、数值与停止条件，修订也用同一说明。"""
    packet = {'evidence': [{'id': 'actual-proposal-fact', 'tool': 'propose_next_training', 'result': {'kind': 'training_update', 'status': 'pending'}}]}
    guidance = review_context_guidance(packet)
    assert '不能用另一对象的ready否定真实pending' in guidance
    assert '历史pending不能覆盖当前expired/superseded/confirmed' in guidance
    assert guidance in review_messages(packet)[0]['content']
    assert not review_context_guidance({'evidence': [{'tool': 'read_source', 'result': {
        'tool': 'propose_next_training', 'kind': 'training_update', 'status': 'pending'}}]})
