"""索引同步复用必须与全量一致；撤权、期限、原始SQL、恢复和并发均不能复用旧资格。"""
import json
import sqlite3
from datetime import date, timedelta

import pytest
from test_retrieval import corpus, note, search

from fitness_agent import retrieval
from fitness_agent.db import Database
from fitness_agent.personal_records import create_personal_record
from fitness_agent.retrieval import read_evidence, sync_index

__all__ = ['corpus']


@pytest.fixture
def collections(monkeypatch):
    """统计真实源扫描次数，不用耗时阈值或模拟结果证明跳过全量处理。"""
    calls=[]
    original=retrieval.collect_sources

    def collect(conn):
        """记录扫描并继续执行原函数，测试权限和内容仍来自真实SQL。"""
        calls.append(True)
        return original(conn)

    monkeypatch.setattr(retrieval,'collect_sources',collect)
    return calls


def test_unchanged_search_and_source_read_skip_collection(corpus, collections):
    """第二次搜索及点击来源共用资格索引；返回同一原话、来源版本与排名。"""
    db,body=corpus
    note(db,'reason','坐姿划船换成绳索，因为器械被占用。')
    first=search(db,body)
    second=search(db,body)
    assert first['items']==second['items'] and len(collections)==1
    item=first['items'][0]
    assert read_evidence(db,body,{'id':item['id']})['quote']==item['quote']
    assert len(collections)==1
    with db.transaction() as conn:
        assert sync_index(conn)['changed']==0
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'retrieval_source_%'").fetchone()[0]==9


@pytest.mark.parametrize('kind',['cache','costs','proposals','training_readiness'])
def test_unrelated_writes_do_not_invalidate(corpus, collections, kind):
    """计费、模型缓存和训练候选不属于RAG原文，不能使每次检索重新扫一年资料。"""
    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    search(db,body)
    if kind=='cache':
        db.cache_set('synthetic','value')
    elif kind=='costs':
        db.reserve_cost('synthetic',.001)
        db.release_cost('synthetic')
    else:
        db.put(kind,'synthetic',{'id':'synthetic','status':'pending'})
    assert search(db,body)['items'] and len(collections)==1


@pytest.mark.parametrize('operation',['insert','update','delete','replace'])
def test_raw_sql_source_mutation_is_seen(corpus, collections, operation):
    """绕过Python写助手的原始SQL也必须触发失效，不能靠约定维护缓存。"""
    db,body=corpus
    row=note(db,'reason','坐姿划船换成绳索。')
    search(db,body)
    with db.transaction() as conn:
        if operation=='delete':
            conn.execute("DELETE FROM entities WHERE kind='chat_turns' AND id='reason'")
        else:
            new={**row,'text':'俯卧撑不适用这条历史'}
            if operation=='insert':
                new['id']='new'
                conn.execute('INSERT INTO entities VALUES(?,?,?)',('chat_turns','new',json.dumps(new,ensure_ascii=False)))
            elif operation=='replace':
                conn.execute('INSERT OR REPLACE INTO entities VALUES(?,?,?)',('chat_turns','reason',json.dumps(new,ensure_ascii=False)))
            else:
                conn.execute("UPDATE entities SET data=? WHERE kind='chat_turns' AND id='reason'",(json.dumps(new,ensure_ascii=False),))
    result=search(db,body)
    assert len(collections)==2
    assert bool(result['items'])==(operation=='insert')


