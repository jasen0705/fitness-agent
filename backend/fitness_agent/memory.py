"""用户原话记忆：候选采用后进入有效范围，界面或 Agent 可执行采用与撤销。"""
import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, StrictBool, model_validator

from .chat_threads import context_key, validate_thread
from .db import encode, now
from .models import StrictModel

MemoryScope = Literal["session", "stage", "long_term"]
MemoryStatus = Literal["pending", "active", "revoked", "rejected", "expired"]


class MemoryProposal(StrictModel):
    """内容和引用均保留用户原话；阶段必须有日期上界，替换也需重新确认。"""
    content: str = Field(min_length=1, max_length=300)
    source_quote: str = Field(min_length=1, max_length=300)
    scope: MemoryScope
    expires_on: date | None = None
    replaces_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_scope(self):
        """拒绝猜测摘要和无期限阶段；临时范围的当天上界由服务端绑定。"""
        if not self.content.strip() or self.content != self.source_quote:
            raise ValueError("记忆内容必须与用户原文引用完全一致，不能推断或改写")
        if self.scope == "stage" and self.expires_on is None:
            raise ValueError("阶段记忆必须指定结束日期")
        if self.scope == "long_term" and self.expires_on is not None:
            raise ValueError("长期记忆不设置结束日期；有限期限请选阶段范围")
        return self


class MemoryQuery(StrictModel):
    """只查当前上下文有效记忆，关键词和返回上限限制无关内容上传。"""
    query: str = Field(default="", max_length=200)
    scope: MemoryScope | None = None
    limit: int = Field(default=20, ge=1, le=100)


class MemoryPlanningEdit(StrictModel):
    """仅本人可设用途与阶段维持；省略维持字段保留原设置，版本防止旧页面覆盖。"""
    revision: int = Field(ge=0, strict=True)
    use_for_planning: StrictBool
    maintain_load: StrictBool | None = None


def _today():
    """使用上海本地日期判断有效期，不受运行主机时区影响。"""
    return datetime.now(timezone(timedelta(hours=8))).date()


def _context(body):
    """从当前用户消息绑定训练会话或普通主题，不接收模型指定上下文。"""
    kind, identity = context_key(body.session_id, body.thread_id)
    return {"kind": kind, "id": identity}


def _public(db, row, conn=None):
    """派生过期显示状态，原始四状态仍保存以便追溯和幂等操作。"""
    result = {**row, "use_for_planning": row.get("use_for_planning") is not False,
              "planning_revision": row.get("planning_revision", 0)}
    expired = bool(row.get("expires_on") and row["expires_on"] < _today().isoformat())
    if row["scope"] == "session" and row["context"]["kind"] == "training":
        session = (db.read(conn, "sessions", row["context"]["id"]) if conn is not None
                   else db.get("sessions", row["context"]["id"]))
        expired = expired or not session or session.get("status") != "active" or bool(session.get("deleted_at"))
    if expired and row["status"] in {"pending", "active"}:
        result.update(status="expired", stored_status=row["status"])
    return result


def propose_memory(db, body, args, key):
    """绑定当前用户原文提出幂等候选；工具重试和重复调用均不会直接生效。"""
    args = MemoryProposal.model_validate(args)
    if getattr(body, "role", "user") != "user" or args.source_quote not in body.text:
        raise HTTPException(422, "记忆引用必须来自本次用户原文，不能引用助手结论")
    validate_thread(db, body.session_id, body.thread_id)
    today = _today()
    payload = args.model_dump(mode="json")
    payload.update(context=_context(body), source={"role": "user", "request_id": body.request_id,
                   "text": body.text, "session_id": body.session_id, "thread_id": body.thread_id})
    identity = "memory-" + hashlib.sha256(encode(payload).encode()).hexdigest()[:32]
    with db.transaction() as conn:
        previous = db.read(conn, "memory_keys", key)
        if previous and previous["id"] != identity:
            raise HTTPException(409, "此请求编号已用于不同记忆候选")
        row = db.read(conn, "memories", identity)
        if row is None:
            if args.scope == "session":
                if args.expires_on not in (None, today):
                    raise HTTPException(422, "当次记忆仅在今天及当前会话或主题内有效")
                payload["expires_on"] = today.isoformat()
            if payload["expires_on"] and payload["expires_on"] < today.isoformat():
                raise HTTPException(422, "记忆结束日期已过期")
            if args.scope == "session" and body.session_id:
                session = db.read(conn, "sessions", body.session_id)
                if not session or session.get("status") != "active" or session.get("deleted_at"):
                    raise HTTPException(409, "当前训练已结束，不能保存当次记忆")
            if args.replaces_id:
                old = db.read(conn, "memories", args.replaces_id)
                if not old or _public(db, old, conn)["status"] != "active":
                    raise HTTPException(409, "只能替换仍有效的已确认记忆")
            timestamp = now()
            row = {"id": identity, **payload, "status": "pending", "created_at": timestamp,
                   "updated_at": timestamp}
            db.write(conn, "memories", identity, row)
        db.write(conn, "memory_keys", key, {"id": identity})
    return _public(db, row)


