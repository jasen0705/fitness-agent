"""合成数据验收同步链路，不访问训记、模型或微信，不写正式个人数据。"""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fitness_agent.agent_tools import READ_TOOLS, AgentTools
from fitness_agent.config import Settings
from fitness_agent.daily_sync import (
    CONFIG_FILE,
    HealthUpload,
    SyncConfig,
    ingest_health,
    normalize_xunji,
    public_status,
    send_report,
    sync_context,
    sync_xunji,
)
from fitness_agent.daily_sync_server import create_sync_app, tick
from fitness_agent.db import Database, now
from fitness_agent.training_analytics import shanghai_today


@pytest.fixture
def context(tmp_path):
    """配置与数据库全部位于pytest临时目录。"""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    config_data = {'enabled': True, 'xunji_api_key': 'synthetic-xunji', 'pushplus_token': 'synthetic-push',
                   'health_token': 'synthetic-health', 'debounce_seconds': 0, 'history_days': 2}
    (tmp_path / CONFIG_FILE).write_text(json.dumps(config_data), encoding='utf-8')
    return settings, Database(settings.db_path), SyncConfig.model_validate(config_data)


def upload_payload(**changes):
    """生成当天结束的跨夜睡眠，重叠阶段和重复设备不会增加总时长。"""
    today = shanghai_today().isoformat()
    end = datetime.now(UTC).replace(microsecond=0)
    start = end - timedelta(hours=8)
    payload = {'schema_version': 'lianji_health_v1', 'device_id': 'synthetic-device', 'observed_at': now(), 'days': [
        {'date': today, 'steps': 6543, 'sleep': [
            {'id': 'sleep1', 'source': 'watch', 'stage': 'asleep', 'start': start.isoformat(), 'end': end.isoformat()},
            {'id': 'sleep2', 'source': 'watch', 'stage': 'core', 'start': (end-timedelta(hours=1)).isoformat(), 'end': end.isoformat()},
            {'id': 'sleep3', 'source': 'phone', 'stage': 'asleep', 'start': start.isoformat(), 'end': end.isoformat()},
        ]}]}
    payload.update(changes)
    return payload


def xunji_payload(day):
    """复合组只有明确完成的子动作计入实际，未知重量单位不得默认为kg。"""
    return {'success': True, 'res': {'trains': [{'datestr': day, 'localid': 'session-1', 'title': '合成训练', 'movements': [
        {'name': '卧推', 'sets': [{'done': True, 'weight': 100, 'unit': 'lb', 'reps': 8},
                              {'done': False, 'weight': 100, 'unit': 'lb', 'reps': 10}]},
        {'name': '复合组', 'sets': [{'done': True, 'items': [
            {'name': '平板支撑', 'set': {'done': True, 'time': 30}},
            {'name': '卷腹', 'set': {'done': False, 'reps': 15}}]}]},
        {'name': '器械划船', 'sets': [{'done': True, 'weight': 50, 'reps': 8}]}
    ]}]}}


def test_health_snapshot_idempotency_overlap_and_old_packet(context):
    """重复上传不重新排队；旧网络包不覆盖新版本。"""
    _, db, config = context
    payload = upload_payload()
    ingest_health(db, config, HealthUpload.model_validate(payload))
    key = shanghai_today().isoformat()
    first = db.get('health_days', key)
    assert first['sleep_summary']['seconds'] == 8 * 3600
    assert len(first['sleep_summary']['by_source_seconds']) == 2
    assert first['weight_kg'] is None
    queue = db.get('daily_queue', key)
    assert ingest_health(db, config, HealthUpload.model_validate(payload))['changed_dates'] == []
    assert db.get('daily_queue', key) == queue
    payload['observed_at'] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    payload['days'][0]['steps'] = 5
    ingest_health(db, config, HealthUpload.model_validate(payload))
    assert db.get('health_days', key) == first


def test_health_batch_validation_and_rollback(context):
    """非法时间、重复编号和跨设备写入不能部分覆盖。"""
    _, db, config = context
    payload = upload_payload()
    payload['days'][0]['sleep'][0]['start'] = payload['days'][0]['sleep'][0]['end']
    with pytest.raises(ValidationError):
        HealthUpload.model_validate(payload)
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    with pytest.raises(ValueError, match='另一台'):
        ingest_health(db, config, HealthUpload.model_validate(upload_payload(device_id='other')))
    assert db.get('health_days', shanghai_today().isoformat())['device_id'] == 'synthetic-device'


