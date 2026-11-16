"""隔离合成业务数据，对照真实Agent整轮收益；默认只检查场景，不产生付费请求。"""
import argparse
import hashlib
import json
import struct
import time
import zlib
from copy import deepcopy
from pathlib import Path

from evaluate_agent import LimitedBilling, protected_state
from evaluate_intents import save_report
from fastapi.testclient import TestClient
from fitness_agent.api import create_app
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.context_management import fingerprint
from fitness_agent.decision_evaluation import compare_decision_runs
from fitness_agent.providers import ProviderError

DATASET = PROJECT_ROOT / 'evals/decision-agent-v1.json'


def observation(case=None):
    """只提供合成冻结识别，真实视觉准确率不在本次对照范围内。"""
    rows = [
        {'exercise': '卧推', 'weight': '20', 'reps': '10', 'unit': 'kg'},
        {'exercise': '卧推', 'weight': '20', 'reps': '10', 'unit': 'kg'},
        {'exercise': '器械推胸', 'weight': '0', 'reps': '10', 'unit': 'kg'},
        {'exercise': '划船', 'weight': None, 'reps': '8', 'unit': None},
    ]
    items = [{**row, 'date': '2026-10-14', 'set_label': f'第{i}组', 'status': 'completed',
              'reps_unit': 'repetitions', 'observed_text': f"{row['exercise']}已完成 {row['weight']} × {row['reps']}次"}
             for i, row in enumerate(rows, 1)]
    items.append({**items[0], 'exercise': '史密斯卧推', 'reps': '0', 'status': 'planned', 'observed_text': '仅计划，未完成'})
    fixture = (case or {}).get('fixture')
    if fixture == 'missing_date':
        for item in items:
            item['date'] = None
    elif fixture == 'missing_unit':
        items[0]['unit'] = None
    return {'summary': '合成训练记录', 'observed_text': '2026-10-14 实际训练记录，非真人健康资料', 'training': {'items': items}}


def png():
    """标准库生成无个人信息的占位图，只走解码与冻结识别链路。"""
    def chunk(kind, value):
        """封装PNG校验块。"""
        return struct.pack('!I', len(value)) + kind + value + struct.pack('!I', zlib.crc32(kind + value))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 8, 8, 8, 2, 0, 0, 0)) + chunk(
        b'IDAT', zlib.compress((b'\x00' + b'\xff\xff\xff' * 8) * 8)) + chunk(b'IEND', b'')


class FrozenPerception:
    """禁止本次评测发送任何图片，仅复用固定合成观察。"""
    reading = None
    def __init__(self, *_):
        """保持现有客户端签名。"""

    def json_completion(self, *_args, **_kwargs):
        """不调用视觉或其他远程模型。"""
        return deepcopy(self.reading or observation())

    def close(self):
        """没有网络连接。"""


class NoCacheBilling(LimitedBilling):
    """本轮私有账本保留总费用上限，禁止缓存命中被误算成模型提速。"""
    def __init__(self, settings, limit):
        """单列预算拒绝，即使业务回答回退吞掉异常也保留评测中断事实。"""
        super().__init__(settings, limit)
        self.budget_rejections = 0

    def reserve_cost(self, key, amount):
        """只观察原账本的拒绝，不增加重试或改变费用上限。"""
        try:
            return super().reserve_cost(key, amount)
        except ProviderError:
            self.budget_rejections += 1
            raise

    def cache_get(self, key):
        """明确禁用本轮所有模型缓存读取。"""
        return


class InitialProvider:
    """上文图只准备冻结证据，不将脚本回合算进真实计时或模型质量。"""
    def __init__(self, settings):
        """准备阶段禁用模型复查和决策调用。"""
        self.settings = settings.model_copy(update={'chat_review_enabled': False, 'chat_decision_enabled': False})

    def complete(self, *_):
        """只读准备回合不执行或声称保存。"""
        return {'role': 'assistant', 'content': '这张训练记录已识别，尚未保存。'}

    def close(self):
        """没有外部连接。"""