def list_memories(db, status: MemoryStatus | None = None, *, connection=None):
    """保留候选、撤销和来源；传入连接时连同训练会话状态复用同一快照。"""
    if status not in (None, "pending", "active", "revoked", "rejected", "expired"):
        raise HTTPException(422, "未知记忆状态")
    rows = [_public(db, row, connection) for row in db.list("memories", connection=connection)]
    return sorted((row for row in rows if status is None or row["status"] == status),
                  key=lambda row: row["created_at"], reverse=True)


def active_memories(db, body, args=None, *, connection=None, planning_only=False):
    """按快照筛选有效原话；安排用途在截取上限前过滤，参考记忆仍可显式检索。"""
    args = MemoryQuery.model_validate(args or {})
    context = _context(body)
    rows = [row for row in list_memories(db, "active", connection=connection)
            if (row["scope"] != "session" or row["context"] == context)
            and (not planning_only or row["use_for_planning"])
            and (args.scope is None or row["scope"] == args.scope)
            and args.query.casefold() in row["content"].casefold()]
    fields = ("id", "content", "source_quote", "scope", "expires_on", "status", "updated_at", "context", "use_for_planning", "planning_revision")
    return [{**{field: row[field] for field in fields},
             **({"maintain_load": True} if row.get("maintain_load") is True else {}),
             "source": {field: row["source"][field] for field in ("role", "request_id", "session_id", "thread_id")}}
            for row in rows[:args.limit]]


def memory_context(db, body, *, connection=None):
    """初始上下文最多带一百条参与安排的记忆；参考资料留给按需检索，不清除约束缺口。"""
    context = _context(body)
    total = sum(row["use_for_planning"] and (row["scope"] != "session" or row["context"] == context)
                for row in list_memories(db, "active", connection=connection))
    rows = active_memories(db, body, {"limit": 100}, connection=connection, planning_only=True)
    result = {"memories": rows}
    if total > len(rows):
        result["memory_coverage"] = {"included": len(rows), "total": total, "truncated": True,
            "notice": "有效记忆超出初始上下文上限，按当前任务检索相关记忆；不可声称全部约束已覆盖。"}
    return result


def set_memory_planning_use(db, identity, body):
    """本人设置用途与阶段维持并保留审计；参考用途关闭维持，不改原话或身体记录。"""
    body = MemoryPlanningEdit.model_validate(body)
    with db.transaction() as conn:
        row = db.read(conn, "memories", identity)
        if row is None:
            raise HTTPException(404, "记忆不存在")
        current = _public(db, row, conn)
        if current["status"] != "active" or current["planning_revision"] != body.revision:
            raise HTTPException(409, "记忆状态或用途已变化，请刷新后操作")
        maintain = current.get("maintain_load", False) if body.maintain_load is None else body.maintain_load
        maintain = maintain if body.use_for_planning else False
        if body.maintain_load is True and (row["scope"] != "stage" or not body.use_for_planning):
            raise HTTPException(422, "维持负荷只能由本人用于参与安排且有结束日期的阶段记忆")
        if current["use_for_planning"] == body.use_for_planning and current.get("maintain_load", False) == maintain:
            return current
        timestamp = now()
        row.update(use_for_planning=body.use_for_planning, planning_revision=body.revision + 1, updated_at=timestamp)
        if maintain or "maintain_load" in row:
            row["maintain_load"] = maintain
        db.write(conn, "memories", identity, row)
        db.write(conn, "memory_planning_revisions", f"{identity}:{body.revision + 1}",
                 {"memory_id": identity, "revision": body.revision + 1, "actor": "user",
                  "before": current["use_for_planning"], "after": body.use_for_planning,
                  "before_maintain_load": current.get("maintain_load", False), "after_maintain_load": maintain, "at": timestamp})
    return _public(db, row)


def _change_status(db, identity, status):
    """人工操作在同一事务中转换状态和替换旧记忆，失败不留下半完成状态。"""
    with db.transaction() as conn:
        row = db.read(conn, "memories", identity)
        if row is None:
            raise HTTPException(404, "记忆不存在")
        if row["status"] == status:
            return _public(db, row, conn)
        expected = "active" if status == "revoked" else "pending"
        if row["status"] != expected:
            raise HTTPException(409, "记忆状态已变化，请刷新后操作")
        if status == "active" and _public(db, row, conn)["status"] == "expired":
            raise HTTPException(409, "记忆候选已过期，请重新提出")
        timestamp = now()
        if status == "active" and row.get("replaces_id"):
            old = db.read(conn, "memories", row["replaces_id"])
            if not old or _public(db, old, conn)["status"] != "active":
                raise HTTPException(409, "原记忆已变化，请重新提出替换候选")
            old.update(status="revoked", replaced_by=identity, updated_at=timestamp)
            db.write(conn, "memories", old["id"], old)
        row.update(status=status, updated_at=timestamp)
        db.write(conn, "memories", identity, row)
    return _public(db, row)


def confirm_memory(db, identity):
    """仅供用户确认 API 调用；Agent 工具不能自动激活候选。"""
    return _change_status(db, identity, "active")


def reject_memory(db, identity):
    """用户可以拒绝待确认候选，保留原话出处且不影响旧有效记忆。"""
    return _change_status(db, identity, "rejected")


def revoke_memory(db, identity):
    """用户撤销已确认记忆，后续上下文不再引用；出处仍供管理页追溯。"""
    return _change_status(db, identity, "revoked")
