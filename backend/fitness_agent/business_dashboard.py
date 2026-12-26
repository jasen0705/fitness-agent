"""对真实对话的业务评审聚合统计，独立于短期运行链路。"""
from collections import Counter
from datetime import date, timedelta
import json
from typing import Literal, get_args

from fastapi import HTTPException, Query

from .business_review import FAILED_OUTCOMES, GRADED_OUTCOMES, ReviewIssue
from .training_analytics import shanghai_today

ReviewRange = Literal["7", "30", "all"]
ReviewFilter = Literal["all", "failures", "fulfilled", "partial", "misunderstood",
                       "needs_clarification", "blocked_by_tool", "insufficient_evidence", "unavailable",
                       "budget_blocked", "queued", "running", "ungraded"]
ISSUES = frozenset(get_args(ReviewIssue))
PAGE_SIZE = 12

SOURCE = """
    FROM entities e
    LEFT JOIN agent_business_reviews live ON live.trace_id=json_extract(e.data,'$.trace_id')
    LEFT JOIN agent_business_reviews history ON history.trace_id='history:' || e.id
    LEFT JOIN agent_observations a ON a.trace_id=json_extract(e.data,'$.trace_id') AND a.turn_id=e.id
    WHERE e.kind='chat_turns' AND json_extract(e.data,'$.status')='completed'
      AND json_extract(e.data,'$.execution_mode')='real_execution'
      AND NOT coalesce(json_extract(e.data,'$.deleted_at') != '',0)
"""

def cases(db, start=None, *, turn_id=None):
    """按一轮一次统计，优先用正式链路评审；不依赖仍保留调用链。"""
    fields = """e.id, json_extract(e.data,'$.created_at'),
               date(json_extract(e.data,'$.created_at'),'+8 hours'), a.trace_id,
               coalesce(live.status,history.status,'ungraded'),
               CASE WHEN live.trace_id IS NULL THEN history.result ELSE live.result END"""
    if turn_id is not None:
        fields += ", json_extract(e.data,'$.text'), json_extract(e.data,'$.card.text')"
    statement, params = f"SELECT {fields} {SOURCE}", []
    if start is not None:
        statement += " AND date(json_extract(e.data,'$.created_at'),'+8 hours') >= ?"
        params.append(start.isoformat())
    if turn_id is not None:
        statement += " AND e.id=?"
        params.append(turn_id)
    with db.connect() as conn:
        rows = conn.execute(statement + " ORDER BY 2 DESC,1 DESC", params).fetchall()
    records = []
    for identity, created_at, day, trace, status, raw, *message in rows:
        if not day:
            continue
        review = json.loads(raw) if raw else {}
        record = {"turn_id": identity, "created_at": created_at, "day": day, "trace_id": trace, "status": status,
                  "issues": sorted(ISSUES.intersection(review.get("issues", []))) if status in FAILED_OUTCOMES else [],
                  "reason": review.get("reason"), "model": review.get("model"), "version": review.get("version")}
        if message:
            record.update(request=message[0] or "", answer=message[1] or "")
        records.append(record)
    return records


def window(value):
    """按北京时间的自然日回看，今天计入窗口。"""
    return None if value == "all" else shanghai_today() - timedelta(days=int(value) - 1)


def summarize(records, interval, start):
    """按轮统计当次达成和评审覆盖，合理追问与工具受阻均不算达成。"""
    outcomes = Counter(row["status"] for row in records)
    issues = Counter(issue for row in records for issue in row["issues"])
    buckets = {}
    step = 7 if interval == "week" else 1
    last = shanghai_today()
    if records or start:
        first = start or date.fromisoformat(records[-1]["day"])
        if step == 7:
            first -= timedelta(days=first.weekday())
        while first <= last:
            buckets[first.isoformat()] = Counter()
            first += timedelta(days=step)
    for row in records:
        day = date.fromisoformat(row["day"])
        if step == 7:
            day -= timedelta(days=day.weekday())
        buckets.setdefault(day.isoformat(), Counter())[row["status"]] += 1
    graded = sum(outcomes[status] for status in GRADED_OUTCOMES)
    failed = sum(outcomes[status] for status in FAILED_OUTCOMES)
    return {"total": len(records), "graded": graded, "failed": failed, "outcomes": outcomes,
            "issues": [{"code": code, "count": count} for code, count in sorted(issues.items(), key=lambda item: (-item[1], item[0]))],
            "end_date": last.isoformat(), "interval": interval, "trend": [
                {"date": max(day, start.isoformat()) if start else day,
                 "graded": sum(count[status] for status in GRADED_OUTCOMES), "fulfilled": count["fulfilled"],
                 "misunderstood": count["misunderstood"], "partial": count["partial"]}
                for day, count in sorted(buckets.items())
            ]}


def register_business_dashboard(app, db):
    """仅通过已有 API 鉴权读取汇总和单轮原话。"""
    @app.get("/api/business-reviews/summary")
    def summary(range: ReviewRange = "all"):
        """返回同一窗口的指标和趋势。"""
        start = window(range)
        return summarize(cases(db, start), "day" if range == "7" else "week", start)

    @app.get("/api/business-reviews/cases")
    def review_cases(range: ReviewRange = "all", outcome: ReviewFilter = "failures",
                     issue: ReviewIssue | None = None, page: int = Query(1, ge=1)):
        """按结论和标签下钻，列表仅返回评审摘要。"""
        records = cases(db, window(range))
        allowed = FAILED_OUTCOMES if outcome == "failures" else {outcome}
        matches = [row for row in records if (outcome == "all" or row["status"] in allowed)
                   and (issue is None or issue in row["issues"])]
        offset = (page - 1) * PAGE_SIZE
        return {"total": len(matches), "page_size": PAGE_SIZE, "items": matches[offset:offset + PAGE_SIZE]}

    @app.get("/api/business-reviews/cases/{turn_id}")
    def detail(turn_id: str):
        """按轮次返回原话和最终回复，老记录无需调用链。"""
        records = cases(db, turn_id=turn_id)
        if not records:
            raise HTTPException(404, "这轮对话没有可查的业务评审记录")
        return records[0]