def test_xunji_actual_sets_unknown_units_and_remote_revision(context):
    """API按日替换反映组删除；失败保留旧记录，没有向训记写入。"""
    _, db, config = context
    day = shanghai_today() - timedelta(days=1)
    payload = xunji_payload(day.isoformat())
    row = normalize_xunji(day.isoformat(), payload)
    assert len(row['sets']) == 3
    assert row['sets'][0]['weight_kg'] == pytest.approx(45.359237)
    assert row['sets'][1]['duration_seconds'] == 30 and row['sets'][1]['reps'] is None
    assert row['sets'][2]['weight_kg'] is None
    requests = []

    def transport(request):
        """断言读取协议与自有合成令牌，不返回任何真实账号数据。"""
        requests.append(request)
        assert request.url.path == '/api_trains_for_llm_v2'
        assert request.headers['Authorization'] == 'Bearer synthetic-xunji'
        assert json.loads(request.content)['include_full_data'] is True
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        sync_xunji(db, config, day, client)
        sync_xunji(db, config, day, client)
        assert len(requests) == 1
        db.update('xunji_sync', day.isoformat(), attempted_at=(datetime.now(UTC) - timedelta(minutes=2)).isoformat())
        payload['res']['trains'] = []
        sync_xunji(db, config, day, client)
    assert db.get('synced_training_days', day.isoformat())['sets'] == []


def test_xunji_failure_does_not_clear_saved_day(context):
    """鉴权失败不能变成无训练的成功日。"""
    _, db, config = context
    day = shanghai_today() - timedelta(days=1)
    db.put('synced_training_days', day.isoformat(), {'id': day.isoformat(), 'keep': True})
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403))) as client, pytest.raises(ValueError):
        sync_xunji(db, config, day, client)
    assert db.get('synced_training_days', day.isoformat())['keep']
    assert db.get('xunji_sync', day.isoformat())['status'] == 'failed'


class FakeProvider:
    """验证日报确实消费健康及训记历史，不将固定文本当作真实模型验收。"""
    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools, request_key, **kwargs):
        """只允许摘要调用，无领域写工具，读取真实传入的合成证据。"""
        self.calls += 1
        assert tools == [] and request_key.startswith('daily-report:')
        facts = json.loads(messages[-1]['content'])
        assert facts['synced']['health'][0]['steps'] == 6543
        assert facts['synced']['completed_sets'] == 6
        assert len(facts['synced']['training']) == 2
        return {'content': '【合成模型验收】睡眠8小时；昨日卧推100lb×8，结合前日记录建议保持动作质量。'}


def test_sleep_to_worker_report_push_and_restart_dedup(context):
    """走完整合成链路，首次受理后，重启及睡眠补传均不重复发送。"""
    settings, db, config = context
    provider, sends = FakeProvider(), []

    def transport(request):
        """训记与推送均使用内存HTTP假服务。"""
        if 'xunjiapp' in request.url.host:
            return httpx.Response(200, json=xunji_payload(json.loads(request.content)['datestr']))
        body = json.loads(request.content)
        assert body['channel'] == 'wechat' and 'topic' not in body and 'to' not in body
        sends.append(body)
        return httpx.Response(200, json={'code': 200, 'data': 'synthetic-receipt'})

    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        tick(db, settings, client, provider=provider)
        tick(db, settings, client, provider=provider)
        changed = upload_payload()
        changed['days'][0]['sleep'][0]['start'] = (datetime.now(UTC) - timedelta(hours=9)).isoformat()
        ingest_health(db, config, HealthUpload.model_validate(changed))
        tick(db, settings, client, provider=provider)
    assert provider.calls == 1 and len(sends) == 1
    report = db.get('daily_reports', shanghai_today().isoformat())
    assert report['send_status'] == 'accepted' and report['receipt'] == 'synthetic-receipt'
    assert db.get('daily_queue', report['id'])['status'] == 'done'
    public = json.dumps(public_status(db, settings))
    assert all(secret not in public for secret in ['synthetic-xunji', 'synthetic-push', 'synthetic-health'])
    assert db.list('sets') == [] and db.list('sessions') == [] and db.list('external_sets') == []