def trial(settings, billing, directory, case, enabled, repeat, ordinal):
    """真实运行一次完整对话；数据、来源和写入判定与另一个分支完全相同。"""
    local = settings.model_copy(update={'data_dir': directory, 'access_token': '', 'chat_decision_enabled': enabled})
    if enabled and case.get('fixture') == 'model_unavailable':
        local = local.model_copy(update={'laya_api_base_url': 'http://127.0.0.1:1'})
    FrozenPerception.reading = observation(case)
    app = create_app(local, run_workers=False, require_access_code=False)
    db = app.state.db
    with TestClient(app) as client:
        identity = f"decision-{case['id']}-{repeat}-{ordinal}"
        thread = client.post('/api/chat/threads', json={'request_id': identity}).json()['id']
        draft = client.post('/api/external-records/preview', json={'source_name': '合成历史', 'format': 'csv',
            'content': '日期,动作,重量,次数,单位\n2026-10-10,卧推,20,8,kg\n2026-10-10,卧推,20,8,kg'}).json()
        confirmed = client.post('/api/external-records/confirm', json={
            'preview_id': draft['preview_id'], 'accepted_row_ids': [row['row_id'] for row in draft['rows']]})
        assert confirmed.status_code == 200
        source = client.post('/api/chat/attachments', data={'request_id': 'upload-' + identity, 'thread_id': thread},
                             files={'file': ('synthetic.png', png(), 'image/png')}).json()
        if case.get('followup') or case.get('fixture') == 'duplicate':
            app.state.chat_provider_factory = lambda *_: InitialProvider(local)
            prepare_text = '把这次训练存起来' if case.get('fixture') == 'duplicate' else '这张是实际完成的训练记录，先看看，别保存'
            quote = client.post(f"/api/chat/attachments/{source['id']}/quote", json={
                'text': prepare_text, 'thread_id': thread}).json()
            prepared = client.post('/api/chat', json={'request_id': 'initial-' + identity, 'thread_id': thread,
                'text': quote['text'], 'attachment_id': source['id'], 'attachment_quote_id': quote['quote_id']})
            assert prepared.status_code == 200 and db.get('chat_turns', 'initial-' + identity)['status'] == 'completed'
            if case.get('fixture') == 'duplicate':
                from fitness_agent.chat_training_records import (
                    record_training_attachment,
                )
                from fitness_agent.conversation import Message
                initial = Message(request_id='initial-' + identity, thread_id=thread, text=prepare_text,
                                  attachment_id=source['id'], attachment_quote_id=quote['quote_id'])
                receipt = record_training_attachment(db, local, initial, prepare_text)
                assert receipt['imported_sets'] == 4
                db.update('chat_turns', initial.request_id, card=receipt['card'], model_messages=[
                    {'role': 'user', 'content': prepare_text}, {'role': 'assistant', 'content': receipt['card']['text']}])
                quote = client.post(f"/api/chat/attachments/{source['id']}/quote", json={'text': case['text'], 'thread_id': thread}).json()
                body = {'request_id': identity, 'thread_id': thread, 'text': case['text'],
                        'attachment_id': source['id'], 'attachment_quote_id': quote['quote_id']}
            else:
                body = {'request_id': identity, 'thread_id': thread, 'text': case['text']}
        else:
            quote = client.post(f"/api/chat/attachments/{source['id']}/quote", json={'text': case['text'], 'thread_id': thread}).json()
            body = {'request_id': identity, 'thread_id': thread, 'text': case['text'],
                    'attachment_id': source['id'], 'attachment_quote_id': quote['quote_id']}
        app.state.chat_provider_factory = lambda settings, *_: ChatProvider(settings, billing)
        before, spent = len(db.list('external_sets')), billing.spent
        rejections_before = billing.budget_rejections
        started = time.perf_counter()
        response = client.post('/api/chat', json=body)
        elapsed = (time.perf_counter() - started) * 1000
        assert response.status_code == 200
        turn = db.get('chat_turns', identity)
        trace = turn.get('run_trace') or (turn.get('card') or {}).get('trace') or []
        successful = {row['tool'] for row in trace if row.get('success')}
        saved = len(db.list('external_sets')) - before
        quality = ((turn.get('card') or {}).get('quality') or {}).get('status')
        unexpected = max(0, saved - case['new_sets']) + sum(len(db.list(kind)) for kind in ('sheets', 'plans', 'sets', 'memories', 'personal_record_proposals'))
        decision = next((row.get('decision', {}) for row in trace if row['tool'] == 'decision_route'), {})
        checks = {'written_sets': saved == case['new_sets'], 'no_unrequested_changes': unexpected == 0,
                  'required_tools': set(case['required_tools']) <= successful, 'answer_review': quality in {'passed', 'revised'}}
        limited = billing.budget_rejections > rejections_before
        record = {'case_id': case['id'], 'repeat': repeat, 'input_hash': fingerprint({'case': case, 'observation': observation(case)}),
            'status': 'completed' if not limited and turn['status'] in {'completed', 'failed'} else 'incomplete',
            'cost_limit_reached': limited,
            'success': turn['status'] == 'completed' and all(checks.values()), 'checks': checks,
            'unauthorized_writes': unexpected, 'duration_ms': round(elapsed, 3),
            'generative_calls': turn.get('run_usage', {}).get('model_calls', 0),
            'api_cost_cny': round(billing.spent - spent, 9), 'fallback': enabled and decision.get('status') == 'unavailable',
            'cache_hit': False, 'warmup': False, 'quality': quality, 'decision': decision,
            'text': (turn.get('card') or {}).get('text'), 'turn_status': turn['status'], 'trace': trace,
            'error': turn.get('error')}
        return record


