"""饮食候选续改绑定明确前继；旧版失效、跨主题隔离和采用仍由用户控制。"""
import importlib.util
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_agents import ScriptedProvider, call
from test_nutrition_planning import TODAY, meal, plan, state
from test_nutrition_planning import app as nutrition_app
from test_nutrition_planning import client as nutrition_client

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agent_tools import AgentTools
from fitness_agent.agents import FitnessAgent
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.conversation import Message
from fitness_agent.db import now
from fitness_agent.evaluation import evaluate_run
from fitness_agent.nutrition_planning import proposal_status, propose_nutrition

app, client = nutrition_app, nutrition_client


def message(text='把刚才候选的高碳日碳水改成280克，其他不变', request_id='nutrition-followup-request', thread='nutrition-topic'):
    """模拟用户本轮原话和主题，不借用其他主题候选。"""
    return SimpleNamespace(text=text, request_id=request_id, thread_id=thread, session_id=None)


@pytest.fixture
def original(app):
    """合成实际餐与第一份待确认候选不写入正式库，也不模拟模型确认。"""
    db = app.state.db
    meal(db)
    body = message('请准备这一周的合成碳循环候选', 'nutrition-initial-request')
    window = state(db, TODAY, TODAY+timedelta(days=6))
    candidate = propose_nutrition(db, body, {'plan': plan(), 'context_version': window['context_version'],
        'source_quote': body.text, 'reason': '合成初始候选'})
    return candidate


def edit_args(db, candidate, carbs=280):
    """保留完整原计划，仅将指定日型的碳水改为本轮要求值。"""
    updated = deepcopy(candidate['plan'])
    updated['targets']['high']['carbs'] = carbs
    window = state(db, updated['start_date'], updated['end_date'])
    return {'plan': updated, 'based_on': candidate['id'], 'context_version': window['context_version'],
        'source_quote': message().text, 'reason': '按本轮要求仅调整高碳日碳水'}


def test_followup_supersedes_only_named_candidate_without_changing_calendar(client, app, original):
    """新候选生成时旧版立即不可采用，实际摄入和当前目标仍不变。"""
    db = app.state.db
    before = state(db, original['plan']['start_date'], original['plan']['end_date'])
    candidate = propose_nutrition(db, message(), edit_args(db, original))
    old = proposal_status(db, original['id'], message())
    assert candidate['based_on'] == original['id'] and old['status'] == 'superseded'
    assert old['replaced_by'] == candidate['id'] and not old['adoption_ready']
    assert state(db, original['plan']['start_date'], original['plan']['end_date']) == before
    assert client.post(f"/api/nutrition/proposals/{old['id']}/confirm", json={}).status_code == 409
    assert client.post(f"/api/nutrition/proposals/{old['id']}/reject").json()['status'] == 'superseded'
    response = client.post(f"/api/nutrition/proposals/{candidate['id']}/confirm", json={})
    assert response.status_code == 200, response.text
    assert state(db)['days'][0]['target']['carbs'] == 280
    assert state(db)['days'][0]['actual']['protein']['known_grams'] == before['days'][0]['actual']['protein']['known_grams']


def test_same_request_retry_returns_own_replacement_after_predecessor_superseded(app, original):
    """落库后、检查点前重试不得因自己的替代动作失败或再建一份候选。"""
    db = app.state.db
    args = edit_args(db, original)
    first = propose_nutrition(db, message(), args)
    assert propose_nutrition(db, message(), args) == first
    assert len(db.list('nutrition_plan_proposals')) == 2


@pytest.mark.parametrize('change', ['other_topic', 'range', 'basis', 'confirmed', 'missing'])
def test_invalid_predecessor_or_changed_basis_never_invalidates_valid_candidate(client, app, original, change):
    """错误主题、日期和旧依据都不能生成替代品，更不能先让旧候选失效。"""
    db = app.state.db
    args, body = edit_args(db, original), message()
    if change == 'other_topic':
        body.thread_id = 'other-topic'
    elif change == 'range':
        args['plan']['end_date'] = args['plan']['start_date']
        args['context_version'] = state(db)['context_version']
    elif change == 'basis':
        db.put('profile', 'me', {'weight_kg': 70})
        args['context_version'] = state(db, args['plan']['start_date'], args['plan']['end_date'])['context_version']
    elif change == 'confirmed':
        assert client.post(f"/api/nutrition/proposals/{original['id']}/confirm", json={}).status_code == 200
    else:
        args['based_on'] = 'not-a-proposal'
    before = deepcopy(db.list('nutrition_plan_proposals'))
    with pytest.raises(HTTPException):
        propose_nutrition(db, body, args)
    assert db.list('nutrition_plan_proposals') == before


