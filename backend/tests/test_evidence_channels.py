"""真实导入、统计、同步和模型投影共同验证来源边界，不执行外部网络或模型。"""
from copy import deepcopy

from fitness_agent.agent_tools import AgentTools
from fitness_agent.conversation import Message
from fitness_agent.daily_sync import sync_context
from fitness_agent.db import Database, now
from fitness_agent.external_records import (
    ExternalRecordsConfirm,
    ExternalRecordsPreview,
    confirm_external_records,
    preview_external_records,
)
from fitness_agent.longitudinal_context import LongitudinalQuery, longitudinal_context, longitudinal_evidence
from fitness_agent.training_analytics import shanghai_today, training_analytics
from fitness_agent.training_context import history_for_model


def test_imports_and_empty_sync_are_distinct_evidence_channels(tmp_path):
    """两个真实查询的2组与0组可以同时成立；截断、零值和未知值不改变来源归属。"""
    db = Database(tmp_path/'app.sqlite3')
    day = shanghai_today().isoformat()
    window = {'start_date': day, 'end_date': day}
    preview = preview_external_records(db, ExternalRecordsPreview(source_name='合成截图导入',
        content=f'日期,动作,重量,次数,单位\n{day},划船,0,8,kg\n{day},划船,,10,kg', format='csv'))
    confirm_external_records(db, ExternalRecordsConfirm(preview_id=preview['preview_id'],
        accepted_row_ids=[row['row_id'] for row in preview['rows']]))
    before = deepcopy(db.list('external_sets'))
    tools = AgentTools(db, Message(text='比较来源', request_id='synthetic-channels'), [])
    history = tools.invoke('get_history', {}, 'history-channel')
    summary = training_analytics(db, window)
    long = longitudinal_context(db, LongitudinalQuery(domains=['training'], **window))
    projected = longitudinal_evidence(long)
    sync = sync_context(db, window)
    assert history['summary']['recorded_sets_count'] == summary['summary']['recorded_sets'] == 2
    assert projected['summary']['training']['recorded_sets'] == 2 and sync['completed_sets'] == 0
    for scope in (history['source_scope'], summary['source_scope'], projected['sources']['training']['scope']):
        assert 'confirmed_imports' in scope['included'] and 'xunji_api' in scope['excluded']
    assert 'confirmed_imports' in sync['source_scope']['excluded']
    assert sync['coverage']['days_with_sync_state'] == sync['coverage']['failed_sync_days'] == 0
    assert sync['coverage']['days_without_sync_state'] == 1
    compact = history_for_model(history, max_chars=1800)
    assert compact['source_scope'] == history['source_scope']
    assert {row['weight_kg'] for performance in history['performances'] for row in performance['sets']} == {0, None}
    assert db.list('external_sets') == before


def test_successful_empty_sync_and_failed_sync_are_not_the_same(tmp_path):
    """成功同步的空快照与失败状态明确分开；失败保留已存数据，不用空列表推断失败。"""
    db = Database(tmp_path/'app.sqlite3')
    day = shanghai_today().isoformat()
    window = {'start_date': day, 'end_date': day}
    db.put('synced_training_days', day, {'id':day, 'date':day, 'sets':[], 'version':'synthetic-v1', 'synced_at':now()})
    db.put('xunji_sync', day, {'id':day, 'status':'synced'})
    success = sync_context(db, window)
    assert success['completed_sets'] == 0
    assert success['coverage']['days_with_saved_training_snapshot'] == 1
    assert success['coverage']['failed_sync_days'] == 0
    assert success['coverage']['days_without_sync_state'] == 0
    db.update('xunji_sync', day, status='failed')
    failure = sync_context(db, window)
    assert failure['coverage']['failed_sync_days'] == 1
    assert failure['coverage']['days_without_sync_state'] == 0
    assert failure['training'] == success['training']
