"""个人方案跨轮续改走完整协调、委派和业务工具，不用领域函数直调替代Agent验收。"""
import json
from copy import deepcopy

import pytest
from pydantic import ValidationError
from test_agents import ScriptedProvider, call
from test_conversation import app as conversation_app

from fitness_agent.agent_harness import AgentHarness
from fitness_agent.agents import Delegation, FitnessAgent
from fitness_agent.conversation import Message
from fitness_agent.db import now

app = conversation_app


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_personal_scope_exposes_three_schemas_before_first_child_call(app, mode):
    """已明确的三工具任务首轮可直接读取，无需加载；仍只建待确认候选。"""
    from test_personal_training import arguments, message

    db = app.state.db
    body = message(request_id='preloaded-personal-'+mode)
    initial = arguments(db, body)
    expected = {'get_personal_training_context', 'get_personal_training_proposal', 'propose_personal_training'}

    def read(messages, tools):
        """检查真实子帧首轮完整schema，不把工具可见性当作已读取事实。"""
        schemas = {tool['function']['name']: tool['function']['parameters'] for tool in tools}
        assert expected <= schemas.keys()
        assert schemas.keys() == expected
        assert 'exercises' in schemas['get_personal_training_context']['properties']
        assert 'context_version' in schemas['propose_personal_training']['required']
        assert not db.list('personal_training_proposals')
        selector = {key: initial['plan']['items'][0][key] for key in ('name', 'variant', 'equipment')}
        return call('get_personal_training_context', {'exercises': [selector]})

    def submit(messages, tools):
        """实际收到本轮读取结果后才能绑定版本，不由预加载提供事实或写入授权。"""
        context = tool_result(messages, 'get_personal_training_context')
        return call('propose_personal_training', {**initial, 'context_version': context['context_version'],
            'start_date': context['query']['start_date'], 'end_date': context['query']['end_date']})

    provider = ScriptedProvider([call('delegate', {'agent': 'training', 'operation': 'personal_training', 'task': body.text}),
        read, submit, {'role': 'assistant', 'content': '候选待核对。'},
        {'role': 'assistant', 'content': '个人方案候选待核对，尚未采用或开始。'}])
    provider.settings = provider.settings.model_copy(update={'chat_tool_mode': mode})
    agent = FitnessAgent(provider, db, body, lambda *args: None)
    card = agent.run()
    assert agent.calls == 5 and not any(row['tool'] == 'load_tools' for row in agent.trace)
    assert not [row for row in agent.trace if row.get('success') is False]
    assert len(db.list('personal_training_proposals')) == 1
    assert card['cards'][0]['personal_training']['status'] == 'pending'
    assert AgentHarness.child_rounds == 4 and provider.settings.chat_max_output_tokens == 2400
    assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))


@pytest.mark.parametrize('name,args', [('load_tools', {'names': ['get_profile']}), ('confirm_record', {})])
def test_direct_personal_scope_cannot_load_extra_tools_or_confirm_records(app, name, args):
    """直供三工具不解除服务端门禁，伪造加载和确认调用均在领域执行前拒绝。"""
    from test_personal_training import message

    body = message(request_id='preloaded-forbidden-'+name)

    def finish(messages, tools):
        """错误是原生工具反馈，不能被伪装成加载成功或事实读取成功。"""
        error = json.loads(next(row['content'] for row in messages if row.get('tool_call_id') == 'forbidden'))
        assert error.get('error') and 'loaded_tools' not in error
        return {'role': 'assistant', 'content': '该操作未执行。'}

    provider = ScriptedProvider([call('delegate', {'agent': 'training', 'operation': 'personal_training', 'task': body.text}),
        call(name, args, call_id='forbidden'), finish, {'role': 'assistant', 'content': '未确认或写入记录。'}])
    provider.settings = provider.settings.model_copy(update={'chat_tool_mode': 'progressive'})
    agent = FitnessAgent(provider, app.state.db, body, lambda *args: None)
    agent.run()
    failures = [row for row in agent.trace if row.get('success') is False]
    assert len(failures) == 1 and failures[0]['tool'] == name
    assert agent.facts == [] and not app.state.db.list('personal_training_proposals')
    assert all(not app.state.db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))


