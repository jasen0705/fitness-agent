"""工程工作台的公开契约：复用业务存储，只投影可解释的事件、定位和离线报告。"""
import json
import math
import os
import re
import subprocess
import sys
import threading
from datetime import date
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, Field, ValidationError

from .config import PROJECT_ROOT
from .db import now
from .domain import require
from .models import StrictModel
from .retrieval import EvidenceQuery

ROLES = {'coordinator', 'knowledge', 'history', 'training', 'nutrition', 'body', 'reviewer'}
INTERNAL = {'trace', 'execution_trace', 'context_manifest', 'model_messages', 'messages', 'reasoning_content', 'agent_usage', 'shown_meal_ids'}
ARGUMENT_FIELDS = {'id', 'revision', 'query', 'start_date', 'end_date', 'collections', 'limit', 'operation', 'agent',
                   'name', 'exercise', 'variant', 'equipment', 'body_part', 'scope', 'source_id', 'source_version',
                   'include_body_status', 'weight_kg', 'reps', 'sets', 'tools', 'names', 'session_id', 'sheet_id', 'target', 'turn_id'}
OFFLINE_SCENARIOS = ('evidence.follow_up', 'honesty.missing_weight', 'execution.confirmation', 'review.failure', 'context.long_history')
EVALUATION_LOCK = threading.Lock()


def bounded(value, *, depth=0):
    """公开摘要限制深度、集合和文本长度；从不以此替代字段白名单。"""
    if depth > 10:
        return '内容已折叠'
    if isinstance(value, str):
        return re.sub(r'(?i)(?:sk-[\w-]{8,}|bearer\s+[\w.-]{8,})', '[已隐藏凭据]', value[:2000])
    if isinstance(value, dict):
        return {str(key)[:80]: bounded(child, depth=depth+1) for key, child in list(value.items())[:40]}
    if isinstance(value, list):
        return [bounded(child, depth=depth+1) for child in value[:60]]
    if type(value) is float and not math.isfinite(value):
        return None
    return value if value is None or type(value) in {int, float, bool} else None


def public_card(card):
    """业务卡保留原契约，内部运行状态递归剥离；不改持久化原件。"""
    if isinstance(card, list):
        return [public_card(child) for child in card]
    if isinstance(card, dict):
        return {key: public_card(child) for key, child in card.items() if key not in INTERNAL}
    return card


def public_attempts(turn):
    """历史、流式和详情复用已校验观测；最终卡片比落盘故障前的旧记录优先。"""
    from .model_observations import ModelAttempt

    manifest = (turn.get('card') or {}).get('context_manifest') or turn.get('run_context') or {}
    source = manifest if manifest.get('model_attempts_version') == 1 else turn
    if source.get('model_attempts_version') != 1:
        return {}
    rows = source.get('model_attempts')
    complete = source.get('model_attempts_complete')
    parsed = None
    if isinstance(rows, list):
        try:
            parsed = [ModelAttempt.model_validate(row).model_dump() for row in rows[:100]]
            if any(not math.isfinite(row['duration_ms']) for row in parsed):
                raise ValueError('无效耗时')
            if len(rows) > 100:
                complete = False
        except ValueError:
            parsed, complete = None, False
    return {'model_attempts': parsed, 'model_attempts_complete': complete, 'model_attempts_version': 1}


def redact_credentials(value, secrets):
    """只清理公开值中的已配置凭据，不改变 JSON 字段名称。"""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, '[已隐藏凭据]')
        return value
    if isinstance(value, list):
        return [redact_credentials(child, secrets) for child in value]
    if isinstance(value, dict):
        return {key: redact_credentials(child, secrets) for key, child in value.items()}
    return value


