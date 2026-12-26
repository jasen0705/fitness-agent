"""记录一轮 Agent 的事件、链路及耗时，只采集白名单元数据。"""
import hashlib
import json
import logging
import re
import sqlite3
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import HTTPException, Response
from pydantic import Field

from .business_review import FAILED_OUTCOMES, GRADED_OUTCOMES
from .db import encode, now
from .models import StrictModel

logger = logging.getLogger("lianji.observability")
active_run = ContextVar("lianji_observation_run", default=None)
active_span = ContextVar("lianji_observation_span", default=None)
RETENTION_DAYS = 14
TRACE_LIMIT = 240


@lru_cache(maxsize=1)
def code_version():
    """取实际加载目录的代码指纹，区分未提交的部署与相同 Git 版本的本地修改。"""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes().replace(b'\r\n', b'\n'))
    return digest.hexdigest()[:12]


def error_code(error):
    """按类型及 HTTP 状态归类，避免记录异常正文、响应体或用户数据。"""
    for cause in (error, error.__cause__):
        if isinstance(cause, httpx.TimeoutException):
            return "timeout"
        if isinstance(cause, httpx.HTTPStatusError):
            return f"http_{cause.response.status_code}"
        if isinstance(cause, httpx.RequestError):
            return "network_error"
    return {
        "BudgetExceeded": "budget_blocked", "ConfigurationError": "configuration_error",
        "OutputLimitError": "output_limit", "HarnessBlocked": "harness_blocked",
        "QueryReviewBlocked": "query_review_blocked", "ValidationError": "invalid_parameters",
        "PersonalContextMismatch": "context_mismatch", "ProviderError": "provider_error",
        "HTTPException": f"http_{getattr(error, 'status_code', 0)}", "KeyError": "invalid_result",
        "ValueError": "invalid_value", "OperationalError": "storage_error",
    }.get(type(error).__name__, "execution_error")


class TextTiming:
    """只累计不同正文的首字和分片间隔，内存中保留上一版本用于快照去重。"""

    def __init__(self, started):
        """首字与分片间隔共用同一个单调时钟。"""
        self.started, self.last, self.text = started, None, ""
        self.first_ms, self.max_gap_ms, self.count = None, None, 0

    def accept(self, text, *, delta=False):
        """空片段与重复快照不计数，末尾定稿可以作为首次正文。"""
        if not text or (not delta and text == self.text):
            return
        seen = perf_counter()
        if self.last is None:
            self.first_ms = round((seen - self.started) * 1000, 2)
        else:
            gap = round((seen - self.last) * 1000, 2)
            self.max_gap_ms = max(self.max_gap_ms or 0, gap)
        self.last, self.count = seen, self.count + 1
        if not delta:
            self.text = text

    def snapshot(self):
        """返回数字摘要，不保留正文。"""
        return {"first_ms": self.first_ms, "max_gap_ms": self.max_gap_ms, "count": self.count}