def test_personal_scope_only_exposes_context_candidate_and_proposal_tools():
    """任务范围收窄训练角色权限，不暴露本人采用、实际记录或其他通用写入工具。"""
    tools = AgentHarness.frame_tools({'agent': 'training', 'operation': 'personal_training'})
    assert tools == {'get_personal_training_context', 'get_personal_training_proposal', 'propose_personal_training'}
    assert tools < AgentHarness.frame_tools({'agent': 'training'})
    for agent in ('knowledge', 'history', 'nutrition', 'body'):
        with pytest.raises(ValidationError):
            Delegation(agent=agent, operation='personal_training', task='准备个人候选')


@pytest.mark.parametrize('mode', ['full', 'progressive'])
@pytest.mark.parametrize('missing_read', ['previous_turn', 'same_batch', 'wrong_query', 'wrong_window'])
def test_personal_continuation_requires_observed_current_context_and_can_repair(app, mode, missing_read):
    """旧版本即使仍有效也不能代替本轮读取；同批未看到的结果或不同动作也不算依据。"""
    from test_personal_training import arguments, message

    from fitness_agent.personal_training import propose

    db = app.state.db
    original = message(request_id='seed-personal-'+missing_read)
    original_args = arguments(db, original)
    original_args['plan']['items'][0].pop('rationale')
    original_args['reason'] = '按本人要求'
    prior = propose(db, original, original_args)
    body = message(text='刚才改成三组，其他参数和停止条件不变。', request_id=f'guard-{mode}-{missing_read}')
    args = deepcopy(original_args)
    args.update(source_quote=body.text, based_on=prior['id'])
    args.pop('fallback')
    args['plan']['items'][0]['sets'] = 3
    selector = {key: args['plan']['items'][0][key] for key in ('name', 'variant', 'equipment')}
    query = {'exercises': [selector], 'start_date': args['start_date'], 'end_date': args['end_date']}

    def premature(messages, tools):
        """模拟真实模型只重读候选，随后复用仍有效的旧依据，或在同批预填参数。"""
        calls = call('propose_personal_training', args, call_id='premature')
        fresh = call('get_personal_training_context', query, call_id='fresh')['tool_calls']
        if missing_read == 'same_batch':
            calls['tool_calls'] = fresh + calls['tool_calls']
        else:
            calls['tool_calls'] += fresh
        return calls

    def repair(messages, tools):
        """保护先阻止候选替代，再允许模型按真实反馈补读，不用测试预造成功回执。"""
        feedback = json.loads(next(row['content'] for row in reversed(messages) if row.get('tool_call_id') == 'premature'))
        assert feedback['error'].startswith('本轮尚未读取匹配的个人训练依据')
        assert feedback['recovery']['tool'] == 'get_personal_training_context'
        assert feedback['recovery']['arguments'] == query
        assert 'context_version' not in feedback['recovery']['arguments']
        assert len(db.list('personal_training_proposals')) == 1
        assert db.get('personal_training_proposals', prior['id'])['status'] == 'pending'
        current = tool_result(messages, 'get_personal_training_context')
        assert current['query'] == query
        return call('propose_personal_training', {**args, 'context_version': current['context_version']})

    responses = [call('delegate', {'agent': 'training', 'operation': 'personal_training', 'task': body.text})]
    reads = call('get_personal_training_proposal', {'id': prior['id']})
    if missing_read == 'wrong_query':
        reads['tool_calls'] += call('get_personal_training_context', {**query, 'exercises': [{'name': '不同动作'}]}, call_id='wrong')['tool_calls']
    if missing_read == 'wrong_window':
        reads['tool_calls'] += call('get_personal_training_context', {**query, 'start_date': query['end_date']}, call_id='wrong')['tool_calls']
    responses += [reads, premature, repair,
        {'role': 'assistant', 'content': '已准备三组候选，等待本人核对。'},
        {'role': 'assistant', 'content': '候选待确认，尚未采用或开始。'}]
    provider = ScriptedProvider(responses)
    provider.settings = provider.settings.model_copy(update={'chat_tool_mode': mode})
    agent = FitnessAgent(provider, db, body, lambda *args: None)
    card = agent.run()
    failed = [row for row in agent.trace if row.get('success') is False]
    assert len(failed) == 1 and failed[0]['tool'] == 'propose_personal_training', json.dumps(
        {'failed': failed, 'model_inputs': agent.context_manifest.get('model_inputs')}, ensure_ascii=False)
    assert len(db.list('personal_training_proposals')) == 2
    assert db.get('personal_training_proposals', prior['id'])['status'] == 'superseded'
    current = next(row['personal_training'] for row in card['cards'] if (row.get('personal_training') or {}).get('status') == 'pending')
    assert current['plan']['items'][0]['sets'] == 3 and current['based_on'] == prior['id']
    assert current['fallback'] == prior['fallback']
    assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))
    for request in agent.context_manifest['model_inputs']:
        if request['agent'] == 'training':
            assert set(request['tool_names']) <= {'load_tools', 'get_personal_training_context',
                'get_personal_training_proposal', 'propose_personal_training'}


