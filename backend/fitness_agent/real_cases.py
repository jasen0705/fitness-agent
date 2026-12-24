"""真人对话的人工标注。只保存标注和轮次引用，不复制聊天内容或改动自动判卷。"""
import json
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field

from .db import now
from .models import StrictModel

KIND = "real_case_reviews"


class CaseReview(StrictModel):
    """空标签表示撤销收录，版本来自上次读取，避免手机和电脑互相覆盖。"""
    label: Literal["good", "bad"] | None
    comment: str = Field(default="", max_length=1000)
    revision: str | None = Field(max_length=36)


def reviewable_turn(db, conn, turn_id):
    """只允许当前工作空间中已完成的真实对话进入案例库。"""
    turn = db.read(conn, "chat_turns", turn_id)
    if not turn or turn.get("deleted_at"):
        raise HTTPException(404, "原对话不存在或已删除")
    if turn.get("execution_mode") != "real_execution" or turn.get("status") != "completed":
        raise HTTPException(409, "仅可评审已完成的真实对话")
    return turn


def register_real_cases(app, db, settings, *, business_cases=None):
    """沿用工作空间鉴权；人工判断与业务评审分别读取，不互相覆盖。"""
    from .conversation import public_turn
    from .engineering import redact_credentials

    secrets = [getattr(settings, key) for key in type(settings).model_fields
               if ("api_key" in key or key == "access_token") and isinstance(getattr(settings, key), str)
               and getattr(settings, key)]

    @app.get("/api/runs/{turn_id}/review")
    def review(turn_id: str):
        """复用聊天的公开回复和记录回执，避免泄露内部模型消息。"""
        with db.connect() as conn:
            turn = reviewable_turn(db, conn, turn_id)
            saved = db.read(conn, KIND, turn_id)
        card = public_turn(db, turn).get("card") or {}
        answer = "\n\n".join(item["text"] for item in [card, *card.get("cards", [])]
                             if item.get("text") and (item is card or item.get("type") in {"record_receipt", "record_feedback"}))
        auto = business_cases(db, turn_id=turn_id) if business_cases else []
        return redact_credentials({"request": turn.get("text", ""), "answer": answer, "review": saved,
                                   "automatic": {key: auto[0].get(key) for key in ("status", "reason")} if auto else None}, secrets)

    @app.put("/api/runs/{turn_id}/review")
    def save_review(turn_id: str, body: CaseReview):
        """单轮唯一，改判更新原条目，移除只删除标注。"""
        with db.transaction() as conn:
            reviewable_turn(db, conn, turn_id)
            old = db.read(conn, KIND, turn_id)
            if (old or {}).get("revision") != body.revision:
                raise HTTPException(409, "这条评价已在其他页面更新，请重新打开后再评审")
            if body.label is None:
                conn.execute("DELETE FROM entities WHERE kind=? AND id=?", (KIND, turn_id))
                return None
            row = {"label": body.label, "comment": redact_credentials(body.comment.strip(), secrets),
                   "revision": str(uuid4()), "updated_at": now()}
            return db.write(conn, KIND, turn_id, row)

    @app.get("/api/evaluations/real-cases")
    def real_cases():
        """按最近评价排序，只读已收录且来源仍有效的轮次摘要。"""
        with db.connect() as conn:
            rows = conn.execute("""
                SELECT r.id, r.data, substr(json_extract(t.data,'$.text'),1,160), json_extract(t.data,'$.created_at')
                  FROM entities r JOIN entities t ON t.kind='chat_turns' AND t.id=r.id
                 WHERE r.kind=? AND json_extract(t.data,'$.status')='completed'
                   AND json_extract(t.data,'$.execution_mode')='real_execution'
                   AND NOT coalesce(json_extract(t.data,'$.deleted_at') != '',0)
                 ORDER BY json_extract(r.data,'$.updated_at') DESC, r.id
            """, (KIND,))
            return [{"turn_id": identity, "request": redact_credentials(text or "", secrets),
                     "created_at": created_at, **json.loads(data)} for identity, data, text, created_at in rows]