def public_event(row, ordinal, result=None):
    """仅公开工具元数据和少量业务参数，绝不读取内部模型消息或隐藏推理。"""
    from .agent_tools import CATALOG

    tool = row.get('tool', '')
    known = tool in CATALOG or tool in {'delegate', 'delegate_result', 'load_tools', 'context_finalize',
        'context_budget', 'budget_finalize', 'progression_guard', 'response_contract', 'review', 'read_chat_attachment', 'decision_route'}
    arguments = {}
    for key, value in (row.get('args') or {}).items():
        if key not in ARGUMENT_FIELDS:
            continue
        if value is None or type(value) in {str, int, float, bool}:
            arguments[key] = value[:240] if isinstance(value, str) else value
        elif isinstance(value, list) and all(type(child) in {str, int, float, bool} for child in value):
            arguments[key] = [child[:80] if isinstance(child, str) else child for child in value[:10]]
    return bounded({'ordinal': ordinal, 'agent': row.get('agent') if row.get('agent') in ROLES else '未采集',
        'tool': tool if known else '未识别工具', 'success': row.get('success') if type(row.get('success')) is bool else None,
        'summary': '读取附件识别资料 · 待核对' if tool == 'read_chat_attachment' else
            CATALOG[tool][1].split('；')[0] if tool in CATALOG else tool if known else '未采集',
        'arguments': arguments,
        'duration_ms': row.get('latency_ms'), 'error': row.get('error'), 'reason': row.get('reason'),
        'route': row.get('route') if row.get('route') in ROLES else None, 'verdict': row.get('verdict'), 'result': result,
        'decision': {key: row['decision'].get(key) for key in ('provider', 'model', 'status', 'cache_hit', 'preloaded_tools')}
            if tool == 'decision_route' and isinstance(row.get('decision'), dict) else None})


def tool_result_summaries(facts):
    """仅存工具结果的状态、计数与证据定位，不额外持久化个人原文或完整上下文。"""
    summaries = []
    for fact in facts[-100:]:
        result = fact.get('result') or {}
        summaries.append({'agent': fact.get('agent'), 'tool': fact.get('tool'),
            'status': result.get('status'), 'item_count': len(result['items']) if isinstance(result.get('items'), list) else None,
            'missing_count': len(result['missing']) if isinstance(result.get('missing'), list) else None,
            'object_id': result.get('id') if isinstance(result.get('id'), str) else None,
            'error': result.get('error') if isinstance(result.get('error'), str) else None})
    return bounded(summaries)


def card_evidence(card, depth=0):
    """报告只摘取公开卡片的视频证据；不沿任意工具结果递归，也不关联私人媒体。"""
    if not isinstance(card, dict) or depth > 5:
        return []
    evidence = card.get('evidence')
    rows = [{key: evidence.get(key) for key in ('value', 'kind', 'source_id', 'start_seconds',
        'end_seconds', 'quote', 'needs_review', 'reviewed')}] if isinstance(evidence, dict) else []
    for child in card.get('cards', [])[:30]:
        rows.extend(card_evidence(child, depth+1))
    return bounded(rows[:30])


def card_retrieval_evidence(card, depth=0):
    """只投影报告保存的检索来源卡；未采集保持未知，已查询但无命中返回空列表。"""
    if not isinstance(card, dict) or depth > 5:
        return None
    saved = (card.get('retrieval') or {}).get('items')
    rows = [{key: item.get(key) for key in ('id', 'source_id', 'source_version', 'collection', 'quote', 'title')}
            for item in saved[:30] if isinstance(item, dict)] if isinstance(saved, list) else None
    for child in card.get('cards', [])[:30]:
        nested = card_retrieval_evidence(child, depth+1)
        if nested is not None:
            rows = (rows or []) + nested
    if rows is None:
        return None
    unique = {(row['id'], row['source_version'], row['quote']): row for row in rows}
    return bounded(list(unique.values())[:30])