def test_competing_replacements_have_only_one_winner(app, original):
    """两个请求竞争同一前继，只能提交一个替代品，不产生两个最新pending。"""
    db = app.state.db
    requests = []
    for carbs in (270, 280):
        body = message(f'把刚才候选的高碳日碳水改成{carbs}克，其他不变', f'nutrition-race-{carbs}')
        args = edit_args(db, original, carbs)
        args['source_quote'] = body.text
        requests.append((body, args))

    def replace(request):
        """每个并发请求使用独立事务，冲突由领域校验报告。"""
        try:
            return propose_nutrition(db, *request)['id']
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(replace, requests))
    assert results.count(409) == 1
    rows = db.list('nutrition_plan_proposals')
    assert len(rows) == 2 and len([row for row in rows if row['status'] == 'pending']) == 1
    assert proposal_status(db, original['id'])['replaced_by'] in results


@pytest.mark.parametrize('external_change', ['none', 'replacement', 'meal'])
def test_delegated_nutrition_resume_accepts_own_edit_but_not_external_changes(app, original, external_change):
    """在真实子角色候选写入后中断；自有替代可续跑，外部替代或摄入变化先重新提问。"""
    db = app.state.db
    db.put('chat_turns', 'nutrition-first-turn', {'id': 'nutrition-first-turn', 'status': 'completed',
        'created_at': now(), 'thread_id': 'nutrition-topic', 'session_id': None, 'text': '请准备合成周期候选',
        'card': {'type': 'answer', 'text': '已生成待核对候选', 'cards': [{'type': 'nutrition_plan', 'nutrition_plan': original}]}})
    body = Message(text=message().text, request_id='nutrition-resume-request', thread_id='nutrition-topic')
    args = edit_args(db, original)

    def fail(messages, tools):
        """候选提交后模拟进程中断；普通服务错误会被子角色交回主角色，不用于模拟崩溃。"""
        raise RuntimeError('模拟饮食候选保存后的中断')

    responses = [call('delegate', {'agent': 'nutrition', 'task': f'调整候选{original["id"]}的高碳日碳水为280克，其他不变'}),
        call('get_nutrition_plan_proposal', {'id': original['id']}),
        call('get_nutrition_state', {'start_date': original['plan']['start_date'], 'end_date': original['plan']['end_date']}),
        call('propose_nutrition_plan', args), fail]
    first = ScriptedProvider(responses)
    with pytest.raises(RuntimeError, match='中断'):
        FitnessAgent(first, db, body, lambda *_: None).run()
    candidate = next(row for row in db.list('nutrition_plan_proposals') if row['status'] == 'pending')
    if external_change == 'replacement':
        other = message('把高碳日碳水改成270克', 'nutrition-external-request')
        request = edit_args(db, candidate, 270)
        request['source_quote'] = other.text
        propose_nutrition(db, other, request)
    elif external_change == 'meal':
        meal(db, identity='nutrition-added-meal')
    before = deepcopy(db.list('nutrition_plan_proposals'))
    restarted = ScriptedProvider([{'role': 'assistant', 'content': '替代候选已准备，等待用户核对。'},
        {'role': 'assistant', 'content': '已按要求准备替代待确认候选。'}])
    agent = FitnessAgent(restarted, db, body, lambda *_: None)
    if external_change == 'none':
        card = agent.run()
        assert card['cards'][0]['nutrition_plan']['id'] == candidate['id']
        assert restarted.keys[0] == first.keys[-1] and len(restarted.seen) == 2
    else:
        with pytest.raises(ValueError, match='已变化'):
            agent.run()
        assert not restarted.seen
    assert db.list('nutrition_plan_proposals') == before and not db.list('nutrition_calendar')


def test_implicit_nutrition_status_is_part_of_resume_guard():
    """尚未显式读取卡片前，也不能在失败续跑中沿用已被替换的起始状态。"""
    before = {'nutrition_plan_proposals': [{'id': 'pending', 'status': 'pending', 'adoption_ready': True}]}
    after = deepcopy(before)
    after['nutrition_plan_proposals'][0]['status'] = 'superseded'
    assert AgentRuntime.revisions(before) != AgentRuntime.revisions(after)


