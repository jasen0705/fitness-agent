"""四到六动作的原始核对证据必须进入交接与复查，重复卡片仅在原证据确实存在时引用。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_progression_agent_evaluation import runner as evaluation_runner

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agent_tools import AgentTools
from fitness_agent.answer_quality import review_cards, review_messages
from fitness_agent.context_management import estimate_tokens
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.training_progression import (
    PerformanceReview,
    ProgressionPolicy,
    assess_next_training,
    assessment_for_agent,
    policy_key,
    review_key,
    save_versioned,
)

runner = evaluation_runner

def seed_multi_workout(cli, db, count):
    """保留两个原分支，再增加同样完整核对的独立动作，所有数据仅用于工程验证。"""
    cli.seed_progression_workout(db)
    plan, sheet = db.get('plans', 'eval-next-plan'), db.get('sheets', 'eval-next-sheet')
    with db.transaction() as conn:
        for index in range(2, count):
            identity = f'movement-{index}'
            plan['items'].append({**deepcopy(plan['items'][1]), 'id': identity, 'name': f'合成动作{index}', 'equipment': f'合成器械{index}'})
            sheet['order'].append(identity)
            sheet['choices'][identity] = identity
            sheet['setup'].append({**deepcopy(sheet['setup'][1]), 'item_id': identity})
            for number in range(3):
                session_id = f'eval-progress-{number}'
                session = db.read(conn, 'sessions', session_id)
                session['setup'].append({**deepcopy(session['setup'][1]), 'item_id': identity})
                db.write(conn, 'sessions', session_id, session)
                for set_index in (1, 2):
                    original = db.read(conn, 'sets', f'{session_id}:row:{set_index}')
                    row_id = f'{session_id}:{identity}:{set_index}'
                    db.write(conn, 'sets', row_id, {**original, 'id': row_id, 'item_id': identity})
            policy = ProgressionPolicy(revision=0, origin='local', rep_min=8, rep_max=12, increment_kg=2.5,
                minimum_rir=2, qualifying_sessions=3, max_age_days=30)
            save_versioned(db, conn, 'progression_policies', policy_key(plan['id'], identity), policy, {'plan_id': plan['id'], 'item_id': identity})
        sheet['plan'] = plan
        db.write(conn, 'plans', plan['id'], plan)
        db.write(conn, 'sheets', sheet['id'], sheet)
        for number in range(3):
            db.write(conn, 'session_plans', f'eval-progress-{number}', plan)
    report = assess_next_training(db, {'id': sheet['id']})
    with db.transaction() as conn:
        for item in report['items']:
            for source in item['sources']:
                key = review_key(plan['id'], item['item_id'], 'local', source['session_id'])
                previous = db.read(conn, 'performance_reviews', key) or {}
                base = item['item_id'] in {'squat', 'row'}
                review = PerformanceReview(revision=previous.get('revision', 0), item_id=item['item_id'], origin='local', session_id=source['session_id'],
                    source_version=source['source_version'], working_set_ids=[r['id'] for r in source['records']], complete=True,
                    same_setup=True, weight_basis='total_including_bar' if item['item_id'] == 'squat' else 'machine_display',
                    equipment_key=('同一合成杠铃' if item['item_id'] == 'squat' else '同一合成坐姿划船机') if base else f"合成器械{item['item_id'].split('-')[-1]}",
                    technique_ok=True, symptoms='clear', minimum_rir=2)
                save_versioned(db, conn, 'performance_reviews', key,
                    review, {'plan_id': plan['id'], 'verified_by': 'user'})

@pytest.mark.parametrize('count', [4, 6])
def test_complete_multi_workout_evidence_reaches_coordinator_and_reviewer(runner, tmp_path, count):
    """复查包与交接保留每个动作三次实际组和全部本人核对，卡片只去掉完全重复正文。"""
    db = Database(tmp_path/'app.sqlite3')
    seed_multi_workout(runner, db, count)
    body = Message(text='根据完整实际历史准备下一次整单，暂不采用', request_id=f'multi-workout-{count}')
    tools = AgentTools(db, body, [body.text])
    facts = []
    for name, args in [('get_training_state', {'query':'合成全身A'}), ('get_body_constraints', {}), ('get_next_training', {'id':'eval-next-sheet'})]:
        facts.append({'id':name, 'tool':name, 'arguments':args, 'result':tools.invoke(name,args,name)})
    raw, cards = deepcopy(facts[-1]['result']), deepcopy(tools.cards)
    assert raw['status'] == 'ready' and len(raw['items']) == count
    evidence = AgentRuntime.evidence(facts)
    assert evidence[-1].get('result') == raw, '整单的原始核对证据被整段省略'
    for tool, result in [('get_next_training', raw), ('delegate', {'evidence': evidence, 'answer': '整单待核对'})]:
        call = {'id':'large-tool', 'function':{'name':tool}}
        frame = {'messages':[], 'pending':[call]}
        AgentRuntime.append_result(frame, call, result)
        assert json.loads(frame['messages'][-1]['content']) == result
    for item in evidence[-1]['result']['items']:
        assert len(item['sources']) == 3
        assert all(source['review']['minimum_rir'] == 2 for source in item['sources'])
    runtime = AgentRuntime(SimpleNamespace(previous=[], body=body, db=db, tools=tools, facts=facts, trace=[]))
    packet = runtime.review_packet({'answer':'整单待本人核对，尚未采用。','current_state':{}})
    assert packet['evidence'][-1]['result'] == raw
    projection = next(card['next_training'] for card in packet['cards'] if card.get('next_training'))
    assert projection['evidence_id'] == facts[-1]['id']
    assert projection['assessment_version'] == raw['assessment_version']
    assert 'items' not in projection
    assert estimate_tokens(review_messages(packet)) < 64000
    assert facts[-1]['result'] == raw and tools.cards == cards
    assert not db.list('proposals') and len(db.list('sets')) == 6*count
    domain = assess_next_training(db, {'id':'eval-next-sheet'})
    for damage in ('unknown', 'mismatch', 'duplicate'):
        changed = deepcopy(domain)
        source = changed['items'][0]['sources'][0]
        if damage == 'duplicate':
            source['records'].append(deepcopy(source['records'][0]))
        else:
            source['planned_vs_actual'][0]['actual_weight_kg'] = None if damage == 'unknown' else 999
        expected = deepcopy(source['planned_vs_actual'][0])
        assert assessment_for_agent(changed)['items'][0]['sources'][0]['planned_vs_actual'][0] == expected
        assert source['planned_vs_actual'][0] == expected


@pytest.mark.parametrize('damage', ['omitted','changed','wrong_tool'])
def test_card_source_reference_requires_identical_included_evidence(damage):
    """证据缺失、版本或内容不符、工具不对应时保留完整卡片，不建立悬空来源。"""
    report = {'version':'test','sheet_id':'sheet','sheet_revision':1,'mode':'auto','assessment_version':'v1',
        'status':'needs_input','has_changes':False,'gaps':['缺核对'],'notice':'未知保留',
        'readiness':{},'constraints':{},'items':[]}
    cards = [{'next_training':report}]
    full = review_cards(cards)[0]['next_training']
    evidence = [{'id':'fact','tool':'get_next_training','result':deepcopy(full)}]
    if damage == 'omitted':
        evidence[0] = {'id':'fact','tool':'get_next_training','omitted':'too long'}
    elif damage == 'changed':
        evidence[0]['result']['gaps'] = ['新版缺口']
    else:
        evidence[0]['tool'] = 'read_source'
    assert review_cards(cards, evidence=evidence)[0]['next_training'] == full
    proposal = {'id':'candidate', 'kind':'training_update', 'status':'pending', 'revision':1,
        'target':'sheet', 'target_id':'sheet', 'reason':'实际核对', 'fallback':'停止条件',
        'diff':[{'before':75,'after':80}], 'summary':'参数改变'}
    cards = [{'proposal':proposal}]
    full = review_cards(cards)[0]['proposal']
    evidence = [{'id':'proposal-fact','tool':'propose_next_training','result':deepcopy(proposal)}]
    assert review_cards(cards, evidence=evidence)[0]['proposal']['diff_evidence_id'] == 'proposal-fact'
    if damage == 'omitted':
        evidence[0].pop('result')
        evidence[0]['omitted'] = 'too long'
    elif damage == 'changed':
        evidence[0]['result']['fallback'] = '不同停止条件'
    else:
        evidence[0]['tool'] = 'read_source'
    assert review_cards(cards, evidence=evidence)[0]['proposal'] == full


def test_shared_evidence_still_omits_oversized_results():
    """有界额度不是无限扩容；超过额度仍明确省略，不截半个JSON冒充完整事实。"""
    facts = [{'id':'huge','tool':'get_next_training','arguments':{},'result':{'raw':'x'*100000}}]
    packet = AgentRuntime.evidence(facts)
    assert 'omitted' in packet[0] and 'result' not in packet[0]


@pytest.mark.parametrize('tool', ['get_next_training', 'delegate', 'get_profile'])
def test_native_result_limits_preserve_remaining_frame_capacity(tool):
    """大结果仅在许可额度内传递，其他工具不扩容；剩余帧不足时仍显式报缺口。"""
    call = {'id':'tool-limit', 'function':{'name':tool}}
    frame = {'messages':[{'role':'user','content':'x'*70000}], 'pending':[call]}
    AgentRuntime.append_result(frame, call, {'payload':'y'*27000})
    assert json.loads(frame['messages'][-1]['content'])['truncated'] is True
    if tool == 'get_profile':
        frame = {'messages':[], 'pending':[call]}
        AgentRuntime.append_result(frame, call, {'payload':'y'*27000})
        assert json.loads(frame['messages'][-1]['content'])['truncated'] is True


@pytest.mark.parametrize('count', [4, 6])
def test_progressive_child_can_load_twice_then_deliver_whole_candidate(runner, tmp_path, count):
    """走真实运行图：两次加载仍有业务轮次提案，模型调用照计，六动作卡与复查均收到完整来源。"""
    from test_agents import ScriptedProvider, call, run

    db = Database(tmp_path/'app.sqlite3')
    seed_multi_workout(runner, db, count)

    def propose(messages, tools):
        """提案只使用刚读到的权威版本，不预写候选编号或参数。"""
        report = runner.latest_tool_result(messages, 'get_next_training')
        assert len(report['items']) == count and report['status'] == 'ready'
        return call('propose_next_training', {'id':report['sheet_id'], 'revision':report['sheet_revision'],
            'assessment_version':report['assessment_version']})

    def review(messages, tools):
        """评分替身仅检查真实输入形状，不作为内容效果证明。"""
        packet = json.loads(messages[-1]['content'])
        decision = next(f for f in packet['evidence'] if f['tool'] == 'get_next_training')
        assert len(decision['result']['items']) == count
        card = next(c for c in packet['cards'] if c.get('next_training'))
        assert card['next_training']['evidence_id'] == decision['id']
        proposal = next(c['proposal'] for c in packet['cards'] if c.get('proposal'))
        original = next(f for f in packet['evidence'] if f['tool'] == 'propose_next_training')
        assert proposal['diff_evidence_id'] == original['id'] and 'diff' not in proposal
        assert original['result']['diff']
        return {'role':'assistant','content':'{"status":"pass","issues":[]}'}

    responses = [call('delegate', {'agent':'training','task':'按实际记录准备完整待确认整单'}),
        call('load_tools', {'names':['get_training_state']}),
        call('load_tools', {'names':['get_training_state','get_training_sheet','get_next_training','propose_next_training']}),
        call('get_training_state', {'query':'合成全身A'}), call('get_training_sheet', {'id':'eval-next-sheet'}),
        call('get_next_training', {'id':'eval-next-sheet'}),
        propose, {'role':'assistant','content':'整单待确认，尚未采用。'},
        {'role':'assistant','content':'{"status":"pending"}'}, review]
    class BoundedProvider(ScriptedProvider):
        """沿真实接口记录实际输出预留，不降低上下文或事实核对要求。"""
        def complete_bounded(self, messages, tools, request_key, max_tokens):
            """验证实际输入与本次输出预留共同满足原预算，设置本身不改。"""
            assert estimate_tokens(messages, tools) + max_tokens <= self.settings.chat_context_budget_tokens
            assert 2400 <= max_tokens <= self.settings.chat_max_output_tokens
            return self.complete(messages, tools, request_key)

        def complete_review_bounded(self, messages, request_key, max_tokens):
            """复查用相同预算检查，仍执行上面的原始证据断言。"""
            return self.complete_bounded(messages, [], request_key, max_tokens)

    provider = BoundedProvider(responses)
    provider.settings.chat_tool_mode = 'progressive'
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    provider.settings.chat_context_budget_tokens = 64000
    provider.settings.chat_max_output_tokens = 8192
    card, _, _ = run(db, provider, text='让训练Agent按既有规则准备完整整单；不采用。只返回JSON：{"status":候选状态}。',
        request_id=f'progressive-multi-{count}')
    assert card['quality']['status'] == 'passed' and json.loads(card['text']) == {'status':'pending'}, json.dumps({
        'quality':card['quality'], 'inputs':card['context_manifest']['model_inputs']}, ensure_ascii=False)
    assert card['agent_usage']['model_calls'] == len(responses)
    assert provider.settings.chat_max_output_tokens == 8192
    candidate = db.list('proposals')
    assert len(candidate) == 1 and candidate[0]['status'] == 'pending'
    assert len(candidate[0]['after']['setup']) == count
    from fitness_agent.training_adjustments import proposal_for_model

    fact = next(f for f in card['trace'] if f.get('tool') == 'propose_next_training')
    assert fact['success']
    result = {'kind':'training_update','diff':candidate[0]['diff'],'summary':candidate[0]['summary']}
    original = deepcopy(result)
    projected = proposal_for_model(result)
    assert projected['diff'] == result['diff'] and result == original
    assert projected['summary']['changes'] == result['summary']['changes']
    for side in ('before','after'):
        assert projected['summary'][side]['item_details_omitted'] == count
        assert 'items' not in projected['summary'][side] and len(result['summary'][side]['items']) == count
    assert db.get('sheets','eval-next-sheet')['setup'][0]['weight_kg'] == 75
    assert len(db.list('sets')) == 6*count