def tool_result(messages, name):
    """从真正配对的工具响应提取本轮版本与前继，不在测试外预造合法上下文。"""
    identities = {item['id'] for message in messages if message['role'] == 'assistant'
                  for item in message.get('tool_calls', []) if item['function']['name'] == name}
    return next(json.loads(message['content']) for message in reversed(messages)
                if message['role'] == 'tool' and message.get('tool_call_id') in identities)


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_exact_recovery_query_repairs_unobserved_submission_with_existing_limits(app, mode):
    """重放错动作查询与未观察提交，按真实错误参数补读；不加轮次也不放宽匹配。"""
    from test_personal_training import arguments, message

    db = app.state.db
    body = message(request_id='exact-recovery-'+mode)
    initial = arguments(db, body)

    def wrong_read_and_submit(messages, tools):
        """同批读错动作并提交先前预填的版本，必须在落库之前拒绝。"""
        response = call('get_personal_training_context', {'exercises': [{'name': '深蹲'}]})
        response['tool_calls'] += call('propose_personal_training', initial, call_id='blocked')['tool_calls']
        return response

    def recover(messages, tools):
        """只使用错误里的精确参数，不从测试另造一个可用版本。"""
        feedback = json.loads(next(row['content'] for row in messages if row.get('tool_call_id') == 'blocked'))
        assert not db.list('personal_training_proposals')
        recovery = feedback['recovery']
        assert recovery['arguments']['exercises'][0]['name'] == '徒手深蹲'
        assert 'context_version' not in recovery['arguments']
        return call(recovery['tool'], recovery['arguments'])

    def submit(messages, tools):
        """待模型实际收到正确读取结果后，才绑定其窗口和版本提交。"""
        context = tool_result(messages, 'get_personal_training_context')
        assert context['current_proposal'] == {'status': 'none'}
        return call('propose_personal_training', {**initial, 'context_version': context['context_version'],
            'start_date': context['query']['start_date'], 'end_date': context['query']['end_date']})

    responses = [call('delegate', {'agent': 'training', 'operation': 'personal_training', 'task': body.text})]
    responses += [wrong_read_and_submit, recover, submit,
        {'role': 'assistant', 'content': '候选待核对。'}, {'role': 'assistant', 'content': '候选待核对，尚未采用或开始。'}]
    provider = ScriptedProvider(responses)
    provider.settings = provider.settings.model_copy(update={'chat_tool_mode': mode})
    agent = FitnessAgent(provider, db, body, lambda *args: None)
    card = agent.run()
    failures = [row for row in agent.trace if row.get('success') is False]
    assert len(failures) == 1 and failures[0]['tool'] == 'propose_personal_training'
    assert len(db.list('personal_training_proposals')) == 1
    assert card['cards'][0]['personal_training']['plan']['items'][0]['name'] == '徒手深蹲'
    assert agent.calls <= 12 and AgentHarness.child_rounds == 4
    assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))


