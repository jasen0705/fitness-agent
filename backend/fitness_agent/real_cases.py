"""真人反馈、业务达成与自动评审分开记录。只在首次收录时固定公开证据，不向模型发送内容。"""
import json
import re
from collections import Counter
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, model_validator

from .db import now
from .models import StrictModel

KIND = "real_case_reviews"
Outcome = Literal["fulfilled", "partial", "misunderstood", "needs_clarification", "blocked_by_tool",
                  "insufficient_evidence"]
COMPARABLE = {"fulfilled", "partial", "misunderstood", "needs_clarification", "blocked_by_tool"}
Problem = Literal["off_topic", "context_mismatch", "missing_intent", "missing_write", "unsupported_claim",
                  "numeric_mismatch", "wrong_write", "duplicate_write", "unnecessary_question", "slow", "other"]
Cause = Literal["intent", "context", "planning", "tool_selection", "arguments", "tool_execution",
                "business", "generation", "reviewer", "fallback", "frontend", "grader"]


class Retest(StrictModel):
    """把复测结论绑定到另一条已收录回复的具体评价版本，不复制该轮对话。"""
    turn_id: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=1, max_length=36)
    status: Literal["passed", "failed", "unverified"]
    evidence: str = Field(min_length=1, max_length=600, pattern=r"\S")


class CaseReview(StrictModel):
    """评价与任务结果分别可选填，归因需要标出证据强度；空标签只用于撤销。"""
    label: Literal["good", "bad"] | None
    comment: str = Field(default="", max_length=1000)
    revision: str | None = Field(max_length=36)
    outcome: Outcome | None = None
    problem: Problem | None = None
    cause: Cause | None = None
    confirmed: bool = False
    expectation: str = Field(default="", max_length=600)
    retest: Retest | None = None

    @model_validator(mode="after")
    def check_cause(self):
        """已定位的根因需要人工填写依据，猜测不能计入确认统计。"""
        if self.confirmed and (not self.cause or not self.comment.strip()):
            raise ValueError("确认根因时请选择原因并填写依据")
        return self


def reviewable_turn(db, conn, turn_id):
    """只允许当前工作空间中已完成的真实对话进入案例库。"""
    turn = db.read(conn, "chat_turns", turn_id)
    if not turn or turn.get("deleted_at"):
        raise HTTPException(404, "原对话不存在或已删除")
    if turn.get("execution_mode") != "real_execution" or turn.get("status") != "completed":
        raise HTTPException(409, "仅可评审已完成的真实对话")
    return turn


def public_text(db, turn):
    """保留当时可见的答复和回执，不保存模型消息、原始附件或内部提示。"""
    from .conversation import public_turn

    card = public_turn(db, turn).get("card") or {}
    answer = "\n\n".join(item["text"] for item in [card, *card.get("cards", [])]
                         if item.get("text") and (item is card or item.get("type") in {"record_receipt", "record_feedback"}))
    return {"request": turn.get("text") or "", "answer": answer}


def case_evidence(db, conn, turn):
    """仅取该轮的观测白名单；历史链路已过期就留空，杜绝借用当前模型版本与耗时。"""
    from .engineering import run_detail

    detail = run_detail(db, turn)
    receipt = turn.get("attachment_record_result") or {}
    snapshot = {
        **public_text(db, turn), "captured_at": now(), "runtime_version": turn.get("runtime_version"),
        "events": [{k: event[k] for k in ("agent", "tool", "success", "duration_ms") if event.get(k) is not None}
                   for event in detail["events"] or []],
        "event_count": detail["event_count"], "quality": detail["quality"],
        "context": {k: len(detail["context"][k]) if isinstance(detail["context"].get(k), list) else None
                    for k in ("selected", "omitted_turn_ids", "runtime_omitted_turn_ids")},
        "receipt": {k: receipt[k] for k in ("write_status", "imported_sets", "skipped_sets", "excluded_items")
                    if isinstance(receipt.get(k), (int, str))},
        "observation": None,
    }
    if turn.get("trace_id"):
        trace = conn.execute("""SELECT version,summary,browser,sse FROM agent_observations
                                WHERE turn_id=? AND trace_id=? AND mode='real_execution'""",
                             (turn["id"], turn["trace_id"])).fetchone()
        if trace:
            summary = json.loads(trace["summary"])
            usage = summary.get("usage") or {}
            snapshot["observation"] = {
                "version": trace["version"], "models": summary.get("models", []),
                "duration_ms": summary.get("duration_ms"), "upstream_requests": summary.get("upstream_requests"),
                "browser_first_ms": json.loads(trace["browser"] or "{}").get("first_ms"),
                "sse_first_ms": json.loads(trace["sse"] or "{}").get("first_ms"),
                "usage": {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "cost")},
                "cost_estimated": summary.get("cost_estimated"),
            }
    return snapshot


