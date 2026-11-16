"""启动本机真实对话；日常使用继承项目预算，隔离测试使用单独限额，启动本身不付费。"""
import argparse
import math
from pathlib import Path
from uuid import uuid4

import uvicorn
from fitness_agent.api import create_app
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.providers import require_config


def make_app(directory, frontend_dir, budget, *, resume=False, coach=False):
    """恢复已有空间并按需启用GymCoach；budget=None继承日常预算，数值仅限隔离测试。"""
    directory, frontend_dir = directory.resolve(), frontend_dir.resolve()
    if not directory.is_relative_to((PROJECT_ROOT/'.cache').resolve()):
        raise ValueError('真实预览须使用 .cache 下的新目录，不能覆盖现有数据')
    if resume:
        if not (directory/'app.sqlite3').is_file():
            raise ValueError('恢复预览需要指定已有数据库目录')
    elif directory.exists():
        raise ValueError('真实预览须使用 .cache 下的新目录，不能覆盖现有数据')
    if not (frontend_dir/'index.html').is_file():
        raise ValueError('请先构建隔离前端')
    settings = Settings()
    require_config(settings, kind='vision')
    if settings.chat_missing_config:
        raise ValueError('对话配置缺失：'+'、'.join(settings.chat_missing_config))
    overrides = {'data_dir': directory, 'access_token': ''}
    if coach:
        overrides.update(chat_coach_backend='gymcoach', chat_review_enabled=False)
    if budget is not None:
        if not math.isfinite(budget) or not 0 < budget <= settings.monthly_budget:
            raise ValueError('预览预算须为正数，且不超过现有月预算')
        overrides.update(monthly_budget=budget, warning_budget=budget*.8)
    settings = settings.model_copy(update=overrides)
    return create_app(settings, run_workers=False, frontend_dir=frontend_dir, require_access_code=False)


def main(argv=None):
    """日常模式不接受测试预算；默认预览仍限额1元，两个入口都不会自动发送请求。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, help='日常默认8777，测试默认8783')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--budget', type=float, help='隔离测试预算；默认1元')
    mode.add_argument('--daily', action='store_true', help='日常对话，使用项目原有月预算与提醒值')
    parser.add_argument('--frontend-dir', type=Path, default=PROJECT_ROOT/'.cache/echomind-ui-20261024/web')
    parser.add_argument('--data-dir', type=Path, help='固定聊天数据目录；已有数据库必须配合--resume')
    parser.add_argument('--resume', action='store_true', help='恢复指定目录的历史、附件与费用账本')
    parser.add_argument('--coach', action='store_true', help='使用GymCoach教练上下文与直接回答，保留真实记录工具')
    args = parser.parse_args(argv)
    args.port = args.port if args.port is not None else 8777 if args.daily else 8783
    if args.resume and args.data_dir is None:
        parser.error('--resume需要同时指定--data-dir')
    if args.daily and args.data_dir is None:
        parser.error('--daily需要指定固定--data-dir，避免日常历史进入临时测试空间')
    directory = args.data_dir or PROJECT_ROOT/'.cache/chat-real-preview'/uuid4().hex
    budget = None if args.daily else args.budget if args.budget is not None else 1
    app = make_app(directory, args.frontend_dir, budget, resume=args.resume, coach=args.coach)
    print(f'Real chat: http://127.0.0.1:{args.port}; isolated_data={directory}; local_debug_no_access_code', flush=True)
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False)


if __name__ == '__main__':
    main()