def test_ambiguous_push_does_not_blindly_retry(context):
    """服务已收到而客户端超时时保留unknown，不自动重复泄露/推送摘要。"""
    _, db, config = context
    report = {'id': shanghai_today().isoformat(), 'date': shanghai_today().isoformat(), 'text': '合成摘要', 'send_status': 'not_sent'}
    calls = []

    def transport(request):
        """模拟请求发出后的网络中断。"""
        calls.append(request)
        raise httpx.ReadTimeout('synthetic')

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert send_report(db, config, report, client)['send_status'] == 'unknown'
        assert send_report(db, config, report, client)['send_status'] == 'unknown'
    assert len(calls) == 1


def test_receiver_auth_and_transactional_upload(context):
    """独立接收器不开放主Agent访问，认证前拒绝正文，公开响应不泄露输入。"""
    settings, _, _ = context
    app = create_sync_app(settings, run_worker=False)
    with TestClient(app) as client:
        assert client.post('/health/snapshot', json=upload_payload()).status_code == 401
        headers = {'Authorization': 'Bearer synthetic-health'}
        assert client.get('/api/profile', headers=headers).status_code == 404
        assert client.post('/health/snapshot', headers=headers, json=upload_payload()).status_code == 200
        bad = upload_payload(device_id='other')
        response = client.post('/health/snapshot', headers=headers, json=bad)
        assert response.status_code == 422 and 'other' not in response.text
        assert client.get('/health/status', headers={**headers, 'Origin': 'https://other.example'}).status_code == 401
        oversized = client.post('/health/snapshot', headers=headers, content=b' ' * (2 * 1024 * 1024 + 1))
        assert oversized.status_code == 413


def test_agent_reads_synced_records_without_network(context):
    """主/历史/身体角色均可只读同步数据，工具不能上传、生成或发送。"""
    settings, db, config = context
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    body = SimpleNamespace(session_id=None, thread_id='synthetic', request_id='test')
    tools = AgentTools(db, body, ['昨晚睡得怎么样'], settings)
    assert 'get_synced_health_training' in READ_TOOLS
    result = tools.invoke('get_synced_health_training', {}, 'synthetic-call')
    assert result['health'][0]['sleep_summary']['seconds'] == 28800
    assert db.list('daily_reports') == []
    assert sync_context(db, {})['health'][0]['weight_kg'] is None


def test_disabled_worker_never_calls_external_services(context):
    """未完成配置时不使用现有模型密钥触发付费调用。"""
    settings, db, _ = context
    (settings.data_dir / CONFIG_FILE).write_text('{}', encoding='utf-8')
    ingest_health(db, SyncConfig(), HealthUpload.model_validate(upload_payload()))
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('不能联网'))) as client:
        tick(db, settings, client, provider=FakeProvider())
    assert db.get('daily_sync_state', 'worker')['status'] == 'disabled'
    assert db.list('daily_reports') == []


def test_debounce_and_explicit_retry_boundaries(context):
    """分批睡眠先等待稳定，已知失败可显式恢复，未知发送仍不重发。"""
    from fastapi import FastAPI

    from fitness_agent.daily_sync import register_daily_sync
    settings, db, config = context
    (settings.data_dir / CONFIG_FILE).write_text(json.dumps({
        'enabled': True, 'health_token': 'h', 'xunji_api_key': 'x', 'pushplus_token': 'p', 'debounce_seconds': 300,
        'history_days': 1}), encoding='utf-8')
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    key = shanghai_today().isoformat()
    # 避免独立的每日训记读取影响本测试对排队时间的断言。
    yesterday = (shanghai_today() - timedelta(days=1)).isoformat()
    db.put('xunji_sync', yesterday, {'id': yesterday, 'status': 'synced', 'attempted_at': now()})
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('稳定等待时不应处理日报'))) as client:
        tick(db, settings, client)
    assert db.get('daily_queue', key)['status'] == 'pending'
    db.update('daily_queue', key, status='failed', attempts=3)
    app = FastAPI()
    register_daily_sync(app, db, settings)
    with TestClient(app) as client:
        assert client.post(f'/api/daily-sync/{key}/retry').status_code == 200
        db.put('daily_reports', key, {'id': key, 'send_status': 'unknown'})
        db.update('daily_queue', key, status='needs_attention')
        assert client.post(f'/api/daily-sync/{key}/retry').status_code == 409
    assert db.get('daily_reports', key)['send_status'] == 'unknown'


