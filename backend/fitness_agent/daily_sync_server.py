"""独立健康接收器和持久队列消费者；主应用继续仅监听本机。"""
import asyncio
import threading
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from .daily_sync import (
    HealthUpload,
    build_report,
    ingest_health,
    load_config,
    public_status,
    report_data_version,
    report_facts,
    send_report,
    sync_xunji,
    verify_health_token,
)
from .db import BudgetExceeded, Database, now
from .providers import ConfigurationError, ProviderError
from .training_analytics import shanghai_today


def process_day(db, settings, config, day, client, provider=None):
    """补齐最近历史，成功生成的日报可恢复发送；不在失败后丢失正文或强行增加预算。"""
    key = day.isoformat()
    report = db.get('daily_reports', key)
    if report and report['send_status'] in {'sending', 'unknown', 'accepted', 'delivered'}:
        return report
    health = db.get('health_days', key)
    if not health or not health['sleep_summary']['seconds']:
        raise ValueError('排队后睡眠数据已撤回或不可读，等待新的健康快照')
    for offset in range(1, config.history_days + 1):
        target = day - timedelta(days=offset)
        old = db.get('synced_training_days', target.isoformat())
        if old and offset > 2:
            continue
        state = sync_xunji(db, config, target, client)
        if state['status'] != 'synced':
            raise ValueError('训记读取尚未成功，日报等待重试')
    facts = report_facts(db, day)
    if not report or report.get('data_version') != report_data_version(facts):
        report = build_report(db, settings, day, provider, facts=facts)
        db.put('daily_reports', key, report)
    return send_report(db, config, report, client)


def tick(db, settings, client, *, provider=None):
    """短事务领取一个到期任务；进程中断后的生成可重试，发送中断保持结果不明。"""
    config = load_config(settings)
    if not config.enabled:
        db.put('daily_sync_state', 'worker', {'id': 'worker', 'status': 'disabled', 'checked_at': now()})
        return
    if not all(getattr(config, key).get_secret_value() for key in ('health_token', 'xunji_api_key', 'pushplus_token')):
        db.put('daily_sync_state', 'worker', {'id': 'worker', 'status': 'needs_credentials', 'checked_at': now()})
        return
    db.put('daily_sync_state', 'worker', {'id': 'worker', 'status': 'ready', 'checked_at': now()})
    for candidate in sorted(db.list('daily_queue'), key=lambda row: row['id'], reverse=True):
        with db.transaction() as conn:
            job = db.read(conn, 'daily_queue', candidate['id'])
            clock = datetime.now(UTC)
            if job['status'] == 'running' and (clock - datetime.fromisoformat(job['started_at'])).total_seconds() > 1800:
                job['status'] = 'pending'
            if job['status'] != 'pending':
                continue
            ready_at = datetime.fromisoformat(job.get('retry_at') or job['updated_at'])
            if (clock - ready_at).total_seconds() < (0 if job.get('retry_at') else config.debounce_seconds):
                continue
            job.update(status='running', started_at=now(), attempts=job['attempts'] + 1)
            db.write(conn, 'daily_queue', job['id'], job)
        try:
            report = process_day(db, settings, config, date.fromisoformat(job['id']), client, provider)
            job.update(status='done' if report['send_status'] in {'accepted', 'delivered'} else 'needs_attention',
                       send_status=report['send_status'], finished_at=now())
        except (ValueError, httpx.HTTPError, BudgetExceeded, ConfigurationError, ProviderError):
            # 模型和供应商异常可能含请求上下文，公开队列只保存可操作的固定说明。
            job.update(status='pending' if job['attempts'] < 3 else 'failed',
                       error='同步或日报生成失败，请检查训记授权、模型配置、预算和网络',
                       retry_at=(datetime.now(UTC) + timedelta(minutes=10)).isoformat())
        db.put('daily_queue', job['id'], job)
        return
    # 即使当天没有睡眠上传，仍每日读取前一天训练；不会凭此触发日报或微信。
    yesterday = shanghai_today() - timedelta(days=1)
    previous = db.get('xunji_sync', yesterday.isoformat())
    if not previous or (previous['status'] == 'failed' and
                        (datetime.now(UTC) - datetime.fromisoformat(previous['attempted_at'])).total_seconds() >= 21600):
        try:
            sync_xunji(db, config, yesterday, client)
        except ValueError:
            pass


def create_sync_app(settings, *, run_worker=True, client=None, provider=None):
    """仅健康上传与状态两个手机端点；令牌校验、流式体积限制和无跨站权限。"""
    db = Database(settings.db_path, settings.monthly_budget, settings.warning_budget)
    stop = threading.Event()
    transport = client or httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=False)

    def work():
        """单个后台消费者处理持久任务，状态文件出错时保留任务等待修复。"""
        while not stop.is_set():
            try:
                tick(db, settings, transport, provider=provider)
            except (ValueError, OSError):
                db.put('daily_sync_state', 'worker', {'id': 'worker', 'status': 'configuration_error', 'checked_at': now()})
            stop.wait(15)

    @asynccontextmanager
    async def lifespan(app):
        """消费者与接收器共生命周期；只启动一个实例，停止时不遗弃连接池。"""
        task = asyncio.create_task(asyncio.to_thread(work)) if run_worker else None
        yield
        stop.set()
        if task:
            await task
        if client is None:
            transport.close()

    app = FastAPI(title='练记健康接收器', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = db

    @app.middleware('http')
    async def authenticate(request: Request, call_next):
        """手机凭专用令牌上传，不允许网页跨站访问，鉴权失败不解析健康正文。"""
        from fastapi.responses import JSONResponse
        config = load_config(settings)
        supplied = request.headers.get('Authorization', '').removeprefix('Bearer ')
        if request.headers.get('origin') or not verify_health_token(config, supplied):
            return JSONResponse({'detail': '健康接收器令牌无效或请求来源不允许'}, status_code=401)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.post('/health/snapshot')
    async def snapshot(request: Request):
        """接受受限JSON快照，整批校验通过才写数据库和排队任务。"""
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > 2 * 1024 * 1024:
                raise HTTPException(413, '健康快照超过2MB')
        try:
            upload = HealthUpload.model_validate_json(content)
            return ingest_health(db, load_config(settings), upload)
        except (ValidationError, ValueError):
            raise HTTPException(422, '健康快照字段、日期或设备绑定无效；没有保存该批数据') from None

    @app.get('/health/status')
    def status():
        """iOS可查看自己的最近日报与发送回执，不提供主应用数据或密钥。"""
        return public_status(db, settings)

    return app