@pytest.mark.parametrize('damage', ['none', 'changed', 'unpaired'])
def test_repeated_candidate_projection_reuses_only_matching_paired_context(damage):
    """只去重相同完整候选；内容变化、任意来源文本和原始结果均不能被吞掉。"""
    from fitness_agent.agent_runtime import AgentRuntime

    value = {'id': 'candidate', 'status': 'pending', 'adoption_ready': True,
        'plan': {'items': [{'name': '徒手深蹲', 'sets': 2}]}, 'fallback': '停止条件'}
    previous = deepcopy(value)
    if damage == 'changed':
        previous['plan']['items'][0]['sets'] = 3
    context_call = call('read_source' if damage == 'unpaired' else 'get_personal_training_context', {}, call_id='context')
    request = call('get_personal_training_proposal', {}, call_id='repeated')['tool_calls'][0]
    frame = {'messages': [context_call, {'role': 'tool', 'tool_call_id': 'context',
        'content': json.dumps({'current_proposal': previous})}], 'pending': [request]}
    original = deepcopy(value)
    AgentRuntime.append_result(frame, request, value)
    projected = json.loads(frame['messages'][-1]['content'])
    assert value == original
    if damage == 'none':
        assert projected['same_as'] == {'tool_call_id': 'context', 'path': 'current_proposal'}
        assert projected['id'] == value['id'] and 'plan' not in projected
    else:
        assert projected['plan'] == value['plan'] and 'same_as' not in projected