def comparison(label, outcome, automatic):
    """只比较同口径的业务结果。单独的好差评只能作分歧线索。"""
    if outcome in COMPARABLE and automatic in COMPARABLE:
        return "agree" if outcome == automatic else "disagree"
    if not outcome and ((label == "bad" and automatic == "fulfilled")
                        or (label == "good" and automatic in {"misunderstood", "partial"})):
        return "signal"
    return "unknown"


def calibration(rows):
    """最新判定用于一致率，检出率只用揭晓前首次盲审明确标记的问题。"""
    counts = Counter(row["comparison"] for row in rows)
    first = [row for row in rows if row.get("blind_outcome") in COMPARABLE
             and row["automatic_status"] in COMPARABLE]
    problems = {"partial", "misunderstood"}
    positives = [row for row in first if row["blind_outcome"] in problems]
    matrix = {}
    for row in rows:
        if row["comparison"] in {"agree", "disagree"}:
            matrix.setdefault(row["outcome"], Counter())[row["automatic_status"]] += 1
    return {"total": len(rows), "paired": counts["agree"] + counts["disagree"], "agree": counts["agree"],
            "disagree": counts["disagree"], "signals": counts["signal"], "matrix": matrix,
            "confirmed_causes": Counter(row["cause"] for row in rows if row.get("cause") and row.get("confirmed")),
            "blind_paired": len(first),
            "blind_problems": len(positives),
            "blind_detected": sum(row["automatic_status"] in problems for row in positives),
            "blind_agree": sum(row["blind_outcome"] == row["automatic_status"] for row in first)}


# 列表、随机抽审共用筛选条件，无法通过猜测编号取回已删除的来源。
SOURCE = """
    FROM entities t LEFT JOIN entities r ON r.kind='real_case_reviews' AND r.id=t.id
    WHERE t.kind='chat_turns' AND json_extract(t.data,'$.status')='completed'
      AND json_extract(t.data,'$.execution_mode')='real_execution'
      AND NOT coalesce(json_extract(t.data,'$.deleted_at') != '',0)
"""


