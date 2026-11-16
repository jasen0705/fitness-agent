"""本地数据备份与新目录恢复：保留业务库和附件，不迁移凭据或运行中的模型任务。"""
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

FORMAT = 'lianji-backup-v1'
INCOMPLETE = '.restore-incomplete'
RUNTIME_DATABASES = {'checkpoints.sqlite3', 'chat-checkpoints.sqlite3'}
PATH_FIELDS = {'path', 'media_path', 'original_path', 'directory', 'file_path'}
PATH_KINDS = {'sources', 'jobs', 'plans', 'session_plans'}


def file_hash(path):
    """流式计算校验值，大视频不整段读入内存。"""
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def checked_path(root, name):
    """只接受规范相对文件名，拒绝路径穿越、盘符、链接及Windows目录联接。"""
    if not isinstance(name, str):
        raise TypeError('备份文件名必须是字符串')
    relative = PurePosixPath(name)
    if not relative.parts or str(relative) != name or relative.is_absolute() or '\\' in name or ':' in name or '..' in relative.parts:
        raise ValueError('备份文件名不在允许范围内')
    path = root.joinpath(*relative.parts)
    for parent in [path, *path.parents]:
        if parent.is_symlink() or parent.is_junction():
            raise ValueError('备份不支持符号链接或目录联接')
        if parent == root:
            break
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('备份文件越过数据目录')
    return path


def separate(source, destination):
    """源和目标不可相互包含，目标必须是尚不存在的新目录。"""
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        raise ValueError('源目录与目标目录不能相互包含')
    if destination.exists():
        raise FileExistsError('目标已存在，请选择新目录；不会覆盖已有数据')


def excluded(name):
    """凭据、SQLite旁文件及可重建的运行检查点不进入备份。"""
    first = name.split('/', 1)[0]
    return first in {'access-token', INCOMPLETE} or first.startswith('.env') or any(
        name == database or name in {database + suffix for suffix in ('-wal', '-shm', '-journal')}
        for database in RUNTIME_DATABASES | {'app.sqlite3'})


def inventory(root, *, backup_source=False):
    """枚举文件并记录变化标记；不跟随链接，也不把复制中的变化当成完整备份。"""
    result = {}
    for path in root.rglob('*'):
        name = path.relative_to(root).as_posix()
        checked_path(root, name)
        if path.is_file() and (not backup_source or not excluded(name)):
            if path.suffix == '.sqlite3' and backup_source:
                raise ValueError('发现未支持的额外SQLite数据库，请先明确其备份方式')
            info = path.stat()
            result[name] = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    return result


def connect_readonly(path):
    """缺少源文件时直接失败，不能由SQLite静默创建空库。"""
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)


def check_database(conn):
    """校验SQLite结构和本项目核心表，不输出用户内容。"""
    if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('SQLite完整性检查未通过')
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'entities', 'personal_records', 'personal_record_revisions', 'costs'} <= tables:
        raise ValueError('备份不是受支持的练记业务数据库')


def check_idle(conn):
    """拒绝正在执行或已预留付费的任务，恢复后不自动重放未完成模型调用。"""
    active = conn.execute("""SELECT count(*) FROM entities WHERE
        (kind IN ('jobs','chat_turns','retrieval_jobs') AND json_extract(data,'$.status') IN ('queued','running'))
        OR (kind='personal_intakes' AND json_extract(data,'$.status')='processing')""").fetchone()[0]
    reserved = conn.execute("SELECT count(*) FROM costs WHERE status='reserved' OR reserved>0").fetchone()[0]
    if active or reserved:
        raise ValueError('存在未完成任务或费用预留，请先完成/处理任务并停止服务后再备份或恢复')


def create_backup(data_dir, destination):
    """停服后复制业务库与现存附件，SQLite使用backup包含WAL；失败目录保留但不发布清单。"""
    source, output = Path(data_dir).absolute(), Path(destination).absolute()
    checked_path(source.parent, source.name)
    checked_path(output.parent, output.name)
    source, output = source.resolve(), output.resolve()
    separate(source, output)
    if (source / INCOMPLETE).exists() or not (source / 'app.sqlite3').is_file():
        raise ValueError('源数据目录不存在或恢复尚未完成')
    initial = inventory(source, backup_source=True)
    with closing(sqlite3.connect(source / 'app.sqlite3', timeout=1)) as guard:
        guard.execute('BEGIN IMMEDIATE')
        check_database(guard)
        check_idle(guard)
        output.mkdir(parents=True, exist_ok=False)
        payload = output / 'data'
        payload.mkdir()
        with closing(connect_readonly(source / 'app.sqlite3')) as original, closing(sqlite3.connect(payload / 'app.sqlite3')) as copied:
            original.backup(copied)
            copied.execute('PRAGMA journal_mode=DELETE')
            check_database(copied)
        for name in initial:
            destination_file = checked_path(payload, name)
            destination_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(checked_path(source, name), destination_file)
        if initial != inventory(source, backup_source=True):
            raise ValueError('复制期间附件发生变化，备份未完成；请停止服务后使用新目录重试')
    files = {name: {'bytes': path.stat().st_size, 'sha256': file_hash(path)}
        for name in inventory(payload) for path in [checked_path(payload, name)]}
    manifest = {'format': FORMAT, 'created_at': datetime.now(UTC).isoformat(), 'source_data_dir': str(source),
        'files': files, 'excluded': ['access-token', '.env*', 'checkpoints.sqlite3*', 'chat-checkpoints.sqlite3*', 'SQLite sidecars'],
        'scope': '业务库全部表与数据目录现存附件；不含模型凭据或可恢复的运行检查点。需要停服，复制期间文件变化会失败。'}
    with (output / 'manifest.json').open('x', encoding='utf-8') as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    return verify_backup(output)


