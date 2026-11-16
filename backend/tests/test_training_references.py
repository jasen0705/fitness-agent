"""训练候选隐私投影后仍能指代对象；旧值、标题和状态不能被顺手复用。"""
import importlib.util
import json
from copy import deepcopy

import pytest
from test_agents import ScriptedProvider

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agents import FitnessAgent
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import project_turn, training_proposal_refs
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.providers import ProviderError
from fitness_agent.training_adjustments import TrainingUpdate, create_update, update_context


@pytest.fixture(scope='module')
def first_turn(tmp_path_factory):
    """用正式运行图和真实工具创建无编号候选，前面有25张无关训练单。"""
    spec = importlib.util.spec_from_file_location('training_ref_eval', PROJECT_ROOT/'scripts/evaluate_agent.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    scenario = next(row for row in driver.SCENARIOS if row.id == 'progression.discovery')
    path = tmp_path_factory.mktemp('training-refs')
    turns, observed = driver.run_scenario(scenario, path, driver.ScriptedProvider(driver.scripted_responses(scenario.id)))
    assert not observed['protected_entities_changed'] and turns[0]['status'] == 'completed'
    return driver, path


@pytest.fixture
def context(first_turn, tmp_path):
    """逐测试复制合成数据库，变更、撤回和隔离检查互不污染。"""
    driver, path = first_turn
    db = Database(tmp_path/'app.sqlite3')
    with Database(path/'app.sqlite3').connect() as source, db.connect() as target:
        source.backup(target)
    stored = db.list('chat_turns')[0]
    candidate = next(row['proposal'] for row in stored['card']['cards'] if row.get('proposal'))
    body = Message(text='把刚才那个候选的每个正式组再减2.5kg，其他不变。', request_id='reference-followup-request', thread_id='progression.discovery')
    agent = FitnessAgent(driver.ScriptedProvider([]), db, body, lambda *_: None)
    return driver, db, stored, candidate, body, agent


def test_private_projection_retains_only_opaque_training_locator(context):
    """原始卡片不变，投影只保留可重新查询的对象定位，不携带标题和参数。"""
    _, _, stored, candidate, _, _ = context
    original = deepcopy(stored)
    result = project_turn(stored)
    expected = {'id': candidate['id'], 'target': 'sheet', 'target_id': 'eval-next-sheet'}
    assert result['training_proposal_refs'] == [expected]
    payload = json.loads(result['messages'][0]['content'])
    assert payload['training_proposal_refs'] == [expected]
    encoded = json.dumps(result['messages'], ensure_ascii=False)
    assert '82.5' not in encoded and '合成深蹲进阶' not in encoded and 'set_targets' not in encoded
    assert stored == original


def test_training_locator_ignores_free_data_wrong_kind_and_malformed_card():
    """资料里的proposal字样不能冒充真实卡片，公开定位严格限制字段及长度。"""
    proposal = {'id': 'candidate', 'kind': 'training_update', 'target': 'sheet', 'target_id': 'sheet', 'weight_kg': 80}
    assert training_proposal_refs({'sources': [{'proposal': proposal}]}) == []
    for value in ('text', {**proposal, 'kind': 'other'}, {**proposal, 'target_id': 'x'*129}):
        assert training_proposal_refs({'proposal': value}) == []
    assert training_proposal_refs({'cards': [{'proposal': proposal}]}) == [{'id': 'candidate', 'target': 'sheet', 'target_id': 'sheet'}]


def test_current_context_recovers_target_without_catalog_scan_or_private_title(context):
    """刚才指代从同主题卡片找对象，重读当前状态；不要求用户补内部编号。"""
    driver, db, stored, candidate, _, agent = context
    before = driver.protected_state(db)
    state = agent.current_context()
    row = next(row for row in state['proposals'] if row['id'] == candidate['id'])
    assert row['status'] == 'pending' and row['target_id'] == 'eval-next-sheet'
    sheet = next(row for row in state['sheets'] if row['id'] == 'eval-next-sheet')
    assert sheet['pending_update_id'] == candidate['id'] and 'title' not in sheet
    assert '82.5' not in json.dumps(state) and 'weight_kg' not in json.dumps(state)
    assert driver.protected_state(db) == before and db.get('chat_turns', stored['id']) == stored


@pytest.mark.parametrize('change', ['other_topic', 'withdrawn_turn'])
def test_training_locators_never_cross_topic_or_withdrawn_source(context, change):
    driver, db, stored, _, body, _ = context
    if change == 'other_topic':
        body.thread_id = 'unrelated-topic'
    else:
        db.update('chat_turns', stored['id'], deleted_at='2026-10-01T00:00:00Z')
    agent = FitnessAgent(driver.ScriptedProvider([]), db, body, lambda *_: None)
    assert not agent.current_context().get('proposals') and not agent.current_context().get('sheets')


@pytest.mark.parametrize('change', ['replaced', 'sheet_deleted', 'plan_deleted'])
def test_locator_status_is_refreshed_and_source_cannot_resurrect_old_candidate(context, change):
    _, db, _, candidate, _, agent = context
    replacement = None
    if change == 'replaced':
        targets = [{**row, 'weight_kg': 80} for row in update_context(db, 'sheet', 'eval-next-sheet')['pending']['candidate']['setup'][0]['set_targets']]
        replacement = create_update(db, TrainingUpdate(target='sheet', id='eval-next-sheet', revision=1,
            based_on=candidate['id'], changes=[{'item_id': 'squat', 'weight_kg': 80, 'set_targets': targets}], reason='本人在别处修改候选'), 'external-replacement', '修改候选')
    elif change == 'sheet_deleted':
        db.update('sheets', 'eval-next-sheet', deleted_at='2026-10-01T00:00:00Z')
    else:
        db.update('plans', 'eval-next-plan', deleted_at='2026-10-01T00:00:00Z')
    current = agent.current_context()
    row = next(row for row in current['proposals'] if row['id'] == candidate['id'])
    assert row['status'] == ('superseded' if change == 'replaced' else 'expired')
    assert '82.5' not in json.dumps(current)
    if replacement:
        sheet = next(row for row in current['sheets'] if row['id'] == 'eval-next-sheet')
        assert sheet['pending_update_id'] == replacement['id']
    else:
        assert not current.get('sheets')


def test_pending_head_and_proposal_status_participate_in_resume_guard():
    """断点期间候选替换即使未改训练单revision，也不能继续使用旧的关联状态。"""
    old = {'proposals': [{'id': 'candidate', 'kind': 'training_update', 'target': 'sheet', 'target_id': 'sheet', 'status': 'pending'}],
        'sheets': [{'id': 'sheet', 'status': 'draft', 'revision': 1, 'pending_update_id': 'candidate'}]}
    new = deepcopy(old)
    new['proposals'][0]['status'] = 'superseded'
    assert AgentRuntime.revisions(old) != AgentRuntime.revisions(new)
    new = deepcopy(old)
    new['sheets'][0]['pending_update_id'] = 'replacement'
    assert AgentRuntime.revisions(old) != AgentRuntime.revisions(new)


@pytest.mark.parametrize('external_change', ['none', 'replacement', 'source_correction'])
def test_resume_accepts_own_candidate_but_rejects_external_changes(context, external_change):
    """真实断点允许续完自己的候选；别人替换候选或修正实际组数值后必须先重新提问。"""
    driver, db, _, _, body, _ = context
    read_reference, adjust, answer = driver.scripted_responses('progression.reference')[-3:]

    def fail(messages, tools):
        """候选已提交后模拟模型超时，保留真实检查点供下一次恢复。"""
        raise ProviderError('候选已保存，模拟中断')

    first = ScriptedProvider([read_reference, adjust, fail])
    protected = driver.protected_state(db)
    with pytest.raises(ProviderError, match='模拟中断'):
        FitnessAgent(first, db, body, lambda *_: None).run()
    head = db.get('adjustment_heads', 'sheet:eval-next-sheet')['id']
    assert len(db.list('proposals')) == 2
    if external_change == 'replacement':
        current = update_context(db, 'sheet', 'eval-next-sheet')
        targets = [{**row, 'weight_kg': 77.5} for row in current['pending']['candidate']['setup'][0]['set_targets']]
        create_update(db, TrainingUpdate(target='sheet', id=current['id'], revision=current['revision'], based_on=head,
            changes=[{'item_id': 'squat', 'weight_kg': 77.5, 'set_targets': targets}], reason='外部新候选'), 'external-new', '外部修改')
    elif external_change == 'source_correction':
        db.update('sets', db.list('sets')[0]['id'], weight_kg=70)
    proposals = deepcopy(db.list('proposals'))
    restarted = ScriptedProvider([answer])
    agent = FitnessAgent(restarted, db, body, lambda *_: None)
    if external_change == 'none':
        card = agent.run()
        assert json.loads(card['text'])['weight_kg'] == 80
        assert restarted.keys == [first.keys[-1]] and len(restarted.seen) == 1
        assert driver.protected_state(db) == protected
    else:
        with pytest.raises(ValueError, match='已变化|当前版本'):
            agent.run()
        assert restarted.seen == []
    assert db.list('proposals') == proposals