def run_detail(db, turn):
    """运行绑定当前身份的数据库；旧运行缺失数据保留未知，来源只返回定位。"""
    card = turn.get('card') or {}
    manifest = card.get('context_manifest') or turn.get('run_context') or {}
    trace = card.get('trace', turn.get('run_trace'))
    observations = public_attempts(turn)
    selected = manifest.get('selected')
    results = list(turn.get('run_tool_results') or [])
    events = None
    if isinstance(trace, list):
        events = []
        for index, row in enumerate(trace[:60]):
            matched = next((result for result in results if (result.get('agent'), result.get('tool')) == (row.get('agent'), row.get('tool'))), None)
            if matched:
                results.remove(matched)
            events.append(public_event(row, index+1, matched))
    return bounded({'id': turn['id'], 'thread_id': turn.get('thread_id'), 'session_id': turn.get('session_id'),
        'status': turn['status'], 'created_at': turn.get('created_at'), 'runtime_version': turn.get('runtime_version'),
        'mode': turn.get('execution_mode'), 'error': turn.get('error'),
        'events': events, 'events_truncated': isinstance(trace, list) and len(trace) > 60,
        'event_count': len(trace) if isinstance(trace, list) else None,
        'usage': {key: card.get('agent_usage', turn.get('run_usage', {})).get(key) for key in ('model_calls', 'tool_calls', 'delegations')},
        'quality': {key: (card.get('quality') or {}).get(key) for key in ('status', 'review_calls', 'revision_count')},
        'model_attempts': observations.get('model_attempts'), 'model_attempts_complete': observations.get('model_attempts_complete'),
        'context': {'version': manifest.get('version'), 'input_estimated_tokens': manifest.get('input_estimated_tokens'),
            'count_method': manifest.get('count_method'),
            'candidate_count': manifest.get('candidate_count'), 'candidate_limit': manifest.get('candidate_limit'),
            'selected': [{key: row.get(key) for key in ('id', 'source_version', 'private_projection', 'invalidated_tools', 'reason')}
                for row in selected[:40]] if isinstance(selected, list) else None,
            'omitted_turn_ids': manifest.get('omitted_turn_ids'), 'runtime_omitted_turn_ids': manifest.get('runtime_omitted_turn_ids'),
            'retrieval_sources': [{key: row.get(key) for key in ('id', 'source_id', 'source_version', 'collection', 'event_date', 'reason')}
                for row in manifest.get('retrieval_sources', [])[:30]] if 'retrieval_sources' in manifest else None},
        'notice': '保存的执行事件；工具耗时仅在已记录时展示。Provider 方法尝试不等于 HTTP 请求，方法耗时不等于纯推理耗时。'})


class SearchRequest(StrictModel):
    """工作台检索显式绑定对话，身体描述授权保持独立。"""
    thread_id: str = Field(min_length=1, max_length=128)
    evidence: EvidenceQuery


class OfflineRequest(StrictModel):
    """只接受服务端固定套件，不接受命令、路径或任何付费选项。"""
    suite_id: Literal['smoke', 'knowledge', 'context', 'full'] = 'smoke'


def evaluation_suites():
    """套件目录与执行使用同一场景定义，数量不由前端猜测。"""
    from .evaluation import SCENARIOS

    definitions = [('smoke', '核心业务闭环', '证据追问、未知重量、确认边界、审核失败与长历史', OFFLINE_SCENARIOS),
        ('knowledge', '知识资料生命周期', '新增资料进入 Agent 检索，修订与撤回后旧内容失效', ('knowledge.lifecycle',)),
        ('context', '长上下文机制', '较早约束保留、超长轮省略与主题隔离', ('context.long_history',)),
        ('full', '全部离线场景', '当前代码已登记的完整合成机制题集', tuple(row.id for row in SCENARIOS))]
    catalog = {row.id: row for row in SCENARIOS}
    return [{'id': identity, 'title': title, 'description': description, 'scenario_count': len(ids),
             'scenarios': [{'id': key, 'title': catalog[key].title} for key in ids]}
            for identity, title, description, ids in definitions]


