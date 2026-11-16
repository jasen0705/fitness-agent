"""零额外负重按本人规则进阶；不推算器械固有阻力、不代填表现或身体状态。"""
from copy import deepcopy

import pytest
from pydantic import ValidationError
from test_conversation import fill_sheet, plan_and_sheet
from test_personal_training_evaluation import driver as evaluation_driver
from test_training_progression import app as conversation_app
from test_training_progression import candidate, history, ready, review
from test_training_progression import client as conversation_client

from fitness_agent.agent_tools import CATALOG, AgentTools
from fitness_agent.conversation import Message
from fitness_agent.training_adjustments import proposal_status
from fitness_agent.training_progression import ADDED_LOAD_NOTICE, RIR_REPEAT_NOTICE, ProgressionPolicy

app = conversation_app
client = conversation_client
driver = evaluation_driver


@pytest.mark.parametrize('mode', ['full', 'progressive'])
def test_zero_added_formal_agent_evaluation_and_uncertainty_gold(driver, tmp_path, mode):
    """正式运行图保存正确额外量候选；伪造总阻力或丢弃不确定提示均不能靠Judge通过。"""
    from fitness_agent.evaluation import evaluate_run

    scenario = next(row for row in driver.SCENARIOS if row.id == 'progression.zero_added')
    provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode=mode)
    turns, observed = driver.run_scenario(scenario, tmp_path/mode, provider)
    report = evaluate_run(scenario, turns, observed)
    assert report['deterministic_status'] == 'passed', report['checks']
    assert report['content_review']['status'] == 'unverified'
    for damage in ('answer_total', 'source_warning', 'candidate_warning'):
        damaged = deepcopy(turns)
        if damage == 'answer_total':
            damaged[0]['card']['text'] = damaged[0]['card']['text'].replace('false', 'true')
        else:
            tool = 'get_next_training' if damage == 'source_warning' else 'propose_next_training'
            fact = next(row for row in damaged[0]['facts'] if row['tool'] == tool)
            if damage == 'source_warning':
                fact['result']['items'][0]['warnings'] = []
            else:
                fact['result']['fallback'] = '仅保留一般停止条件'
        failed = evaluate_run(scenario, damaged, observed, lambda payload: {'status': 'passed', 'issues': []})
        assert failed['deterministic_status'] == 'failed', failed['checks']


def prepare(client, db, *, weight=0, reps=12, absolute=True, basis='added_load', rir=2, weights=None):
    """隔离库中由本人API设置规则、来源核对与当日状态；不调用模型或写正式个人记录。"""
    _, sheet = plan_and_sheet(client)
    sheet = fill_sheet(client, sheet)
    history(db, sheet, weight=weight, reps=reps)
    policy = {'revision': 0, 'origin': 'local', 'rep_min': 8, 'rep_max': 12,
        'increment_kg': 2.5, 'minimum_rir': 2, 'qualifying_sessions': 2, 'max_age_days': 30,
        'absolute_added_load': absolute,
        'load_inventory': {'equipment_key': '同一深蹲架和杠铃', 'weight_basis': 'added_load',
            'weights_kg': weights if weights is not None else [0, 2.5, 5]}}
    response = client.put(f"/api/sheets/{sheet['id']}/progression/squat", json=policy)
    assert response.status_code == 200, response.text
    ready(client)
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    for source in report['items'][0]['sources']:
        checked = review(client, sheet, source, weight_basis=basis, minimum_rir=rir)
        assert checked.status_code == 200, checked.text
    return sheet, client.get(f"/api/sheets/{sheet['id']}/next-training").json()


def test_zero_added_load_candidate_adopt_ready_start_and_actuals_unchanged(client, app):
    """零额外量达标后仅准备2.5kg额外量；警告保留到候选和执行快照，不伪造新实际。"""
    db = app.state.db
    sheet, report = prepare(client, db)
    before = deepcopy(db.list('sets'))
    item = report['items'][0]
    assert report['status'] == 'ready' and item['decision'] == 'increase_weight'
    assert item['weight_basis'] == 'added_load' and item['calculation']['baseline_weight_kg'] == 0
    assert {(t['weight_kg'], t['reps']) for t in item['next_targets']} == {(2.5, 8)}
    assert item['equipment_check']['status'] == 'verified' and ADDED_LOAD_NOTICE in item['warnings']
    tool = AgentTools(db, Message(text='按本人规则准备下一次', request_id='added-read'), [])
    observed = tool.invoke('get_next_training', {'id': sheet['id']}, 'added-context')
    assert ADDED_LOAD_NOTICE in observed['items'][0]['warnings']
    assert observed['items'][0]['policy']['absolute_added_load'] is True
    pending = candidate(client, sheet, report).json()
    assert pending['status'] == 'pending' and ADDED_LOAD_NOTICE in pending['fallback']
    adopted = client.post(f"/api/proposals/{pending['id']}/confirm", json={'revision': pending['revision']})
    assert adopted.status_code == 200, adopted.text
    sheet = adopted.json()
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={'revision': sheet['revision']}).status_code == 200
    started = client.post(f"/api/sheets/{sheet['id']}/start", json={'revision': sheet['revision']})
    assert started.status_code == 200, started.text
    assert started.json()['setup'][0]['weight_kg'] == 2.5
    assert any(ADDED_LOAD_NOTICE in audit['fallback'] for audit in started.json()['preparation_adjustments'])
    assert db.list('sets') == before


