"""训练单目录必须能找到第一页以外的目标，分页不泄漏整份训练单或改变训练。"""
import pytest
from pydantic import ValidationError

from fitness_agent.agent_tools import AgentTools
from fitness_agent.config import Settings
from fitness_agent.conversation import Message
from fitness_agent.db import Database


def tools_for(db, session_id=None):
    """只读普通主题与绑定会话共用正式工具入口，不读取本机模型配置。"""
    return AgentTools(db, Message(text='查找合成肩部草稿训练单，不采用不开始', request_id='catalog-test-request', session_id=session_id), [], Settings(_env_file=None))


def test_old_target_is_discoverable_and_pages_cover_catalog_without_hydrating_sheets(tmp_path, monkeypatch):
    """SQL先筛选再分页；不将全部训练单大快照读入Python，目录顺序不当训练时间。"""
    db = Database(tmp_path/'app.sqlite3')
    db.put('sheets', 'old', {'id': 'old', 'title': '合成肩部100%_训练', 'status': 'draft', 'plan_id': 'p', 'plan': {'private': 'LARGE_PRIVATE_PLAN'}})
    for index in range(25):
        db.put('sheets', f'new-{index}', {'id': f'new-{index}', 'title': f'合成其他{index}', 'status': 'ready'})
    db.put('sheets', 'deleted', {'id': 'deleted', 'title': '合成肩部100%_训练', 'status': 'draft', 'deleted_at': '2026-01-01'})
    db.put('plans', 'retired', {'id': 'retired', 'deleted_at': '2026-01-01'})
    db.put('sheets', 'retired-child', {'id': 'retired-child', 'plan_id': 'retired', 'title': '合成肩部100%_训练', 'status': 'draft'})
    original_list = db.list

    def bounded(kind, **kwargs):
        """测试禁止全量展开训练单，其他既有只读入口继续复用。"""
        assert kind != 'sheets', '目录查询不应全量读取训练单快照'
        return original_list(kind, **kwargs)

    monkeypatch.setattr(db, 'list', bounded)
    tools = tools_for(db)
    first = tools.invoke('get_training_state', {}, 'first')
    assert len(first['sheets']) == 20 and first['sheets_page']['total'] == 26
    assert first['sheets_page']['has_more'] and first['sheets_page']['next_offset'] == 20
    second = tools.invoke('get_training_state', {'offset': 20}, 'next')
    assert len(second['sheets']) == 6 and not second['sheets_page']['has_more'] and second['sheets_page']['next_offset'] is None
    assert len({row['id'] for row in first['sheets']+second['sheets']}) == 26
    target = tools.invoke('get_training_state', {'query': '  100%_  ', 'status': 'draft'}, 'find')
    assert target['sheets_filter']['query'] == '100%_' and target['sheets_page']['total'] == 1
    assert target['sheets'][0]['id'] == 'old' and 'plan' not in target['sheets'][0]
    assert not tools.invoke('get_training_state', {'query': "' OR 1=1 --"}, 'literal')['sheets']
    assert tools.invoke('get_training_state', {'offset': 100}, 'past')['sheets_page']['total'] == 26
    assert db.get('sheets', 'old')['plan'] == {'private': 'LARGE_PRIVATE_PLAN'}
    db.update('plans', 'retired', deleted_at=None)
    restored = tools.invoke('get_training_state', {'query': '100%_', 'status': 'draft'}, 'restored-parent')
    assert {row['id'] for row in restored['sheets']} == {'old', 'retired-child'}


def test_empty_catalog_is_complete_and_active_context_filters_are_rejected(tmp_path):
    """空目录明确零页；绑定活动会话时不能无声忽略其他训练单的查询条件。"""
    db = Database(tmp_path/'app.sqlite3')
    result = tools_for(db).invoke('get_training_state', {}, 'empty')
    assert result['sheets'] == [] and result['sheets_page']['total'] == 0 and not result['sheets_page']['has_more']
    with pytest.raises(ValueError, match='普通主题'):
        tools_for(db, 'bound-session').invoke('get_training_state', {'query': '其他训练单'}, 'bound')


@pytest.mark.parametrize('arguments', [{'offset': -1}, {'offset': 2**63}, {'offset': True}, {'limit': 21}, {'status': 'invented'}])
def test_catalog_parameters_reject_invalid_bounds_before_sql(tmp_path, arguments):
    """未知状态、布尔偏移和SQLite整数溢出不能绕过参数边界。"""
    with pytest.raises(ValidationError):
        tools_for(Database(tmp_path/'app.sqlite3')).invoke('get_training_state', arguments, 'invalid')