def report_view(report):
    """只接收合成报告的必要字段；丢弃文件路径、源码、内部消息和任意观测对象。"""
    if not isinstance(report, dict) or not isinstance(report.get('results'), list):
        raise TypeError('报告结果列表缺失')
    controls = (report.get('configuration') or {}).get('controls', {})
    results = []
    for result in report.get('results', [])[:100]:
        turns = result.get('turns', [])
        results.append({'scenario_id': result.get('scenario_id'), 'title': result.get('title'),
            'deterministic_status': result.get('deterministic_status'), 'status': result.get('status'),
            'checks': [{'name': row.get('id'), 'status': row.get('status'), 'detail': row.get('detail')}
                for row in result.get('checks', [])[:60]],
            'content_review': {key: (result.get('content_review') or {}).get(key) for key in ('status', 'reason', 'issues')},
            'turns': [{'prompt': turn.get('prompt'), 'status': turn.get('status'),
                'answer': (turn.get('card') or {}).get('text'),
                'quality': (turn.get('card') or {}).get('quality', {}).get('status'),
                'evidence': card_evidence(turn.get('card')) if any(key in (turn.get('card') or {}) for key in ('evidence', 'cards')) else None,
                'retrieval_evidence': card_retrieval_evidence(turn.get('card')),
                'events': [public_event(row, index+1) for index, row in enumerate(turn.get('steps', [])[:60])]}
                for turn in turns[:12]], 'human_review': 'unverified'})
    counts = {status: sum(row.get('deterministic_status') == status for row in results)
              for status in ('passed', 'failed', 'unverified')}
    counts['unverified'] += sum(row.get('deterministic_status') not in counts for row in results)
    total = len(report.get('results', []))
    return bounded({'schema_version': report.get('schema_version'), 'at': report.get('at'), 'mode': report.get('mode'),
        'metrics': {**counts, 'total': total, 'pass_rate': counts['passed']/total if total else None},
        'scope': report.get('scope'), 'configuration': {'controls': {key: controls.get(key) for key in (
            'fixture_version', 'fixture_date', 'fixture_sha256', 'model', 'judge', 'agent_review', 'chat_max_calls',
            'chat_max_output_tokens', 'chat_context_budget_tokens', 'evaluator_sha256', 'runner_sha256', 'runtime_version')},
            'techniques': {key: (report.get('configuration') or {}).get('techniques', {}).get(key) for key in ('tool_mode', 'query_review')}},
        'sample_count': len(report.get('results', [])), 'results': results,
        'summary': report.get('summary'), 'deterministic_summary': report.get('deterministic_summary'),
        'cost_cny': report.get('cost_cny'), 'formal_business_integrity': report.get('formal_business_integrity'),
        'comparison': None, 'comparison_notice': '未计算跨运行差异；题集、配置与评判口径相同才可比较。'})


class BenchmarkRow(BaseModel):
    """云端逐题只展示运行指标，不回传题面、答案、状态或批注原文。"""
    id: str
    variant: str
    category: str
    difficulty: str
    human: bool
    execution: str
    mode: str
    tool: str | None
    state: str | None
    behavior: str
    strict: str
    failures: list[str]
    pending: int
    judge: str
    calls: int | None
    ok: int | None
    delivery: str
    ttft: float | None
    elapsed: float | None
    gaps: list[str] = Field(default_factory=list)


class GradeChange(BaseModel):
    """只投影改判前后的等级。"""
    before: str
    after: str


class BenchmarkRescore(BaseModel):
    """沿用原答卷的规则复评摘要，保留关联校验需要的指纹。"""
    parent: str
    rules_sha256: str
    criteria: dict[str, int]
    changes: dict[str, GradeChange]


class BenchmarkSummary(BaseModel):
    """只允许展示专门导出的统计快照，忽略上游附加字段。"""
    format_id: Literal['lianji-dashboard-v1'] = Field(alias='schema')
    run: str
    day: str
    model: str
    judge: str
    mode: str
    dataset: str
    upper: float | None
    limit: float | None
    rows: list[BenchmarkRow] = Field(min_length=1)
    rescore: BenchmarkRescore | None = None


class RetrievalRecall(BaseModel):
    """只收录有答案的合成检索题及逐题平均召回率。"""
    day: date
    samples: int = Field(gt=0)
    at_1: float = Field(ge=0, le=1)
    at_3: float = Field(ge=0, le=1)