def test_model_budget_failure_never_sends_or_leaks_error(context):
    """预算阻断保留待重试任务，不写假日报、不发送，也不公开异常中的私密上下文。"""
    from fitness_agent.db import BudgetExceeded
    settings, db, config = context
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))

    class BudgetFailure:
        """模拟现有模型费用账本拒绝，不发任何真实请求。"""
        def complete(self, *args, **kwargs):
            """异常文本故意包含合成秘密以检查公开投影。"""
            raise BudgetExceeded('synthetic-private-secret')

    def transport(request):
        """只允许读取训记，微信请求将使测试失败。"""
        assert request.url.host == 'trains.xunjiapp.cn'
        return httpx.Response(200, json=xunji_payload(json.loads(request.content)['datestr']))

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        tick(db, settings, client, provider=BudgetFailure())
    job = db.get('daily_queue', shanghai_today().isoformat())
    assert job['status'] == 'pending' and job['attempts'] == 1 and job['retry_at']
    assert db.list('daily_reports') == []
    assert 'synthetic-private-secret' not in json.dumps(public_status(db, settings))


def test_identical_new_snapshot_advances_watermark(context):
    """较新的相同快照仍推进水位，夹在中间的迟到旧包不能覆盖事实。"""
    from copy import deepcopy
    _, db, config = context
    payload = upload_payload()
    clock = datetime.now(UTC)
    payload['observed_at'] = (clock - timedelta(minutes=3)).isoformat()
    ingest_health(db, config, HealthUpload.model_validate(payload))
    newer = deepcopy(payload)
    newer['observed_at'] = (clock - timedelta(minutes=1)).isoformat()
    assert ingest_health(db, config, HealthUpload.model_validate(newer))['changed_dates'] == []
    stale = deepcopy(payload)
    stale['observed_at'] = (clock - timedelta(minutes=2)).isoformat()
    stale['days'][0]['steps'] = 1
    ingest_health(db, config, HealthUpload.model_validate(stale))
    saved = db.get('health_days', shanghai_today().isoformat())
    assert saved['steps'] == 6543
    assert datetime.fromisoformat(saved['observed_at']) == datetime.fromisoformat(newer['observed_at'])


def test_offline_backfill_only_queues_latest_sleep_day(context):
    """跨天恢复后为最近睡眠补日报，首次导入多天历史不会连推七份。"""
    from copy import deepcopy
    _, db, config = context
    payload = upload_payload()
    today = payload['days'][0]
    history = []
    for offset in (2, 1):
        row = deepcopy(today)
        row['date'] = (shanghai_today() - timedelta(days=offset)).isoformat()
        for sample in row['sleep']:
            for key in ('start', 'end'):
                sample[key] = (datetime.fromisoformat(sample[key]) - timedelta(days=offset)).isoformat()
        history.append(row)
    payload['days'] = [*history, {'date': shanghai_today().isoformat(), 'sleep': []}]
    ingest_health(db, config, HealthUpload.model_validate(payload))
    assert [job['id'] for job in db.list('daily_queue')] == [history[-1]['date']]
    # 补传旧日修订不应抢占已有较新睡眠的日报。
    db.update('daily_queue', history[-1]['date'], status='done')
    correction = deepcopy(payload)
    correction['days'] = [deepcopy(history[0])]
    correction['days'][0]['sleep'][0]['start'] = (
        datetime.fromisoformat(correction['days'][0]['sleep'][0]['start']) - timedelta(minutes=10)).isoformat()
    ingest_health(db, config, HealthUpload.model_validate(correction))
    assert len(db.list('daily_queue')) == 1