class RunObservation:
    """一次实际执行持有一条链路，显式重试会获得新的 trace_id。"""

    def __init__(self, turn, version, environment, started):
        """turn_id 关联对话，span 父子关系留在本次进程内直到终态。"""
        self.trace_id = uuid4().hex
        self.turn_id, self.version, self.environment = turn["id"], version, environment
        self.mode = turn.get("execution_mode") or "unknown"
        self.started, self.started_at = started, now()
        self.spans, self.delegates, self.usage, self.errors = [], {}, {}, set()
        self.model_spans = []
        self.span_count = 0
        self.sse, self.sse_lock, self.sse_revision = TextTiming(started), Lock(), -1
        self.root = self.begin("run", "agent_turn")
        self.root["start_ms"] = 0.0

    def event(self, name, fields):
        """JSON 事件复用进程日志的收集方式，日志正文不输出用户输入或回执参数。"""
        data = {"ts": now(), "event": name, "environment": self.environment, "mode": self.mode,
                "version": self.version, "trace_id": self.trace_id, **fields}
        # 任意旧客户端可提供自定义请求编号，用摘要关联这类编号，避免把可控文本写入日志。
        if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", self.turn_id):
            data["turn_id"] = self.turn_id
        else:
            data["turn_id_sha256"] = hashlib.sha256(self.turn_id.encode()).hexdigest()
        logger.info("%s", encode(data))

    def begin(self, kind, name, parent=None, agent=None, model=None):
        """创建可归属的计时跨度，日志按事件时间区分并发与上下级。"""
        self.span_count += 1
        row = {"span_id": uuid4().hex[:16], "parent_span_id": parent,
               "kind": kind, "name": name, "agent": agent, "status": "running",
               "start_ms": round((perf_counter() - self.started) * 1000, 2)}
        if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9_./:@+\-]{1,100}", model):
            row["model"] = model
        if len(self.spans) < TRACE_LIMIT:
            self.spans.append(row)
        if kind in {"upstream", "cache", "model"}:
            self.model_spans.append(row)
        return row

    def end(self, row):
        """只关闭一次跨度并输出可检索的阶段事件。"""
        if "duration_ms" in row:
            return
        if row["status"] == "running":
            row["status"] = "ok"
        row["duration_ms"] = round((perf_counter() - self.started) * 1000 - row["start_ms"], 2)
        if row.get("error_code"):
            self.errors.add(row["error_code"])
        self.event("agent.span.finished", row)

    def delegate(self, frame):
        """跨 LangGraph 节点维持子 Agent 的父跨度，续接时在新链路中重建。"""
        if frame["agent"] == "coordinator":
            return None
        key = frame.get("observation_delegate", frame.get("first_fact", 0))
        if key not in self.delegates:
            parent = active_span.get() or self.root
            # 子任务与发起委派的工具同属主 Agent，子任务耗时可延续到工具发起之后。
            parent_id = parent["parent_span_id"] if parent["kind"] == "tool" else parent["span_id"]
            self.delegates[key] = self.begin("agent", "specialist", parent_id, frame["agent"])
        return self.delegates[key]

    def observe_sse(self, text, revision, *, final=False):
        """记录实际发送的正文，丢弃重连旧快照；定稿只在没有流式正文时计为首字。"""
        with self.sse_lock:
            if revision > self.sse_revision:
                self.sse_revision = revision
                if not final or self.sse.count == 0:
                    self.sse.accept(text)

    def sse_snapshot(self):
        """读取发送间隔，供终态和最后一次 SSE 批量落盘。"""
        with self.sse_lock:
            return self.sse.snapshot()

    def finish(self, status, code=None):
        """封存本次实际执行，包括降级、失败及未回交的委派。"""
        for row in self.delegates.values():
            if row["status"] == "running":
                row.update(status="interrupted", error_code=code or "delegate_interrupted")
                self.end(row)
        self.root.update(status=status)
        if code:
            self.root["error_code"] = code
        self.end(self.root)
        model_spans = self.model_spans
        request_spans = [row for row in model_spans if row["kind"] == "upstream"]
        providers = [row for row in model_spans if row["kind"] == "model"]
        usage = list(self.usage.values())
        data = {"status": status, "errors": sorted(self.errors), "duration_ms": self.root["duration_ms"],
                "models": sorted({row["model"] for row in model_spans if row.get("model")}),
                "provider_calls": len(providers), "upstream_requests": len(request_spans),
                "cache_hits": sum(row["kind"] == "cache" for row in model_spans),
                "upstream_first_ms": [row["text"]["first_ms"] for row in request_spans if row.get("text", {}).get("first_ms") is not None],
                "upstream_max_gap_ms": max((row["text"]["max_gap_ms"] for row in request_spans
                                            if row.get("text", {}).get("max_gap_ms") is not None), default=None),
                "usage": {field: sum(row[field] for row in usage if row.get(field) is not None)
                          if any(row.get(field) is not None for row in usage) else None
                          for field in ("prompt_tokens", "completion_tokens", "cost")},
                "settlements": len(usage), "cost_estimated": sum(row["estimated"] for row in usage),
                "truncated": self.span_count > len(self.spans)}
        self.event("agent.run.finished", data)
        return data


@contextmanager
def span(kind, name, *, agent=None, frame=None, model=None):
    """在当前执行中计时，脱离聊天使用同一 Provider 时无需采集。"""
    run = active_run.get()
    if run is None:
        yield None
        return
    parent = (run.delegate(frame) if frame is not None else None) or active_span.get() or run.root
    row = run.begin(kind, name, parent["span_id"], agent, model)
    token = active_span.set(row)
    try:
        yield row
    except BaseException as error:
        if row["status"] == "running":
            status = row.get("http_status", 0)
            code = f"http_{status}" if status >= 400 else error_code(error)
            row.update(status="error", error_code=code)
        raise
    finally:
        active_span.reset(token)
        run.end(row)


def model_cache(model):
    """缓存重放只计命中次数，HTTP 请求次数始终为零。"""
    with span("cache", "model_cache", model=model):
        pass


def record_usage(key, amount, usage):
    """消费已提交账本的数据，避免为计算观测费用而再读账本或预留费用。"""
    if (run := active_run.get()) is not None:
        row = {field: usage[field] for field in ("prompt_tokens", "completion_tokens")
               if type(usage.get(field)) is int and 0 <= usage[field] < 2**53}
        row.update(cost=amount, estimated=usage.get("estimated") is not False)
        run.usage[key] = row
        current = active_span.get()
        if current is not None:
            current["usage"] = row