def verify_backup(backup_dir):
    """核对清单、文件哈希、数据库与任务状态；校验值检测损坏，不提供来源签名认证。"""
    backup = Path(backup_dir).absolute()
    checked_path(backup.parent, backup.name)
    manifest_path = checked_path(backup, 'manifest.json')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or manifest.get('format') != FORMAT or not isinstance(manifest.get('files'), dict) or 'app.sqlite3' not in manifest['files']:
        raise ValueError('备份格式或清单不完整')
    if not isinstance(manifest.get('source_data_dir'), str) or not Path(manifest['source_data_dir']).is_absolute():
        raise ValueError('备份缺少有效源目录定位')
    payload = checked_path(backup, 'data')
    if set(inventory(payload)) != set(manifest['files']):
        raise ValueError('备份文件与清单不一致')
    for name, expected in manifest['files'].items():
        path = checked_path(payload, name)
        if not isinstance(expected, dict) or type(expected.get('bytes')) is not int or expected['bytes'] < 0 or not isinstance(expected.get('sha256'), str):
            raise ValueError('备份文件校验信息不完整')
        if name != 'app.sqlite3' and excluded(name):
            raise ValueError('清单包含不允许迁移的凭据或运行状态')
        if path.stat().st_size != expected['bytes'] or file_hash(path) != expected['sha256']:
            raise ValueError('备份校验值不符，不能恢复')
    with closing(connect_readonly(payload / 'app.sqlite3')) as conn:
        check_database(conn)
        check_idle(conn)
    return {'format': FORMAT, 'files': len(manifest['files']), 'bytes': sum(row['bytes'] for row in manifest['files'].values()),
        'integrity': 'passed', 'credential_files_excluded': True, 'running_model_tasks_included': False}


def rebase_paths(value, old_root, new_root, *, field=None):
    """仅迁移已知技术路径字段，用户正文、引文与历史原话保持原值。"""
    if isinstance(value, dict):
        return {key: rebase_paths(item, old_root, new_root, field=key) for key, item in value.items()}
    if isinstance(value, list):
        return [rebase_paths(item, old_root, new_root, field=field) for item in value]
    if field in PATH_FIELDS and isinstance(value, str) and value:
        path = Path(os.path.normpath(value))
        if path.is_absolute() and path.is_relative_to(old_root):
            return str(new_root / path.relative_to(old_root))
    return value


def restore_backup(backup_dir, destination):
    """恢复到新目录并迁移媒体定位，完成校验前保留启动阻断标记，不覆盖原库。"""
    verified = verify_backup(backup_dir)
    backup, output = Path(backup_dir).resolve(), Path(destination).absolute()
    checked_path(output.parent, output.name)
    output = output.resolve()
    separate(backup, output)
    manifest = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
    old_root = Path(os.path.normpath(manifest['source_data_dir']))
    separate(old_root, output)
    output.mkdir(parents=True, exist_ok=False)
    marker = output / INCOMPLETE
    marker.write_text('恢复尚未完成，禁止启动应用。请保留原备份，改用新目录重试。', encoding='utf-8')
    for name, expected in manifest['files'].items():
        source, target = checked_path(backup / 'data', name), checked_path(output, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if file_hash(target) != expected['sha256']:
            raise ValueError('恢复复制校验未通过，目标保持未完成状态')
    changed = 0
    with closing(sqlite3.connect(output / 'app.sqlite3')) as conn:
        with conn:
            for kind, identity, raw in conn.execute('SELECT kind,id,data FROM entities').fetchall():
                if kind not in PATH_KINDS:
                    continue
                original = json.loads(raw)
                updated = rebase_paths(original, old_root, output)
                if updated != original:
                    conn.execute('UPDATE entities SET data=? WHERE kind=? AND id=?',
                        (json.dumps(updated, ensure_ascii=False, allow_nan=False), kind, identity))
                    changed += 1
        check_database(conn)
        check_idle(conn)
    marker.unlink()
    return {**verified, 'restored': True, 'rebased_entities': changed, 'access_token_file_restored': False,
        'notice': '未迁移访问码文件；自动访问码模式启动时新建，显式配置时使用该配置。模型凭据需另行配置；来源变化可使旧候选失效，需要重新核对。'}


def main(argv=None):
    """运维CLI显式指定路径，不读取.env，不上传、调用模型或自动替换正式目录。"""
    import argparse

    parser = argparse.ArgumentParser(description='练记本地备份/校验/恢复；先停止服务，恢复只写新目录。')
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('create')
    create.add_argument('--data-dir', required=True, type=Path)
    create.add_argument('--output', required=True, type=Path)
    verify = commands.add_parser('verify')
    verify.add_argument('--backup', required=True, type=Path)
    restore = commands.add_parser('restore')
    restore.add_argument('--backup', required=True, type=Path)
    restore.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = (create_backup(args.data_dir, args.output) if args.command == 'create' else
            verify_backup(args.backup) if args.command == 'verify' else restore_backup(args.backup, args.output))
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f'未完成：{error}\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