def test_report_reads_recent_remote_training_before_generation(context):
    """睡眠刷新时重新读取已超过训记90秒限制的昨日缓存，避免漏掉后补训练。"""
    from fitness_agent.daily_sync_server import process_day
    settings, db, config = context
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    yesterday = shanghai_today() - timedelta(days=1)
    payload = xunji_payload(yesterday.isoformat())
    payload['res']['trains'][0]['movements'][0]['sets'][0]['weight'] = 999
    cached = normalize_xunji(yesterday.isoformat(), payload)
    cached['synced_at'] = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    db.put('synced_training_days', yesterday.isoformat(), cached)
    reads = []

    def transport(request):
        """远端已修订为100lb，日报必须以本次重读的版本为准。"""
        if request.url.host == 'trains.xunjiapp.cn':
            day = json.loads(request.content)['datestr']
            reads.append(day)
            return httpx.Response(200, json=xunji_payload(day))
        return httpx.Response(200, json={'code': 200, 'data': 'synthetic-receipt'})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        process_day(db, settings, config, shanghai_today(), client, FakeProvider())
    assert yesterday.isoformat() in reads
    assert db.get('synced_training_days', yesterday.isoformat())['sets'][0]['weight'] == 100


def test_rejected_report_reuses_same_data_but_regenerates_remote_revision(context):
    """重发已知失败时仅数据修订触发新模型调用，相同内容重读不重复付费生成。"""
    from fitness_agent.daily_sync_server import process_day
    settings, db, config = context
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    provider = FakeProvider()
    weight = 100
    yesterday = (shanghai_today() - timedelta(days=1)).isoformat()

    def transport(request):
        """只改变远端昨日组的重量，健康快照保持不变。"""
        if request.url.host == 'trains.xunjiapp.cn':
            day = json.loads(request.content)['datestr']
            payload = xunji_payload(day)
            if day == yesterday:
                payload['res']['trains'][0]['movements'][0]['sets'][0]['weight'] = weight
            return httpx.Response(200, json=payload)
        return httpx.Response(200, json={'code': 903})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert process_day(db, settings, config, shanghai_today(), client, provider)['send_status'] == 'rejected'
        for revision in (100, 110):
            weight = revision
            for state in db.list('xunji_sync'):
                db.update('xunji_sync', state['id'], attempted_at=(datetime.now(UTC) - timedelta(minutes=2)).isoformat())
            process_day(db, settings, config, shanghai_today(), client, provider)
            assert provider.calls == (1 if revision == 100 else 2)
    saved = db.get('daily_reports', shanghai_today().isoformat())
    training = next(row for row in saved['evidence']['synced']['training'] if row['date'] == yesterday)
    assert training['sets'][0]['weight'] == 110


def test_receiver_lifespan_recovers_persisted_job(context):
    """真实启动接收器消费者，从持久队列恢复，HTTP只读状态可看到受理结果。"""
    import time
    from threading import Event
    settings, db, config = context
    ingest_health(db, config, HealthUpload.model_validate(upload_payload()))
    provider = FakeProvider()

    def transport(request):
        """后台线程只连接合成边界，不访问公网。"""
        if request.url.host == 'trains.xunjiapp.cn':
            return httpx.Response(200, json=xunji_payload(json.loads(request.content)['datestr']))
        return httpx.Response(200, json={'code': 200, 'data': 'background-synthetic-receipt'})

    with httpx.Client(transport=httpx.MockTransport(transport)) as external:
        app = create_sync_app(settings, client=external, provider=provider)
        with TestClient(app) as client:
            deadline, wait = time.monotonic() + 5, Event()
            while time.monotonic() < deadline:
                status = client.get('/health/status', headers={'Authorization': 'Bearer synthetic-health'}).json()
                if status['reports'] and status['reports'][0]['send_status'] == 'accepted':
                    break
                wait.wait(.02)
            else:
                pytest.fail('接收器后台消费者没有从持久任务恢复')
            assert status['reports'][0]['receipt'] == 'background-synthetic-receipt'
            assert status['worker']['status'] == 'ready'
    assert provider.calls == 1


def test_removed_sleep_after_queue_does_not_generate_or_send(context):
    """稳定等待期间睡眠变为未知，不能继续沿用排队时的旧睡眠生成微信。"""
    from fitness_agent.daily_sync_server import process_day
    settings, db, config = context
    payload = upload_payload()
    ingest_health(db, config, HealthUpload.model_validate(payload))
    payload['observed_at'] = now()
    payload['days'][0]['sleep'] = []
    ingest_health(db, config, HealthUpload.model_validate(payload))
    with (httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('睡眠不可用时不能调用外部服务'))) as client,
          pytest.raises(ValueError, match='睡眠数据')):
        process_day(db, settings, config, shanghai_today(), client, FakeProvider())
    assert db.list('daily_reports') == []