class BrowserTiming(StrictModel):
    """浏览器仅上报本人发起的当前运行的耗时数字，首个样本优先。"""
    trace_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    first_ms: float = Field(ge=0, le=3_600_000)
    max_gap_ms: float | None = Field(default=None, ge=0, le=3_600_000)


class ObservationStore:
    """运行摘要按时间索引，调用链按编号读取，既有业务 DB 保留短事务。"""

    def __init__(self, db, *, business_review_enabled=False):
        """运行详情、客户端计时和独立业务评审共用 SQLite。"""
        self.db = db
        self.business_review_enabled = business_review_enabled
        with db.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS agent_observations (
                    trace_id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, started_at TEXT NOT NULL,
                    version TEXT NOT NULL, environment TEXT NOT NULL, mode TEXT NOT NULL,
                    summary TEXT NOT NULL, spans TEXT NOT NULL, sse TEXT NOT NULL, browser TEXT
                );
                CREATE INDEX IF NOT EXISTS agent_observations_time ON agent_observations(started_at);
                CREATE INDEX IF NOT EXISTS agent_observations_turn ON agent_observations(turn_id,started_at);
                CREATE TABLE IF NOT EXISTS agent_business_reviews (
                    trace_id TEXT PRIMARY KEY, status TEXT NOT NULL, result TEXT, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS agent_business_reviews_waiting
                    ON agent_business_reviews(updated_at) WHERE status='queued';
            """)

    @contextmanager
    def write(self):
        """采集写入采用短等待，观测问题不会延长业务回复或改变写入状态。"""
        try:
            with self.db.connect() as conn:
                conn.execute("PRAGMA busy_timeout=50")
                yield conn
        except (sqlite3.Error, OSError):
            logger.warning('{"event":"agent.observation.write_failed","error_code":"storage_error"}')

    def save(self, run, summary):
        """按实际执行批量落盘，清理观测表中过期的诊断记录。"""
        with self.write() as conn:
            conn.execute("INSERT INTO agent_observations VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                         (run.trace_id, run.turn_id, run.started_at, run.version, run.environment,
                          run.mode, encode(summary), encode(run.spans), encode(run.sse_snapshot())))
            if self.business_review_enabled and run.mode == "real_execution" and summary["status"] == "completed":
                conn.execute("INSERT INTO agent_business_reviews VALUES (?,'queued',NULL,?)", (run.trace_id, now()))
            cutoff = (datetime.now(UTC) - timedelta(days=RETENTION_DAYS)).isoformat()
            # 业务结论随聊天保留，诊断链路仍按原期限清理。
            conn.execute("DELETE FROM agent_observations WHERE started_at < ?", (cutoff,))

    def update_sse(self, run):
        """终态可能先于 SSE 发出，补写更晚的快照，绝不覆盖已有更多分片的样本。"""
        timing = run.sse_snapshot()
        if timing["count"] == 0:
            return
        with self.write() as conn:
            conn.execute("""UPDATE agent_observations SET sse=? WHERE trace_id=?
                         AND json_extract(sse,'$.count') < ?""", (encode(timing), run.trace_id, timing["count"]))

    def record_browser(self, turn_id, body):
        """以本次执行编号去重，浏览器重连及历史页面不能覆盖已有样本。"""
        with self.write() as conn:
            conn.execute("""UPDATE agent_observations SET browser=?
                         WHERE turn_id=? AND trace_id=? AND browser IS NULL""",
                         (encode(body.model_dump(exclude={"trace_id"})), turn_id, body.trace_id))

    @staticmethod
    def project(row):
        """仅返回结构化诊断字段，日常图表不读取调用链和会话正文。"""
        result = {key: json.loads(row[key]) if key in {"summary", "spans", "sse", "browser"} and row[key] else row[key]
                  for key in row.keys() if not key.startswith("review_")}
        status, review = row["review_status"], row["review_result"]
        result["business_review"] = ({"status": status, **(json.loads(review) if review else {})} if status else None)
        return result

    def read(self, key, *, by_turn=False):
        """查单条链路或该对话轮最新的一次执行，始终绑定当前工作区的数据库。"""
        field = "turn_id" if by_turn else "trace_id"
        with self.db.connect() as conn:
            row = conn.execute(f"""SELECT a.*,j.status AS review_status,j.result AS review_result
                FROM agent_observations a LEFT JOIN agent_business_reviews j ON j.trace_id=a.trace_id
                WHERE a.{field}=? ORDER BY a.started_at DESC LIMIT 1""", (key,)).fetchone()
        return self.project(row) if row else None

    def window(self, hours):
        """只读取指定窗口的窄摘要，保存的旧会话正文不参与实时统计。"""
        cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        with self.db.connect() as conn:
            rows = conn.execute("""SELECT a.trace_id,a.turn_id,a.started_at,a.version,a.environment,a.mode,a.summary,a.sse,a.browser,
                 j.status AS review_status,j.result AS review_result
                 FROM agent_observations a LEFT JOIN agent_business_reviews j ON j.trace_id=a.trace_id
                 WHERE a.started_at>=? ORDER BY a.started_at DESC""", (cutoff,)).fetchall()
        return [self.project(row) for row in rows]


def percentiles(values):
    """最近秩法给出 P50/P95，未知与零毫秒分开，始终显示有效样本数。"""
    from math import ceil

    ordered = sorted(value for value in values if value is not None)
    count = len(ordered)
    return {"count": count, "p50": ordered[ceil(count * .5) - 1] if count else None,
            "p95": ordered[ceil(count * .95) - 1] if count else None}


def dashboard(rows, environment, mode, version, model):
    """同一筛选分母下计算耗时、成本与失败原因，低样本也保留原始计数。"""
    from collections import Counter

    options = {key: sorted({row[key] for row in rows}) for key in ("environment", "mode", "version")}
    options["model"] = sorted({name for row in rows for name in row["summary"]["models"]})
    selected = [row for row in rows if (not environment or row["environment"] == environment)
                and (not mode or row["mode"] == mode) and (not version or row["version"] == version)
                and (not model or model in row["summary"]["models"])]
    samples = [row["summary"] for row in selected]
    errors = Counter(code for sample in samples for code in sample["errors"])
    totals = {field: sum(row[field] for row in samples)
              for field in ("provider_calls", "upstream_requests", "cache_hits", "settlements", "cost_estimated")}
    for field in ("prompt_tokens", "completion_tokens", "cost"):
        values = [row["usage"][field] for row in samples if row["usage"][field] is not None]
        totals[field] = sum(values) if values else None
    totals["cost"] = round(totals["cost"], 8) if totals["cost"] is not None else None
    totals["cost_samples"] = sum(row["usage"]["cost"] is not None for row in samples)
    review_status = lambda row: (row.get("business_review") or {}).get("status", "ungraded")
    quality = Counter(review_status(row) for row in selected if row["summary"]["status"] == "completed")
    quality_failures = [row for row in selected if review_status(row) in FAILED_OUTCOMES]
    return {"count": len(samples), "outcomes": Counter(row["status"] for row in samples),
            "business_quality": {"outcomes": quality, "graded": sum(quality[k] for k in GRADED_OUTCOMES),
                                 "failed": len(quality_failures)}, "business_failures": quality_failures[:30],
            "totals": totals, "errors": dict(errors.most_common()), "options": options,
            "latency": {"total": percentiles(row["duration_ms"] for row in samples),
                "upstream_first": percentiles(ms for row in samples for ms in row["upstream_first_ms"]),
                "upstream_gap": percentiles(row["upstream_max_gap_ms"] for row in samples),
                "sse_first": percentiles(row["sse"]["first_ms"] for row in selected),
                "sse_gap": percentiles(row["sse"]["max_gap_ms"] for row in selected),
                "browser_first": percentiles((row["browser"] or {}).get("first_ms") for row in selected),
                "browser_gap": percentiles((row["browser"] or {}).get("max_gap_ms") for row in selected)},
            "recent": selected[:30], "slow": sorted(selected, key=lambda row: row["summary"]["duration_ms"], reverse=True)[:30],
            "attention": [row for row in selected if row["summary"]["errors"] or
                row["summary"]["status"] != "completed"][:30]}


def register_observability(app, store):
    """所有读写沿用 API 鉴权和身份隔离，只读详情不会触发任何模型调用。"""
    from .business_dashboard import register_business_dashboard

    register_business_dashboard(app, store.db)
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler(sys.__stderr__))
        logger.setLevel(logging.INFO)
        logger.propagate = False

    @app.get("/api/observability/summary")
    def overview(hours: Literal["24", "168"] = "24", environment: str = "", mode: str = "real_execution",
                 version: str = "", model: str = ""):
        """按同一时间窗口返回观测概览及可直接打开的异常请求。"""
        return dashboard(store.window(int(hours)), environment, mode, version, model)

    @app.get("/api/observability/traces/{trace_id}")
    def trace(trace_id: str):
        """按运行编号回查父子跨度与现有业务对话的定位。"""
        result = store.read(trace_id)
        if result is None:
            raise HTTPException(404, "此运行没有可用的链路记录")
        return result

    @app.get("/api/observability/turns/{turn_id}")
    def latest(turn_id: str):
        """旧轮次和仍在执行的轮次可以没有完成的观测数据。"""
        return store.read(turn_id, by_turn=True)

    @app.post("/api/observability/turns/{turn_id}/browser", status_code=204)
    def browser(turn_id: str, body: BrowserTiming):
        """只接受数字计时与链路编号，不读取用户正文。"""
        store.record_browser(turn_id, body)
        return Response(status_code=204)