def register_real_cases(app, db, settings, *, business_cases=None):
    """沿用工作空间鉴权；新旧案例共用来源校验，保留原始自动判定。"""
    from .engineering import redact_credentials

    secrets = [getattr(settings, key) for key in type(settings).model_fields
               if ("api_key" in key or key == "access_token") and isinstance(getattr(settings, key), str)
               and getattr(settings, key)]

    def clean(text):
        """隐藏公开文本中混入的配置凭据、常见密钥和登录链接。"""
        return re.sub(r"(?i)(?:sk-[\w-]{8,}|bearer\s+[\w.-]{8,}|https?://[^\s]*[?#][^\s]*)",
                      "[已隐藏凭据]", redact_credentials(text, secrets))

    def preceding(conn, turn):
        """只读同一主题更早的两轮公开对话。删除前文随即生效，不随新案例重复存档。"""
        thread, session = turn.get("thread_id"), turn.get("session_id")
        if not (thread or session) or not turn.get("created_at"):
            return []
        rows = conn.execute("SELECT t.data " + SOURCE + """
            AND json_extract(t.data,'$.thread_id') IS ? AND json_extract(t.data,'$.session_id') IS ?
            AND julianday(json_extract(t.data,'$.created_at')) < julianday(?)
            ORDER BY julianday(json_extract(t.data,'$.created_at')) DESC, t.id DESC LIMIT 2
        """, (thread, session, turn["created_at"])).fetchall()
        return [{key: clean(value) for key, value in public_text(db, json.loads(row[0])).items()}
                for row in reversed(rows)]

    @app.get("/api/runs/{turn_id}/review")
    def review(turn_id: str, blind: bool = False, conversation: bool = False):
        """盲审请求不返回自动结论；旧标注在人工再次保存前保持历史状态。"""
        with db.connect() as conn:
            turn = reviewable_turn(db, conn, turn_id)
            saved = db.read(conn, KIND, turn_id)
            if blind and saved:
                raise HTTPException(409, "该回复已有人评，请重新抽取")
            history = preceding(conn, turn) if blind or conversation else []
        snapshot = (saved or {}).get("snapshot")
        text = snapshot or public_text(db, turn)
        auto = business_cases(db, turn_id=turn_id) if business_cases and not blind else []
        return {"request": clean(text["request"]), "answer": clean(text["answer"]), "review": saved, "history": history,
                "automatic": {"status": auto[0]["status"], "reason": clean(auto[0].get("reason") or "")} if auto else None}

    @app.put("/api/runs/{turn_id}/review")
    def save_review(turn_id: str, body: CaseReview, blind: bool = False):
        """改判保留首次快照，移除同时清除快照，原对话和自动评审不受影响。"""
        with db.transaction() as conn:
            turn = reviewable_turn(db, conn, turn_id)
            old = db.read(conn, KIND, turn_id)
            if (blind and old) or (old or {}).get("revision") != body.revision:
                raise HTTPException(409, "这条评价已在其他页面更新，请重新打开后再评审")
            if body.label is None:
                conn.execute("DELETE FROM entities WHERE kind=? AND id=?", (KIND, turn_id))
                return None
            snapshot = (old or {}).get("snapshot")
            if not snapshot:
                snapshot = case_evidence(db, conn, turn)
                for key in ("request", "answer"):
                    snapshot[key] = clean(snapshot[key])
                snapshot = redact_credentials(snapshot, secrets)
            row = {**{k: (old or {}).get(k) for k in ("outcome", "problem", "cause", "confirmed", "expectation")},
                   **body.model_dump(exclude_unset=True), "comment": clean(body.comment.strip()),
                   "revision": str(uuid4()), "updated_at": now(), "snapshot": snapshot}
            row["expectation"] = clean((row["expectation"] or "").strip())
            if body.retest:
                link = body.retest
                if not old or not row["expectation"] or row["expectation"] != old.get("expectation"):
                    raise HTTPException(409, "请先保存复测要求，再对照后续回复")
                target = reviewable_turn(db, conn, link.turn_id)
                later = conn.execute("SELECT julianday(?) > julianday(?)",
                                     (target.get("created_at"), turn.get("created_at"))).fetchone()[0]
                if not later or link.turn_id == turn_id:
                    raise HTTPException(422, "复测需要选择之后发生的另一条真实回复")
                other = db.read(conn, KIND, link.turn_id)
                if not other or not other.get("snapshot") or link.revision != other.get("revision"):
                    raise HTTPException(409, "对照回复已移除或修订，请刷新后重新核对")
                row["retest"]["evidence"] = clean(link.evidence.strip())
            elif ("retest" not in body.model_fields_set and old and old.get("retest")
                  and row["expectation"] == old.get("expectation")):
                row["retest"] = old["retest"]
            # 只统计由盲审入口首次提交的结果，揭示自动结论后的修订只影响当前评价。
            if blind:
                row["blind_outcome"] = body.outcome
            elif old and "blind_outcome" in old:
                row["blind_outcome"] = old["blind_outcome"]
            if "confirmed" not in body.model_fields_set and (not row["cause"] or not row["comment"]
                                                             or row["cause"] != (old or {}).get("cause")):
                row["confirmed"] = False
            return db.write(conn, KIND, turn_id, row)

    @app.get("/api/evaluations/real-cases/sample")
    def sample():
        """从尚未标注的真实对话等概率抽一轮，抽取本身不写库。"""
        with db.connect() as conn:
            row = conn.execute("SELECT t.id " + SOURCE + " AND r.id IS NULL ORDER BY random() LIMIT 1").fetchone()
        return {"turn_id": row[0] if row else None}

    @app.get("/api/evaluations/real-cases")
    def real_cases(overview: bool = False, stats_only: bool = False):
        """首页只发聚合数字，打开案例库才加载评价摘要和原话预览。"""
        with db.connect() as conn:
            if stats_only:
                ratings = conn.execute("""
                    SELECT r.id, json_extract(r.data,'$.label'), json_extract(r.data,'$.outcome'),
                           json_extract(r.data,'$.blind_outcome'), json_extract(r.data,'$.cause'),
                           json_extract(r.data,'$.confirmed')
                """ + SOURCE + " AND r.id IS NOT NULL").fetchall()
                automatic = {item["turn_id"]: item["status"] for item in business_cases(db)} if business_cases and ratings else {}
                return calibration([{"outcome": outcome, "blind_outcome": blind, "automatic_status": automatic.get(key),
                                     "comparison": comparison(label, outcome, automatic.get(key)),
                                     "cause": cause, "confirmed": confirmed}
                                    for key, label, outcome, blind, cause, confirmed in ratings])
            rows = conn.execute("""
                SELECT r.id, json_remove(r.data,'$.snapshot'),
                       substr(coalesce(json_extract(r.data,'$.snapshot.request'),json_extract(t.data,'$.text')),1,160),
                       json_extract(t.data,'$.created_at'),json_extract(r.data,'$.snapshot.captured_at')
            """ + SOURCE + """ AND r.id IS NOT NULL
              ORDER BY json_extract(r.data,'$.updated_at') DESC, r.id""").fetchall()
        automatic = {item["turn_id"]: item["status"] for item in business_cases(db)} if business_cases and rows else {}
        items = []
        for identity, data, text, created_at, captured in rows:
            fields = json.loads(data)
            verdict = automatic.get(identity)
            items.append({"turn_id": identity, "request": clean(text or ""), "created_at": created_at,
                          **fields, "snapshot_at": captured, "automatic_status": verdict,
                          "comparison": comparison(fields["label"], fields.get("outcome"), verdict)})
        revisions = {item["turn_id"]: item["revision"] for item in items}
        for item in items:
            if link := item.get("retest"):
                item["retest_status"] = (link["status"] if revisions.get(link["turn_id"]) == link["revision"]
                                         else "stale")
        return {"items": items, "calibration": calibration(items)} if overview else items