def test_personal_permission_revocation_removes_cached_evidence(corpus, collections):
    """本人撤回身体资料授权后，旧命中和来源点击均不能继续读取。"""
    from fastapi import HTTPException

    db,body=corpus
    row=create_personal_record(db,{'request_id':'synthetic-body-note','record':{'kind':'body_status','event_date':'2026-10-01',
        'category':'current_limitation','content':'坐姿划船时本人觉得右肩不适','resolved':False,
        'valid_until':None,'source_description':'本人报告','use_for_planning':True}})
    first=search(db,body,include_body_status=True,collections=['personal_notes'])
    assert first['items']
    with db.transaction() as conn:
        payload=json.loads(conn.execute('SELECT payload FROM personal_records WHERE id=?',(row['id'],)).fetchone()[0])
        payload['use_for_planning']=False
        conn.execute('UPDATE personal_records SET payload=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),row['id']))
    assert search(db,body,include_body_status=True,collections=['personal_notes'])['items']==[]
    with pytest.raises(HTTPException) as error:
        read_evidence(db,body,{'id':first['items'][0]['id'],'include_body_status':True})
    assert error.value.status_code==404 and len(collections)==2


def test_date_rollover_and_source_projection_change_invalidate(corpus, collections, monkeypatch):
    """即使没有数据库写入，上海日期到期和投影源码变化也不能复用旧索引。"""
    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    search(db,body)
    monkeypatch.setattr(retrieval,'shanghai_today',lambda:date(2026,10,17))
    search(db,body)
    monkeypatch.setattr(retrieval,'INDEX_SOURCE_SIGNATURE','changed-code-projection')
    search(db,body)
    assert len(collections)==3


@pytest.mark.parametrize('repair',['trigger_missing','trigger_modified','documents_missing','fts_missing','documents_modified'])
def test_missing_or_modified_derived_state_rebuilds(corpus, collections, repair):
    """维护删除、旧代码修改或缺失触发器均强制复核源资格，不能误信元数据。"""
    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    first=search(db,body)
    with db.transaction() as conn:
        if repair in {'trigger_missing','trigger_modified'}:
            conn.execute('DROP TRIGGER retrieval_source_entities_update')
            conn.execute("UPDATE entities SET data=json_set(data,'$.text','俯卧撑已改正') WHERE kind='chat_turns' AND id='reason'")
            if repair=='trigger_modified':
                conn.execute('CREATE TRIGGER retrieval_source_entities_update AFTER UPDATE ON entities BEGIN SELECT 1; END')
        elif repair=='documents_missing':
            conn.execute('DROP TABLE retrieval_documents')
        elif repair=='fts_missing':
            conn.execute('DROP TABLE retrieval_fts')
        else:
            conn.execute("UPDATE retrieval_documents SET payload=json_set(payload,'$.quote','未经授权的伪造摘录')")
    result=search(db,body)
    assert len(collections)==2
    if repair.startswith('trigger'):
        assert result['items']==[]
    else:
        assert result['items']==first['items']


def test_transaction_rollback_does_not_publish_revision_or_wrong_index(corpus, collections):
    """源写入、变更编号与索引重建同事务回滚；回滚不能把新摘要当成已同步。"""
    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    first=search(db,body)
    with pytest.raises(RuntimeError),db.transaction() as conn:
        conn.execute("UPDATE entities SET data=json_set(data,'$.text','俯卧撑暂时更正') WHERE kind='chat_turns' AND id='reason'")
        assert sync_index(conn)['changed']>0
        raise RuntimeError('synthetic rollback')
    assert search(db,body)['items']==first['items'] and len(collections)==2


def test_sqlite_backup_reopen_and_other_database_remain_separate(corpus, collections, tmp_path):
    """备份/重开保留一致索引；另一个用户数据库不能复用这里的变更编号或文本。"""
    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    first=search(db,body)
    backup=tmp_path/'restored.sqlite3'
    with db.connect() as source,sqlite3.connect(backup) as target:
        source.backup(target)
    reopened=Database(backup)
    assert search(reopened,body)['items']==first['items'] and len(collections)==1
    other=Database(tmp_path/'other-user.sqlite3')
    assert search(other,body)['items']==[] and len(collections)==2


def test_expired_stage_memory_is_removed_without_source_write(corpus, collections, monkeypatch):
    """阶段到期依赖日期；不能仅以触发器没有变化为由保留已失效偏好。"""
    db,body=corpus
    today=date(2026,10,16)
    db.put('memories','stage',{'id':'stage','content':'坐姿划船先维持','source_quote':'坐姿划船先维持',
        'scope':'stage','status':'active','created_at':'2026-10-01T08:00:00Z','context':None,'expires_on':today.isoformat()})
    assert search(db,body,collections=['memories'])['items']
    monkeypatch.setattr(retrieval,'shanghai_today',lambda:today+timedelta(days=1))
    assert search(db,body,collections=['memories'])['items']==[] and len(collections)==2


def test_committed_concurrent_change_is_seen_after_current_snapshot(corpus, collections):
    """写者不能越过当前事务；写入提交后的下一次检索必须重建，不继续返回旧摘录。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    search(db,body)
    started=Event()

    def change():
        """另一连接真实提交更正，不能共享读事务或靠模拟版本制造失效。"""
        started.set()
        db.update('chat_turns','reason',text='坐姿划船已改为更正后的新安排')

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction() as conn:
            future=pool.submit(change)
            assert started.wait(5) and not future.done()
            assert sync_index(conn)['changed']==0
        future.result(timeout=5)
    result=search(db,body)
    assert '更正后' in result['items'][0]['quote'] and len(collections)==2


def test_failed_rebuild_never_falls_back_to_old_authorization(corpus, monkeypatch):
    """容量/重建失败必须失败关闭；不能用旧索引伪装当前成功，修复后仍需重新同步。"""
    from fastapi import HTTPException

    db,body=corpus
    note(db,'reason','坐姿划船换成绳索。')
    search(db,body)
    db.update('chat_turns','reason',text='坐姿划船已更正的新记录')
    original=retrieval.collect_sources

    def fail(conn):
        """模拟源扫描在读快照内因容量失败，不修改数据库或返回固定来源。"""
        raise HTTPException(413,'synthetic capacity exceeded')

    monkeypatch.setattr(retrieval,'collect_sources',fail)
    with pytest.raises(HTTPException) as error:
        search(db,body)
    assert error.value.status_code==413
    monkeypatch.setattr(retrieval,'collect_sources',original)
    assert '更正' in search(db,body)['items'][0]['quote']


def test_personal_insert_and_delete_after_first_search_invalidate(corpus, collections):
    """空索引不能挡住后续新增记录；物理删除也必须立刻使旧摘录不可见。"""
    db,body=corpus
    args={'collections':['personal_notes'],'include_body_status':True}
    assert search(db,body,**args)['items']==[]
    row=create_personal_record(db,{'request_id':'synthetic-body-insert','record':{'kind':'body_status',
        'event_date':'2026-10-01','category':'current_limitation','content':'坐姿划船本人的原话',
        'use_for_planning':True}})
    assert search(db,body,**args)['items']
    with db.transaction() as conn:
        conn.execute('DELETE FROM personal_records WHERE id=?',(row['id'],))
    assert search(db,body,**args)['items']==[] and len(collections)==3