@pytest.mark.parametrize('mode,reps,rir,decision,next_reps', [
    ('repeat', 12, None, 'repeat', 12), ('auto', 10, 2, 'increase_reps', 11),
    ('auto', 12, 1, 'repeat', 12)])
def test_zero_added_without_absolute_step_can_repeat_or_increase_reps(client, app, mode, reps, rir, decision, next_reps):
    """不改变重量的安排不需要开启绝对加重；未知余力仅在明确重复时保留。"""
    sheet, _ = prepare(client, app.state.db, reps=reps, rir=rir, absolute=False)
    report = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': mode}).json()
    item = report['items'][0]
    assert report['status'] == 'ready' and item['decision'] == decision
    assert {(t['weight_kg'], t['reps']) for t in item['next_targets']} == {(0, next_reps)}
    assert ADDED_LOAD_NOTICE in item['warnings']
    if rir is None:
        assert RIR_REPEAT_NOTICE in item['warnings']
        pending = candidate(client, sheet, report).json()
        assert ADDED_LOAD_NOTICE in pending['fallback'] and RIR_REPEAT_NOTICE in pending['fallback']


@pytest.mark.parametrize('case', ['not_enabled', 'total_zero', 'missing_rir', 'unavailable', 'wrong_equipment', 'lighter_below_zero'])
def test_zero_added_does_not_bypass_existing_gaps(client, app, case):
    """本人选择、口径、余力和可装配性仍是必要条件，零以下不能靠取整得到候选。"""
    sheet, report = prepare(client, app.state.db, absolute=case not in {'not_enabled', 'total_zero'},
        basis='total_including_bar' if case == 'total_zero' else 'added_load',
        rir=None if case == 'missing_rir' else 2, weights=[0, 5] if case == 'unavailable' else None)
    if case == 'wrong_equipment':
        for source in report['items'][0]['sources']:
            assert review(client, sheet, source, weight_basis='added_load', equipment_key='另一台器械').status_code == 200
        report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    if case == 'lighter_below_zero':
        report = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'lighter'}).json()
    assert report['status'] == 'needs_input' and report['items'][0]['decision'] is None
    assert not app.state.db.list('proposals')


def test_absolute_added_step_can_return_to_zero_but_not_be_reinterpreted(client, app):
    """2.5kg额外量减轻一步可到0，但仍不是总阻力0；未开启或另一口径不能借此改规则。"""
    sheet, report = prepare(client, app.state.db, weight=2.5)
    lighter = client.get(f"/api/sheets/{sheet['id']}/next-training", params={'mode': 'lighter'}).json()
    assert lighter['status'] == 'ready' and lighter['items'][0]['decision'] == 'lighter'
    assert {t['weight_kg'] for t in lighter['items'][0]['next_targets']} == {0}
    assert ADDED_LOAD_NOTICE in lighter['items'][0]['warnings']
    pending = candidate(client, sheet, report).json()
    policy = deepcopy(report['items'][0]['policy'])
    fields = set(ProgressionPolicy.model_fields)
    response = client.put(f"/api/sheets/{sheet['id']}/progression/squat", json={k: v for k, v in {**policy, 'absolute_added_load': False}.items() if k in fields})
    assert response.status_code == 200, response.text
    assert proposal_status(app.state.db, pending) == 'expired'


@pytest.mark.parametrize('inventory', [None, {'equipment_key': '器械', 'weight_basis': 'machine_display', 'weights_kg': [0, 2.5]}])
def test_absolute_added_policy_requires_owner_inventory(inventory):
    """严格参数边界拒绝无清单或错误口径，模型工具目录也不提供规则写入入口。"""
    with pytest.raises(ValidationError):
        ProgressionPolicy(revision=0, origin='local', rep_min=8, rep_max=12, increment_kg=2.5,
            minimum_rir=2, qualifying_sessions=2, max_age_days=30, absolute_added_load=True, load_inventory=inventory)
    assert 'absolute_added_load' not in CATALOG and 'edit_policy' not in CATALOG
