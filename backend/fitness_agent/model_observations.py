"""Provider调用尝试的本地计时；不记录消息、密钥、错误正文或推理内容。"""
import sqlite3
from contextlib import contextmanager
from time import perf_counter
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from .models import StrictModel
from .observability import span


class ModelAttempt(StrictModel):
    """一次Provider方法调用，不等于一次HTTP请求或回答验证通过。"""
    ordinal: int = Field(strict=True, ge=1)
    call_index: int = Field(strict=True, ge=1)
    agent: Literal['coordinator', 'knowledge', 'history', 'training', 'nutrition', 'body', 'reviewer']
    stage: Literal['generation', 'budget_final', 'review', 'revision']
    duration_ms: float = Field(strict=True, ge=0)
    status: Literal['returned', 'error']
    error_type: str | None = Field(default=None, min_length=1, max_length=120)

    @model_validator(mode='after')
    def consistent(self):
        """返回和异常严格区分；返回畸形内容仍须由原解析与业务门禁判断。"""
        if (self.status == 'error') != (self.error_type is not None):
            raise ValueError('调用结果与异常类型不一致')
        return self


@contextmanager
def observe_model_call(runner, agent, stage, frame=None):
    """计时只包围Provider；正常聊天沿用原记录短事务落盘，失败不掩盖原异常。"""
    started = perf_counter()
    row = {'call_index': runner.calls, 'agent': agent, 'stage': stage, 'status': 'returned', 'error_type': None}
    try:
        with span("model", stage, agent=agent, frame=frame):
            yield
    except BaseException as error:
        row.update(status='error', error_type=type(error).__name__)
        raise
    finally:
        row['duration_ms'] = round((perf_counter()-started)*1000, 3)
        rows = [*runner.context_manifest.get('model_attempts', [])]
        try:
            with runner.db.transaction() as conn:
                turn = runner.db.read(conn, 'chat_turns', runner.body.request_id)
                if turn:
                    recorded = turn.get('model_attempts', [])
                    rows = recorded if len(recorded) >= len(rows) else rows
                row['ordinal'] = len(rows)+1
                rows.append(row)
                if turn:
                    complete = runner.context_manifest.get('model_attempts_complete', True) and turn.get('model_attempts_complete', True)
                    runner.db.write(conn, 'chat_turns', runner.body.request_id, {**turn,
                        'model_attempts': rows, 'model_attempts_version': 1, 'model_attempts_complete': complete})
                    runner.context_manifest['model_attempts_complete'] = complete
        except (sqlite3.Error, OSError):
            # 观测存储故障不能覆盖Provider异常或改变业务返回；断电后的完整性不再保证。
            if not rows or rows[-1] is not row:
                row['ordinal'] = len(rows)+1
                rows.append(row)
            runner.context_manifest['model_attempts_complete'] = False
        runner.context_manifest.update(model_attempts=rows, model_attempts_version=1)


def summarize_model_attempts(turns):
    """只汇总已观测尝试；旧报告保留未知，缺轮和损坏元数据不能伪装完整或零耗时。"""
    covered, attempts, groups, complete = 0, [], {}, True
    for turn in turns:
        manifest = turn.get('card', {}).get('context_manifest', {})
        if type(manifest.get('model_attempts_version')) is not int or manifest['model_attempts_version'] != 1:
            complete = False
            continue
        rows = manifest.get('model_attempts')
        if not isinstance(rows, list):
            raise TypeError('调用观测必须是完整列表')
        try:
            parsed = [ModelAttempt.model_validate(row) for row in rows]
        except ValidationError:
            raise ValueError('调用观测字段无效，不回显原始输入') from None
        if [row.ordinal for row in parsed] != list(range(1, len(parsed)+1)):
            raise ValueError('调用观测序号重复或缺失')
        covered += 1
        complete &= manifest.get('model_attempts_complete', True) is True
        attempts.extend(parsed)
    if not covered:
        return None
    for row in attempts:
        group = groups.setdefault((row.agent, row.stage), {'agent': row.agent, 'stage': row.stage,
            'attempts': 0, 'returned': 0, 'errors': 0, 'duration_ms': 0})
        group['attempts'] += 1
        group['returned'] += row.status == 'returned'
        group['errors'] += row.status == 'error'
        group['duration_ms'] += row.duration_ms
    for group in groups.values():
        group['duration_ms'] = round(group['duration_ms'], 3)
    return {'version': 1, 'complete': complete, 'covered_turns': covered, 'total_turns': len(turns),
        'attempts': len(attempts), 'returned': sum(row.status == 'returned' for row in attempts),
        'errors': sum(row.status == 'error' for row in attempts),
        'duration_ms': round(sum(row.duration_ms for row in attempts), 3),
        'by_stage': [groups[key] for key in sorted(groups)],
        'scope': '全部已记录Provider调用尝试，含本地缓存和预算处理；不等于HTTP次数或纯推理时间'}
