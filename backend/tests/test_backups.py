"""备份覆盖WAL、跨年业务数据、附件、新目录恢复和损坏/覆盖/中断边界，不接触个人库。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.backups import INCOMPLETE, create_backup, file_hash, restore_backup, verify_backup
from fitness_agent.config import Settings
from fitness_agent.db import Database


@pytest.fixture
def original(tmp_path):
    """合成库同时包含训练、记忆、饮食/身体表、原始图片和视频帧，以及不应复制的凭据。"""
    source = tmp_path/'original'
    db = Database(source/'app.sqlite3')
    frame = source/'media'/'video'/'frame.jpg'
    frame.parent.mkdir(parents=True)
    frame.write_bytes(b'synthetic-video-frame')
    image = source/'personal-intakes'/'image-1'/'meal.jpg'
    image.parent.mkdir(parents=True)
    image.write_bytes(b'synthetic-meal-image')
    (source/'access-token').write_text('original-secret-token',encoding='utf-8')
    (source/'.env').write_text('SECRET=do-not-copy',encoding='utf-8')
    (source/'chat-checkpoints.sqlite3').write_bytes(b'excluded-runtime-checkpoint')
    db.put('sources','video',{'id':'video','media_path':str(frame),'original_path':str(frame),'text':str(frame)})
    db.put('plans','plan',{'id':'plan','items':[], 'evidence':{'frames':[{'path':str(frame)}]}})
    db.put('memories','memory',{'id':'memory','status':'active','content':'2025年开始记录，未知保持未知'})
    db.put('sets','set',{'id':'set','date':'2025-01-01','weight_kg':None,'reps':8})
    db.put('personal_intakes','image-1',{'id':'image-1','kind':'image','media_name':'meal.jpg','status':'uploaded'})
    db.reserve_cost('historical-call',.03)
    db.settle_cost('historical-call',.02,{'synthetic_tokens':20})
    with db.transaction() as conn:
        for identity, kind in [('meal','meal'),('body','body_status'),('weight','measurement')]:
            payload = json.dumps({'kind':kind,'event_date':'2025-01-01','unknown':None,'zero':0,'use_for_planning':False})
            conn.execute('INSERT INTO personal_records VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (identity,'local',kind,'2025-01-01',payload,payload,'本人原话','request-'+identity,1,
                    '2025-01-01','2025-01-01',None))
    return source, db


def test_wal_full_records_and_media_restore_without_original(original, tmp_path):
    """保持WAL连接开放，迁走原目录后仍能读取恢复图片，未知/授权/原话及所有表保真。"""
    source, db = original
    with closing(db._connection()) as keeper:
        keeper.execute("CREATE TABLE extra_business(value TEXT)")
        keeper.execute("INSERT INTO extra_business VALUES('committed-in-wal')")
        keeper.commit()
        assert (source/'app.sqlite3-wal').exists()
        result = create_backup(source,tmp_path/'backup')
        assert result['integrity'] == 'passed' and result['credential_files_excluded']
    manifest = json.loads((tmp_path/'backup'/'manifest.json').read_text(encoding='utf-8'))
    assert 'access-token' not in manifest['files'] and '.env' not in manifest['files']
    assert 'chat-checkpoints.sqlite3' not in manifest['files']
    assert source.parent.resolve() == (tmp_path/'lost-original').parent.resolve() == tmp_path.resolve()
    source.rename(tmp_path/'lost-original')
    restored = tmp_path/'restored'
    result = restore_backup(tmp_path/'backup',restored)
    assert result['restored'] and not (restored/INCOMPLETE).exists()
    assert not (restored/'access-token').exists()
    copy = Database(restored/'app.sqlite3')
    assert copy.get('sets','set')['weight_kg'] is None
    assert copy.get('memories','memory')['content'] == '2025年开始记录，未知保持未知'
    source_row = copy.get('sources','video')
    assert Path(source_row['media_path']).read_bytes() == b'synthetic-video-frame'
    assert source_row['text'] == str(source/'media'/'video'/'frame.jpg')
    assert copy.get('plans','plan')['evidence']['frames'][0]['path'] == str(restored/'media'/'video'/'frame.jpg')
    with copy.connect() as conn:
        assert conn.execute('SELECT value FROM extra_business').fetchone()[0] == 'committed-in-wal'
        rows = conn.execute('SELECT payload,original_payload,source_text FROM personal_records').fetchall()
        assert len(rows) == 3 and all(json.loads(row[0])['use_for_planning'] is False for row in rows)
        assert all(row[0] == row[1] and row[2] == '本人原话' for row in rows)
        assert conn.execute("SELECT status,reserved,spent FROM costs WHERE key='historical-call'").fetchone()[:] == ('settled',0,.02)
    app = create_app(Settings(_env_file=None,data_dir=restored),run_workers=False)
    token = (restored/'access-token').read_text(encoding='utf-8').strip()
    assert token != 'original-secret-token'
    with TestClient(app) as client:
        route = '/api/personal-intakes/image-1/media'
        assert client.get(route,headers={'X-Access-Token':'original-secret-token'}).status_code == 401
        response = client.get(route,headers={'X-Access-Token':token})
        assert response.status_code == 200 and response.content == b'synthetic-meal-image'
    assert verify_backup(tmp_path/'backup')['integrity'] == 'passed'


@pytest.mark.parametrize('kind,status',[('jobs','queued'),('chat_turns','running'),('retrieval_jobs','running'),('personal_intakes','processing')])
def test_active_work_cannot_be_copied_and_replayed(original,tmp_path,kind,status):
    """未完成任务不随备份复活，不偷偷取消原任务或释放费用。"""
    source, db = original
    db.put(kind,'active',{'id':'active','status':status})
    with pytest.raises(ValueError,match='未完成任务'):
        create_backup(source,tmp_path/'backup')
    assert not (tmp_path/'backup').exists() and db.get(kind,'active')['status'] == status


def test_reserved_cost_is_not_released_or_restored_as_free_retry(original,tmp_path):
    """仍占用费用预留时拒绝备份，账本原值保持。"""
    source, db = original
    db.reserve_cost('inflight',.05)
    with pytest.raises(ValueError,match='费用预留'):
        create_backup(source,tmp_path/'backup')
    with db.connect() as conn:
        assert conn.execute("SELECT status,reserved FROM costs WHERE key='inflight'").fetchone()[:] == ('reserved',.05)


@pytest.mark.parametrize('damage',['change','delete','extra'])
def test_corrupted_or_incomplete_backup_never_creates_restore(original,tmp_path,damage):
    """文件被改、丢失或插入时拒绝恢复，先验证再创建目标。"""
    source, _ = original
    backup = tmp_path/'backup'
    create_backup(source,backup)
    path = backup/'data'/'media'/'video'/'frame.jpg'
    if damage == 'change':
        path.write_bytes(b'changed')
    elif damage == 'delete':
        path.unlink()
    else:
        (backup/'data'/'unexpected').write_bytes(b'extra')
    with pytest.raises(ValueError):
        restore_backup(backup,tmp_path/'restored')
    assert not (tmp_path/'restored').exists()


@pytest.mark.parametrize('name',['../outside','/absolute','C:/outside','a\\b','a/../b'])
def test_manifest_paths_cannot_escape_output(original,tmp_path,name):
    """外部修改清单不能覆盖源目录或同级文件。"""
    source, _ = original
    backup = tmp_path/'backup'
    create_backup(source,backup)
    path = backup/'manifest.json'
    manifest = json.loads(path.read_text(encoding='utf-8'))
    manifest['files'][name] = manifest['files'].pop('app.sqlite3')
    path.write_text(json.dumps(manifest),encoding='utf-8')
    with pytest.raises(ValueError):
        restore_backup(backup,tmp_path/'restored')
    assert not (tmp_path/'restored').exists() and (source/'app.sqlite3').is_file()


def test_existing_targets_and_nested_outputs_are_never_overwritten(original,tmp_path):
    """备份或恢复目标存在即失败，包括空目录和原数据目录。"""
    source, _ = original
    backup = tmp_path/'backup'
    create_backup(source,backup)
    before = file_hash(backup/'data'/'app.sqlite3')
    with pytest.raises(FileExistsError):
        create_backup(source,backup)
    with pytest.raises(FileExistsError):
        restore_backup(backup,source)
    with pytest.raises(ValueError):
        create_backup(source,source/'nested')
    assert file_hash(backup/'data'/'app.sqlite3') == before


@pytest.mark.parametrize('damage',['error','corrupt'])
def test_interrupted_restore_stays_unstartable(original,tmp_path,monkeypatch,damage):
    """复制失败后保留未完成标记，应用不能创建令牌或运行后台任务。"""
    from fitness_agent import backups

    source, _ = original
    backup = tmp_path/'backup'
    create_backup(source,backup)
    real_copy = backups.shutil.copyfile
    def fail(source,target,*args,**kwargs):
        """模拟磁盘写入失败，仅影响此隔离测试。"""
        if damage == 'error':
            raise OSError('synthetic disk failure')
        real_copy(source,target,*args,**kwargs)
        Path(target).write_bytes(b'corrupt-copy')
    monkeypatch.setattr(backups.shutil,'copyfile',fail)
    restored = tmp_path/'restored'
    with pytest.raises((OSError,ValueError)):
        restore_backup(backup,restored)
    assert (restored/INCOMPLETE).is_file()
    with pytest.raises(ValueError,match='恢复尚未完成'):
        create_app(Settings(_env_file=None,data_dir=restored),run_workers=False)
    assert not (restored/'access-token').exists()


def test_source_changes_during_copy_are_not_published(original,tmp_path,monkeypatch):
    """复制期间源附件改变时不生成完成清单，也不尝试回写原文件。"""
    from fitness_agent import backups

    source, _ = original
    real_copy = backups.shutil.copyfile
    def change_during_copy(origin,target):
        """模拟另一个进程在复制期间改附件。"""
        real_copy(origin,target)
        origin.write_bytes(b'concurrently-changed')
    monkeypatch.setattr(backups.shutil,'copyfile',change_during_copy)
    with pytest.raises(ValueError,match='附件发生变化'):
        create_backup(source,tmp_path/'backup')
    assert not (tmp_path/'backup'/'manifest.json').exists()


def test_linked_source_is_refused(original,tmp_path):
    """来源目录中的链接不能把外部文件带入备份。"""
    source, _ = original
    external = tmp_path/'outside.txt'
    external.write_bytes(b'outside')
    try:
        (source/'linked').symlink_to(external)
    except OSError:
        pytest.skip('当前Windows账户不具备创建符号链接权限')
    with pytest.raises(ValueError,match='链接'):
        create_backup(source,tmp_path/'backup')
    assert not (tmp_path/'backup').exists()


def test_invalid_sqlite_is_rejected_even_if_file_hash_was_updated(original,tmp_path):
    """文件哈希匹配不等于数据库可读；结构损坏不能进入恢复目标。"""
    source, _ = original
    backup = tmp_path/'backup'
    create_backup(source,backup)
    database = backup/'data'/'app.sqlite3'
    database.write_bytes(b'not-a-sqlite-database')
    path = backup/'manifest.json'
    manifest = json.loads(path.read_text(encoding='utf-8'))
    manifest['files']['app.sqlite3'] = {'bytes':database.stat().st_size,'sha256':file_hash(database)}
    path.write_text(json.dumps(manifest),encoding='utf-8')
    with pytest.raises((ValueError,sqlite3.DatabaseError)):
        restore_backup(backup,tmp_path/'restored')
    assert not (tmp_path/'restored').exists()


def test_cli_create_verify_restore_and_refuse_existing_output(original,tmp_path,capsys):
    """用户实际命令入口支持含中文空格路径，错误非零退出且不覆盖已有目录。"""
    from fitness_agent.backups import main

    source, _ = original
    backup, restored = tmp_path/'合成 备份', tmp_path/'恢复 结果'
    main(['create','--data-dir',str(source),'--output',str(backup)])
    assert json.loads(capsys.readouterr().out)['integrity'] == 'passed'
    main(['verify','--backup',str(backup)])
    assert json.loads(capsys.readouterr().out)['files'] == 3
    main(['restore','--backup',str(backup),'--output',str(restored)])
    assert json.loads(capsys.readouterr().out)['restored'] is True
    with pytest.raises(SystemExit) as error:
        main(['restore','--backup',str(backup),'--output',str(restored)])
    assert error.value.code == 1 and '不会覆盖' in capsys.readouterr().err


def test_explicit_access_token_configuration_is_not_overridden_by_restore(original,tmp_path):
    """恢复不复制旧访问码，也不承诺覆盖用户显式配置；自动生成只适用于自动模式。"""
    source, _ = original
    backup, restored = tmp_path/'backup', tmp_path/'restored'
    create_backup(source,backup)
    result = restore_backup(backup,restored)
    assert result['access_token_file_restored'] is False
    settings = Settings(_env_file=None,data_dir=restored,access_token='explicit-test-token')
    app = create_app(settings,run_workers=False)
    assert not (restored/'access-token').exists()
    with TestClient(app) as client:
        assert client.get('/api/personal-intakes/image-1/media',headers={'X-Access-Token':'explicit-test-token'}).status_code == 200
        assert client.get('/api/personal-intakes/image-1/media',headers={'X-Access-Token':'original-secret-token'}).status_code == 401