class IntentRecall(BaseModel):
    """以意图标签计数，整句完全匹配另按输入条数计。"""
    day: date
    samples: int = Field(gt=0)
    tp: int = Field(ge=0)
    fp: int = Field(ge=0)
    fn: int = Field(ge=0)
    exact: int = Field(ge=0)


class BenchmarkSnapshot(BaseModel):
    """基线可单独发布，复评由前端再次比对交卷指纹。"""
    baseline: BenchmarkSummary
    rescore: BenchmarkSummary | None = None
    retrieval: RetrievalRecall | None = None
    intent: IntentRecall | None = None


def register_engineering(app, db, settings):
    """沿用应用鉴权及每身份数据目录；离线入口只有固定脚本、固定参数和独立输出。"""
    from .agent_guidance import load_guidance
    from .agent_harness import AgentHarness
    from .agents import SPECIALISTS
    from .chat_threads import validate_thread
    from .retrieval import EvidenceRead, read_evidence, search_evidence

    from .real_cases import register_real_cases
    from .business_dashboard import cases
    register_real_cases(app, db, settings, business_cases=cases)

    @app.get('/api/runs/{turn_id}')
    def detail(turn_id: str):
        """只读当前身份已保存运行，不续接、不确认、也不写实际记录。"""
        secrets = [getattr(settings, key) for key in type(settings).model_fields
            if ('api_key' in key or key == 'access_token') and isinstance(getattr(settings, key), str) and getattr(settings, key)]
        return redact_credentials(run_detail(db, require(db, 'chat_turns', turn_id)), secrets)

    @app.get('/api/architecture')
    def architecture():
        """权限取执行器同一目录；静态架构不冒充本轮经过节点。"""
        return {'runtime': 'LangGraph + 项目原生 Harness', 'kind': 'architecture',
            'roles': [{'id': role, 'label': '主 Agent' if role == 'coordinator' else SPECIALISTS[role].label,
                'tools': sorted(AgentHarness.allowed_tools(role)),
                'guidance': load_guidance('core' if role == 'coordinator' else role)}
                for role in ['coordinator', *SPECIALISTS]],
            'confirmation': 'Agent 拥有最高业务执行权限，可直接保存、更正、采用、就绪、开始、删除与恢复；领域代码继续校验版本、数据和事务，成功以实际回执为准。',
            'limits': {'tools': AgentHarness.max_tools, 'delegations': AgentHarness.max_delegations,
                'repeat_limit': AgentHarness.repeat_limit, 'model_calls': settings.chat_max_calls}}

    @app.post('/api/evidence/search')
    def search(body: SearchRequest):
        """显式本地词法查询，不自动触发向量、重排或模型费用。"""
        validate_thread(db, None, body.thread_id)
        return search_evidence(db, SimpleNamespace(thread_id=body.thread_id, session_id=None), body.evidence.model_dump(mode='json'))

    @app.post('/api/evidence/source')
    def source(body: SearchRequest, locator: EvidenceRead):
        """重新验证当前版本、范围与授权，旧摘录不自动成为现状。"""
        validate_thread(db, None, body.thread_id)
        return read_evidence(db, SimpleNamespace(thread_id=body.thread_id, session_id=None), locator.model_dump(mode='json'))

    @app.get('/api/evaluations/benchmark/summary')
    def benchmark_summary():
        """经工作区鉴权读取固定快照，不枚举目录，也不访问本机审核库。"""
        path = settings.data_dir / 'evaluation-summary.json'
        try:
            summary = BenchmarkSnapshot.model_validate_json(path.read_bytes(), strict=True)
            return summary.model_dump(by_alias=True, exclude_unset=True)
        except FileNotFoundError:
            return {}
        except (OSError, ValidationError) as exc:
            raise HTTPException(503, '评测快照暂不可用') from exc

    @app.get('/api/evaluations/catalog')
    def catalog():
        """浏览题集不执行代码、不启动模型。"""
        return {'suites': evaluation_suites()}

    @app.get('/api/evaluations')
    def reports():
        """只列本身份离线任务与审核过的固定演示报告，不扫描工程报告目录。"""
        demos = [{'id': 'demo-offline', 'status': 'completed', 'mode': 'offline', 'origin': 'synthetic_demo'}] if (PROJECT_ROOT/'evals/demo-reports/offline.json').is_file() else []
        return demos + [{key: row.get(key) for key in ('id', 'status', 'created_at', 'error', 'mode')}
                        | {key: row.get(key) for key in ('suite_id', 'scenario_count')}
                        for row in db.list('engineering_evaluations')][-30:]

    @app.get('/api/evaluations/{identity}')
    def report(identity: str):
        """定位仅能来自本身份任务，路径由服务端生成；报告原件不被修改。"""
        if identity == 'demo-offline':
            path = PROJECT_ROOT/'evals/demo-reports/offline.json'
        else:
            job = require(db, 'engineering_evaluations', identity)
            if job['status'] != 'completed':
                raise HTTPException(409, '离线报告尚未完成，请查看任务状态')
            if not re.fullmatch(r'[a-f0-9]{32}', identity):
                raise HTTPException(404, '报告不存在')
            path = settings.data_dir/'engineering-evaluations'/identity/'report.json'
        if not path.is_file() or path.stat().st_size > 20*1024*1024:
            raise HTTPException(404, '报告不存在或超出展示上限')
        try:
            return report_view(json.loads(path.read_text(encoding='utf-8')))
        except (ValueError, TypeError, KeyError, AttributeError):
            raise HTTPException(422, '报告格式不兼容，未将缺失数据视为通过') from None

    def execute(identity):
        """使用当前虚拟环境执行已有零费用脚本，拒绝读取环境凭据并限制运行时间。"""
        output = settings.data_dir/'engineering-evaluations'/identity/'report.json'
        try:
            db.update('engineering_evaluations', identity, status='running')
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith('FITNESS_')}
            env.update(PYTHONPATH=str(PROJECT_ROOT/'backend'), PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
            command = [sys.executable, str(PROJECT_ROOT/'scripts/evaluate_agent.py'), '--tool-mode', 'full', '--output', str(output)]
            job = require(db, 'engineering_evaluations', identity)
            suite = next(row for row in evaluation_suites() if row['id'] == job['suite_id'])
            for scenario in (row['id'] for row in suite['scenarios']):
                command.extend(['--scenario', scenario])
            completed = subprocess.run(command, cwd=PROJECT_ROOT, env=env, capture_output=True, timeout=180, check=False)
            # 断言失败仍有可访问报告；进程失败且没有报告才是执行失败。
            if completed.returncode not in (0, 1) or not output.is_file():
                raise RuntimeError('离线脚本未生成报告')
            db.update('engineering_evaluations', identity, status='completed')
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            db.update('engineering_evaluations', identity, status='failed', error='离线运行未完成或已超时；原报告保留，可重新建立任务')
        finally:
            EVALUATION_LOCK.release()

    @app.post('/api/evaluations/offline')
    def offline(body: OfflineRequest, tasks: BackgroundTasks):
        """仅执行固定离线套件，跨身份共用并发锁；初始化和浏览不会执行脚本。"""
        if not EVALUATION_LOCK.acquire(blocking=False):
            raise HTTPException(409, '已有离线评测正在运行，请稍后再试')
        identity = uuid4().hex
        suite = next(row for row in evaluation_suites() if row['id'] == body.suite_id)
        job = {'id': identity, 'status': 'queued', 'mode': 'offline', 'created_at': now(),
               'suite_id': body.suite_id, 'scenario_count': suite['scenario_count']}
        try:
            db.put('engineering_evaluations', identity, job)
            tasks.add_task(execute, identity)
        except Exception:
            EVALUATION_LOCK.release()
            raise
        return job

    for job in db.list('engineering_evaluations'):
        if job['status'] in {'queued', 'running'}:
            db.update('engineering_evaluations', job['id'], status='failed', error='服务中断；未自动重跑，请重新建立离线任务')