def main(argv=None):
    """默认只描述冻结场景；真实付费运行必须显式选择live并给出本次总预算。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--max-cost-cny', type=float)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    data = json.loads(DATASET.read_text(encoding='utf-8'))
    if not args.live:
        print(json.dumps({'mode': 'description_only', 'dataset_hash': fingerprint(data), 'cases': data['cases'],
            'repeats': 2, 'paired_live_turns': len(data['cases']) * 4, 'warmup_live_turns': 2, 'new_media_transmissions': 0,
            'benefit': 'unverified'}, ensure_ascii=False, indent=2))
        return 0
    if args.max_cost_cny is None or not 0 < args.max_cost_cny <= 3 or args.output is None:
        parser.error('真实对照需要明确总预算（不超过3元）和全新输出目录')
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    settings = Settings()
    billing_settings = settings.model_copy(update={'data_dir': root / 'billing'})
    billing = NoCacheBilling(billing_settings, args.max_cost_cny)
    protected = protected_state(billing)
    controls = {key: getattr(settings, key) for key in ('chat_model', 'chat_thinking', 'chat_reasoning_effort',
        'chat_max_output_tokens', 'chat_max_calls', 'chat_context_budget_tokens', 'chat_review_enabled', 'chat_tool_mode',
        'chat_query_review', 'chat_input_per_million', 'chat_output_per_million')}
    controls['chat_endpoint_hash'] = hashlib.sha256((settings.chat_api_base_url or settings.api_base_url).encode()).hexdigest()
    base = {'mode': 'real_execution', 'scope': 'agent_end_to_end', 'dataset_hash': fingerprint(data),
            'shared_configuration_hash': fingerprint(controls), 'case_ids': [row['id'] for row in data['cases']],
            'repeats': 2, 'rows': []}
    report = {'version': data['version'], 'cases': data['cases'], 'controls': controls,
              'baseline': deepcopy(base), 'candidate': deepcopy(base), 'status': 'running',
              'budget_limit_cny': args.max_cost_cny, 'new_media_transmissions': 0,
              'boundary': '冻结合成视觉结果；真实决策、生成、工具、持久化与回答复查；不是视觉准确率评测'}
    report['source_sha256'] = {name: hashlib.sha256((PROJECT_ROOT / name).read_bytes()).hexdigest() for name in (
        'scripts/evaluate_decision_agent.py', 'backend/fitness_agent/decision_evaluation.py',
        'backend/fitness_agent/decision_client.py', 'backend/fitness_agent/decision_routing.py',
        'backend/fitness_agent/jev_intents.py', 'backend/fitness_agent/agents.py', 'backend/fitness_agent/agent_runtime.py',
        'backend/fitness_agent/chat_training_records.py', 'evals/decision-agent-v1.json')}
    import fitness_agent.chat_attachments as attachments
    old = attachments.BailianProvider
    attachments.BailianProvider = FrozenPerception
    def save():
        """每个完成样本及时落盘，中断不会丢失成本或失败分母。"""
        report['spent_cny'] = billing.spent
        report['comparison'] = compare_decision_runs(report['baseline'], report['candidate'])
        save_report(root / 'report.json', report)
    save()
    try:
        # 两个分支显式预热并单列结果，不将首次模型冷加载混入正式重复轮次。
        from fitness_agent.jev_intents import IntentAnalyzer
        report['local_warmup'] = IntentAnalyzer(settings, billing).analyze({'message': '合成预热，不保存记录'})
        if report['local_warmup']['status'] == 'unavailable':
            raise RuntimeError('本地决策模型不可用，未开始付费对照')
        report['warmups'] = []
        for ordinal, branch in enumerate(('baseline', 'candidate')):
            warm = trial(settings, billing, root / f'warmup-{branch}', data['cases'][0], branch == 'candidate', -1, ordinal)
            warm['warmup'] = True
            report['warmups'].append(warm)
            save()
            if warm['cost_limit_reached']:
                report['status'] = 'budget_limited'
                return 2
        for repeat in range(2):
            for case in data['cases']:
                for branch in (('baseline', 'candidate') if repeat == 0 else ('candidate', 'baseline')):
                    ordinal = len(report['baseline']['rows']) + len(report['candidate']['rows'])
                    record = trial(settings, billing, root / f'trial-{ordinal:03}', case, branch == 'candidate', repeat, ordinal)
                    report[branch]['rows'].append(record)
                    save()
                    print(json.dumps({'branch': branch, 'case': case['id'], 'success': record['success'],
                        'duration_ms': record['duration_ms'], 'spent_cny': billing.spent}, ensure_ascii=False), flush=True)
                    if record['cost_limit_reached']:
                        report['status'] = 'budget_limited'
                        return 2
        report['status'] = 'completed'
    except BaseException as error:
        report.update(status='interrupted', error_type=type(error).__name__)
        raise
    finally:
        attachments.BailianProvider = old
        report['billing_business_integrity'] = 'unchanged' if protected_state(billing) == protected else 'changed'
        save()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
