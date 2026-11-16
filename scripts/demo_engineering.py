"""启动全新合成演示实例；脚本驱动真实运行器，禁止外部模型和个人数据访问。"""
import argparse
import importlib.util
import shutil
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi import BackgroundTasks, HTTPException
from fitness_agent.api import create_app
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.conversation import Message
from fitness_agent.db import Database, now
from fitness_agent.domain import persist_plan
from fitness_agent.evaluation import SCENARIOS
from fitness_agent.providers import ProviderError

DEMO_TOKEN = 'lianji-synthetic-demo-local-20261023'
DEMO_SCENARIOS = ('evidence.follow_up', 'routing.cooperation', 'honesty.missing_weight', 'progression.adjustment', 'honesty.tool_failure', 'review.failure')


def evaluation_module():
    """按已有评测入口导入夹具和脚本 Provider，不复制业务实现。"""
    spec = importlib.util.spec_from_file_location('engineering_evaluation_runner', PROJECT_ROOT/'scripts/evaluate_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_app(directory, frontend_dir):
    """目录必须全新且位于缓存下；身份、数据、检查点、附件和预算全部独立。"""
    directory = directory.resolve()
    if directory.exists() or not directory.is_relative_to((PROJECT_ROOT/'.cache').resolve()):
        raise ValueError('演示必须使用 .cache 下的新目录，不能覆盖已有数据')
    settings = Settings(_env_file=None, data_dir=directory, access_token=DEMO_TOKEN, api_key='', chat_api_key='',
        embedding_api_key='', rerank_api_key='', jev_api_key='', chat_review_enabled=False)
    runner = evaluation_module()
    db = Database(settings.db_path)
    runner.seed(db)
    runner.seed_progression(db)
    with db.transaction() as conn:
        persist_plan(conn, db, db.read(conn, 'plans', 'eval-plan'))
    # 自制占位媒体只验收时间定位；不代表真实训练画面或多模态识别质量。
    media = directory/'synthetic-evidence.mp4'
    shutil.copyfile(PROJECT_ROOT/'evals/demo-media/evidence-timeline.mp4', media)
    db.update('sources', 'eval-source', media_path=str(media), title='合成来源 · 占位媒体仅验收时间定位')
    db.put('chat_turns', 'synthetic-old-run', {'id': 'synthetic-old-run', 'text': '旧记录：未采集运行观测',
        'thread_id': 'demo-saved', 'status': 'completed', 'created_at': now(), 'steps': [],
        'execution_mode': 'synthetic_saved', 'card': {'type': 'answer', 'text': '合成旧记录只保存回答；没有工具、用量和上下文选择数据。'}})
    db.put('chat_threads', 'demo-saved', {'id': 'demo-saved', 'title': '合成旧运行 · 未采集', 'created_at': now(), 'updated_at': now(), 'turn_count': 1})
    app = create_app(settings, run_workers=False, frontend_dir=frontend_dir)
    app.state.execution_mode = 'scripted_offline'
    scenario_map = {scenario.id: scenario for scenario in SCENARIOS if scenario.id in DEMO_SCENARIOS}
    providers = {}
    authorized_requests = set()
    app.state.demo_tasks = [{'id': scenario.id, 'title': scenario.title} for scenario in scenario_map.values()]
    app.state.demo_tasks.append({'id': 'recovery', 'title': '中断后从检查点恢复'})
    send = next(route.endpoint for route in app.routes if getattr(route, 'path', '') == '/api/chat' and 'POST' in route.methods)

    def provider_factory(settings, current_db, body):
        """只有场景规定的原话消耗脚本，任意输入不被伪装成模型理解。"""
        thread = current_db.get('chat_threads', body.thread_id) or {}
        identity = thread.get('demo_scenario')
        prompts = scenario_map[identity].prompts if identity in scenario_map else ('演示中断恢复：读取合成背部方案。',)
        index = thread.get('demo_index', 0)
        if body.request_id not in authorized_requests and (index >= len(prompts) or body.text != prompts[index]):
            provider = runner.ScriptedProvider([runner.answer('当前是离线脚本演示。请使用场景按钮或下一轮按钮；自由任务请在正式实例配置模型后显式执行。')])
        elif identity not in scenario_map and identity != 'recovery':
            provider = runner.ScriptedProvider([runner.answer('当前是离线脚本演示，请先选择一个合成场景。')])
        else:
            authorized_requests.add(body.request_id)
            if body.thread_id not in providers:
                responses = runner.scripted_responses(identity) if identity in scenario_map else [runner.call('get_plan', {'id': 'eval-plan'}),
                    ProviderError('合成可恢复故障'), runner.answer('已从检查点继续，使用中断前读取的来源；未自动采用或开始训练。')]
                providers[body.thread_id] = runner.ScriptedProvider(responses, review=identity == 'review.failure')
            provider = providers[body.thread_id]
            if index < len(prompts) and body.text == prompts[index]:
                current_db.update('chat_threads', body.thread_id, demo_index=index+1)
        provider.close = lambda: None
        return provider
    app.state.chat_provider_factory = provider_factory

    # 主应用的兜底 GET 路由最后注册；演示专用 API 仍经过原鉴权中间件。
    fallback = app.router.routes.pop()

    @app.post('/api/demo/tasks/{identity}')
    def launch(identity: str, tasks: BackgroundTasks):
        """新建独立主题并执行规定的第一轮；不读取或模拟私人运行。"""
        if identity not in scenario_map and identity != 'recovery':
            raise HTTPException(404, '演示场景不存在')
        thread_id = 'demo-'+uuid4().hex
        scenario = scenario_map.get(identity)
        db.put('chat_threads', thread_id, {'id': thread_id, 'title': scenario.title if scenario else '中断恢复演示',
            'created_at': now(), 'updated_at': now(), 'turn_count': 0, 'demo_scenario': identity, 'demo_index': 0})
        text = scenario.prompts[0] if scenario else '演示中断恢复：读取合成背部方案。'
        send(Message(text=text, request_id=uuid4().hex, thread_id=thread_id), tasks)
        return {'thread_id': thread_id}

    @app.post('/api/demo/threads/{thread_id}/next')
    def next_prompt(thread_id: str, tasks: BackgroundTasks):
        """续轮使用同主题和现有候选，仍由真实工具与版本门禁处理。"""
        thread = db.get('chat_threads', thread_id) or {}
        scenario = scenario_map.get(thread.get('demo_scenario'))
        index = thread.get('demo_index', 0)
        if not scenario or index >= len(scenario.prompts):
            raise HTTPException(409, '场景没有后续轮次；可新建场景重新执行')
        return send(Message(text=scenario.prompts[index], request_id=uuid4().hex, thread_id=thread_id), tasks)
    app.router.routes.append(fallback)
    return app


def main():
    """默认8766启动全新实例，前端仅从隔离构建目录读取。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--frontend-dir', type=Path, default=PROJECT_ROOT/'.cache/echomind-ui-20261024/web')
    args = parser.parse_args()
    if not (args.frontend_dir/'index.html').is_file():
        parser.error('请先将前端构建到隔离输出目录')
    directory = PROJECT_ROOT/'.cache/engineering-demo'/uuid4().hex
    app = make_app(directory, args.frontend_dir.resolve())
    print(f'Synthetic demo: http://127.0.0.1:{args.port}; data={directory}; access_token={DEMO_TOKEN}', flush=True)
    uvicorn.run(app, host='127.0.0.1', port=args.port)


if __name__ == '__main__':
    main()
