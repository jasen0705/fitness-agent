"""运行健康接收器；先检查和私密配置，再由用户显式启动监听。"""
import argparse
import getpass
import json
import os
import secrets
import tempfile
from pathlib import Path

import uvicorn
from fitness_agent.config import Settings
from fitness_agent.daily_sync import CONFIG_FILE, SyncConfig, load_config, public_status
from fitness_agent.daily_sync_server import create_sync_app
from fitness_agent.db import Database


def configure(settings):
    """只在交互式确认后原子写本机配置；不修改.env，不在输出中显示供应商密钥。"""
    path = settings.data_dir / CONFIG_FILE
    print(f'配置位置：{path}\n内容：训记Key、PushPlus Token、健康上传令牌。启用后会调用现有模型并将日报发至PushPlus。')
    print('启动接收器和开机任务为单独操作；本命令不开放网络端口、不修改防火墙。')
    if input('确认配置并启用此链路？输入 yes：').strip() != 'yes':
        return
    existing = load_config(settings)
    data = {
        'enabled': True,
        'xunji_api_key': getpass.getpass('训记个人API Key（不回显，空白保留）：').strip() or existing.xunji_api_key.get_secret_value(),
        'pushplus_token': getpass.getpass('PushPlus Token（不回显，空白保留）：').strip() or existing.pushplus_token.get_secret_value(),
        'health_token': existing.health_token.get_secret_value() or secrets.token_urlsafe(32),
        'debounce_seconds': existing.debounce_seconds, 'history_days': existing.history_days,
    }
    if not data['xunji_api_key'] or not data['pushplus_token']:
        raise SystemExit('缺少训记Key或PushPlus Token，未写配置。')
    SyncConfig.model_validate(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='daily-sync-', suffix='.tmp')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()
    print('已保存。手机上传令牌在此本机文件的 health_token 字段，请仅在iOS App中填写，不要发到聊天。')


def main():
    """接收器可独立绑定和使用TLS，主Agent的8777调试服务无需暴露给手机。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True, help='必须与目标Agent实例的数据目录一致')
    parser.add_argument('--configure', action='store_true')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8788)
    parser.add_argument('--ssl-certfile')
    parser.add_argument('--ssl-keyfile')
    args = parser.parse_args()
    settings = Settings().model_copy(update={'data_dir': args.data_dir.resolve()})
    if args.configure:
        return configure(settings)
    if args.check:
        if not settings.db_path.exists():
            print(json.dumps({'database_exists': False, 'config_exists': (settings.data_dir / CONFIG_FILE).exists()}))
            return
        print(json.dumps(public_status(Database(settings.db_path), settings), ensure_ascii=False, indent=2))
        return
    config = load_config(settings)
    if not config.enabled or not config.health_token.get_secret_value():
        raise SystemExit('尚未配置启用，请先运行 --configure。')
    if args.host not in {'127.0.0.1', 'localhost', '::1'} and not (args.ssl_certfile and args.ssl_keyfile):
        raise SystemExit('非回环监听必须配置TLS证书，或让HTTPS反向代理连接本机接收器。')
    if (settings.data_dir / '.restore-incomplete').exists():
        raise SystemExit('数据目录恢复未完成，不能启动同步。')
    uvicorn.run(create_sync_app(settings), host=args.host, port=args.port, access_log=False,
                ssl_certfile=args.ssl_certfile, ssl_keyfile=args.ssl_keyfile)


if __name__ == '__main__':
    main()