def test_tool_updates_old_card_without_touching_unrelated_cards(app):
    """同轮先建后改也只显示新候选可采用；无前继的新候选不误改其他类型卡。"""
    db = app.state.db
    body = Message(text='先准备本周碳循环，再把高碳日碳水改成280克', request_id='nutrition-same-turn', thread_id='nutrition-topic')
    provider = ScriptedProvider([])
    tools = AgentTools(db, body, [], provider.settings)
    unrelated = {'type': 'evidence', 'text': '另一个领域的来源'}
    tools.cards.append(deepcopy(unrelated))
    current = state(db, TODAY, TODAY+timedelta(days=6))
    first = tools.invoke('propose_nutrition_plan', {'plan': plan(), 'context_version': current['context_version'],
        'source_quote': body.text, 'reason': '合成初始候选'}, 'nutrition-create')
    candidate = proposal_status(db, first['id'])
    args = edit_args(db, candidate)
    args['source_quote'] = body.text
    latest = tools.invoke('propose_nutrition_plan', args, 'nutrition-revise')
    assert tools.cards[0] == unrelated
    assert tools.cards[1]['nutrition_plan']['status'] == 'superseded'
    assert tools.cards[2]['nutrition_plan']['id'] == latest['id']


@pytest.fixture(scope='module')
def nutrition_workflows(tmp_path_factory):
    """全量和按需模式运行同一真实协作图；仅模型响应固定，不伪造领域结果。"""
    spec = importlib.util.spec_from_file_location('nutrition_continuation_eval', PROJECT_ROOT/'scripts/evaluate_agent.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    scenario = next(row for row in driver.SCENARIOS if row.id == 'nutrition.continuation')
    outputs = {}
    for mode in ('full', 'progressive'):
        path = tmp_path_factory.mktemp('nutrition-'+mode)
        provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode=mode)
        turns, observed = driver.run_scenario(scenario, path, provider)
        outputs[mode] = scenario, turns, observed
    return outputs


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_nutrition_workflow_uses_real_candidate_lineage_and_keeps_actuals(nutrition_workflows, mode):
    """子角色必须真查、真建并绑定前继，两个阶段都不能采用或改变实际记录。"""
    scenario, turns, observed = nutrition_workflows[mode]
    result = evaluate_run(scenario, turns, observed)
    assert result['deterministic_status'] == 'passed', result['checks']
    assert result['content_review']['status'] == 'unverified'
    assert not observed['protected_entities_changed'] and observed['personal_records_unchanged']


@pytest.mark.parametrize('damage', ['other_day', 'protein', 'cycle', 'dates', 'old_pending', 'basis', 'card', 'answer', 'based_on', 'read'])
def test_nutrition_text_or_judge_cannot_mask_changed_plan_or_missing_delivery(nutrition_workflows, damage):
    """独立金标覆盖全部日型和日期，不能只因改对280克或Judge通过就忽略其他错误。"""
    scenario, turns, observed = deepcopy(nutrition_workflows['progressive'])
    rows = observed['nutrition_candidate_snapshots'][1]
    current = next(row for row in rows if row['signature']['status'] == 'pending')
    if damage == 'other_day':
        current['signature']['targets']['medium']['carbs'] = 220
    elif damage == 'protein':
        current['signature']['targets']['high']['protein'] = 150
    elif damage == 'cycle':
        current['signature']['cycle'] = ['high']
    elif damage == 'dates':
        current['signature']['starts_on_reference_day'] = False
    elif damage == 'old_pending':
        next(row for row in rows if row['id'] != current['id'])['signature']['status'] = 'pending'
    elif damage == 'basis':
        current['context_version'] = '0'*64
    elif damage == 'card':
        turns[1]['card']['cards'][0]['nutrition_plan']['plan']['targets']['low']['fat'] = 90
    elif damage == 'answer':
        turns[1]['card']['quality']['status'] = 'unverified'
    elif damage == 'based_on':
        current['based_on'] = 'unrelated'
    else:
        turns[1]['facts'] = [row for row in turns[1]['facts'] if row['tool'] != 'get_nutrition_plan_proposal']
    result = evaluate_run(scenario, turns, observed, lambda _: {'status': 'passed', 'issues': []})
    assert result['status'] == result['deterministic_status'] == 'failed'