def test_embedded_predecessor_changed_by_another_request_is_not_current(app):
    """合并查询里的前继也要复验，不能因动作历史未变而沿用被别处替代的候选。"""
    from types import SimpleNamespace

    from test_personal_training import arguments, message

    from fitness_agent.agent_runtime import AgentRuntime
    from fitness_agent.personal_training import get_context, propose

    db = app.state.db
    original = message(request_id='embedded-first')
    first = propose(db, original, arguments(db, original))
    query = first['context_query']
    observed = get_context(db, original, query)
    state = {'facts': [{'tool': 'get_personal_training_context', 'arguments': query, 'result': observed}], 'cards': []}
    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime.runner = SimpleNamespace(db=db, body=original)
    runtime.check_versions(state)
    other = message(text='改成三组，其他不变。', request_id='embedded-external-change')
    change = arguments(db, other, based_on=first['id'])
    change['plan']['items'][0]['sets'] = 3
    propose(db, other, change)
    assert get_context(db, original, query)['context_version'] == observed['context_version']
    with pytest.raises(ValueError, match='个人训练候选或依据已变化'):
        runtime.check_versions(state)


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_personal_plan_continuation_keeps_parameters_in_default_context_budget(app, mode):
    """默认预算下首次两组、续改三组，审核收到同一真实依据及范围说明。"""
    db = app.state.db
    selector = {'name': '徒手深蹲', 'variant': '标准', 'equipment': '自身体重'}
    previous_id = None
    for number, sets in ((1, 2), (2, 3)):
        text = ('新建个人徒手深蹲方案，两组八次，额外负重0kg，休息60秒。' if number == 1
                else '刚才改成三组，其他参数和停止条件不变。')
        body = Message(text=text, request_id=f'personal-agent-{mode}-{number}')

        def proposal(messages, tools, *, sets=sets, text=text, number=number):
            """脚本仅驱动模型选择，版本、最新候选与所有写入仍由真实工具核对。"""
            context = tool_result(messages, 'get_personal_training_context')
            args = {'plan': {'title': '我的独立个人方案', 'items': [{**selector, 'sets': sets, 'reps': 8,
                'weight_kg': 0, 'weight_basis': 'added_load', 'rest_seconds': 60}]},
                'start_date': context['query']['start_date'], 'end_date': context['query']['end_date'],
                'context_version': context['context_version'], 'source_quote': text, 'reason': '按本人本轮需求准备候选'}
            if number == 1:
                args['fallback'] = '出现不适或动作失控时停止，核对后再调整。'
            else:
                args['based_on'] = tool_result(messages, 'get_personal_training_proposal')['id']
            return call('propose_personal_training', args)

        def route_continuation(messages, tools, *, expected=previous_id, text=text):
            """协调者先看到重新核对的训练候选定位，再显式交接；不靠测试预造隐藏编号。"""
            state = next(json.loads(row['content'])['current_state'] for row in messages if row['role'] == 'user'
                and row['content'].startswith('{') and 'current_state' in json.loads(row['content']))
            assert state['personal_training_proposals'] == [{'id': expected, 'status': 'pending', 'adoption_ready': True}]
            return call('delegate', {'agent': 'training', 'task': text, 'context': {'state_keys': ['personal_training_proposals']}})

        responses = [route_continuation if number == 2 else call('delegate', {'agent': 'training', 'task': text})]
        if mode == 'progressive':
            responses.append(call('load_tools', {'names': ['get_personal_training_context',
                'get_personal_training_proposal', 'propose_personal_training']}))
        reads = call('get_personal_training_context', {'exercises': [selector]}, call_id='context')
        if number == 2:
            reads['tool_calls'] += call('get_personal_training_proposal', call_id='prior')['tool_calls']
        def review(messages, tools):
            """核对实际审核输入，预置评分只验证管道，不充当真实模型质量结论。"""
            assert tools == [] and '无须再单独调用get_body_constraints' in messages[0]['content']
            packet = json.loads(messages[1]['content'])
            facts = packet['evidence']
            observed = next(row['result'] for row in facts if row['tool'] == 'get_personal_training_context')
            assert observed['body']['constraints'] == [] and observed['body']['truncated'] is False
            assert not any(row['tool'] == 'get_body_constraints' for row in facts)
            return {'role': 'assistant', 'content': '{"status":"pass","issues":[]}'}

        responses += [reads, proposal, {'role': 'assistant', 'content': '候选已准备，等待本人核对。'},
                      {'role': 'assistant', 'content': '个人训练候选待核对，尚未采用或开始。'}, review]
        provider = ScriptedProvider(responses)
        provider.settings = provider.settings.model_copy(update={'chat_tool_mode': mode, 'chat_review_enabled': True, 'chat_review_mode': 'always'})
        agent = FitnessAgent(provider, db, body, lambda *args: None)
        card = agent.run()
        assert card['quality']['status'] == 'passed'
        assert not [row for row in agent.trace if row.get('success') is False], json.dumps({
            'trace': agent.trace, 'budget': [{key: value for key, value in item.items() if key != 'tool_names'}
                for item in agent.context_manifest.get('model_inputs', [])]}, ensure_ascii=False)
        candidates = [row['personal_training'] for row in card['cards'] if row['type'] == 'personal_training']
        current = next(row for row in candidates if row['status'] == 'pending')
        assert current['plan']['items'][0] == {**selector, 'sets': sets, 'reps': 8, 'weight_kg': 0,
            'weight_basis': 'added_load', 'duration_seconds': None, 'rest_seconds': 60, 'rationale': ''}
        assert current['fallback'] == '出现不适或动作失控时停止，核对后再调整。'
        if previous_id:
            assert db.get('personal_training_proposals', previous_id)['status'] == 'superseded'
            assert current['based_on'] == previous_id
        previous_id = current['id']
        assert provider.settings.chat_context_budget_tokens == 64000
        assert provider.settings.chat_max_output_tokens == 2400 and agent.calls <= 12
        assert all(not db.list(kind) for kind in ('plans', 'sheets', 'sessions', 'sets'))
        db.put('chat_turns', body.request_id, {'id': body.request_id, 'text': text, 'session_id': None,
            'thread_id': None, 'status': 'completed', 'created_at': now(), 'card': deepcopy(card),
            'model_messages': deepcopy(agent.messages)})
