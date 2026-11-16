"""用户管理实际记录：整次训练可恢复删除，单组移入独立存档后不参与统计。"""
import json

from fastapi import HTTPException

from .db import now
from .domain import next_training_index, uid
from .training_sheets import Revision


def checked_session(db, conn, identity, revision, allow_deleted=False):
    """锁内核对训练版本，避免删除与记组、确认或另一页面的编辑互相覆盖。"""
    session = db.read(conn, "sessions", identity)
    if not session:
        raise HTTPException(404, "训练记录不存在")
    if session.get("deleted_at") and not allow_deleted:
        raise HTTPException(409, "训练记录已删除，请先恢复")
    if session.get("revision", 1) != revision:
        raise HTTPException(409, "训练记录已变化，请刷新后重试")
    return session


def set_event(db, conn, session, row, operation):
    """删除或恢复后同步进度并保存审计；删除组的旧撤销事件不得重新带回该组。"""
    session["revision"] = session.get("revision", 1) + 1
    session["undo_stack"] = [event for event in session.get("undo_stack", []) if event["row_id"] != row["id"]]
    if session["status"] == "active" and session.get("setup"):
        records = [json.loads(record[0]) for record in conn.execute("SELECT data FROM entities WHERE kind='sets'")]
        completed = {(record["item_id"], record["set_index"]) for record in records if record["session_id"] == session["id"]}
        plan = db.read(conn, "session_plans", session["id"])
        session["active_index"] = next_training_index(plan, session, completed)
    db.write(conn, "sessions", session["id"], session)
    identity = uid()
    db.write(conn, "training_events", identity, {"id": identity, "type": operation, "session_id": session["id"], "record": row, "at": now()})


def register_records(app, db):
    """删除和恢复只提供给用户界面，不加入模型的工具权限。"""

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: str, body: Revision):
        """整次训练软删除并冻结执行单，实际组与来源仍保存以供恢复。"""
        with db.transaction() as conn:
            existing = db.read(conn, "sessions", session_id)
            if existing and existing.get("deleted_at"):
                return existing
            session = checked_session(db, conn, session_id, body.revision)
            session.update(deleted_at=now(), deleted_status=session["status"], status="deleted",
                           revision=session.get("revision", 1) + 1)
            db.write(conn, "sessions", session_id, session)
            if session.get("sheet_id"):
                sheet = db.read(conn, "sheets", session["sheet_id"])
                sheet.update(deleted_at=session["deleted_at"], deleted_status=sheet["status"], status="deleted",
                             revision=sheet["revision"] + 1)
                db.write(conn, "sheets", sheet["id"], sheet)
        return session

    @app.post("/api/sessions/{session_id}/restore")
    def restore_session(session_id: str, body: Revision):
        """恢复原有完成状态与执行快照，不创建另一场训练或重复实际组。"""
        with db.transaction() as conn:
            existing = db.read(conn, "sessions", session_id)
            if existing and not existing.get("deleted_at"):
                return existing
            session = checked_session(db, conn, session_id, body.revision, allow_deleted=True)
            session.update(status=session.pop("deleted_status"), deleted_at=None,
                           revision=session.get("revision", 1) + 1)
            db.write(conn, "sessions", session_id, session)
            if session.get("sheet_id"):
                sheet = db.read(conn, "sheets", session["sheet_id"])
                sheet.update(status=sheet.pop("deleted_status"), deleted_at=None, revision=sheet["revision"] + 1)
                db.write(conn, "sheets", sheet["id"], sheet)
        return session

    @app.delete("/api/sessions/{session_id}/records/{item_id}/{set_index}")
    def delete_set(session_id: str, item_id: str, set_index: int, body: Revision):
        """按实际组身份删除，移动到存档；原计划、预设及其他组均不改变。"""
        key = f"{session_id}:{item_id}:{set_index}"
        with db.transaction() as conn:
            row = db.read(conn, "sets", key)
            archived = db.read(conn, "deleted_sets", key)
            if not row and archived and archived.get("deleted_from_revision") == body.revision:
                session = db.read(conn, "sessions", session_id)
                if session and not session.get("deleted_at"):
                    return session
            session = checked_session(db, conn, session_id, body.revision)
            if not row:
                raise HTTPException(404, "这一组没有实际记录")
            db.write(conn, "deleted_sets", key, {**row, "deleted_at": now(), "deleted_from_revision": body.revision})
            conn.execute("DELETE FROM entities WHERE kind='sets' AND id=?", (key,))
            set_event(db, conn, session, row, "delete_set")
        return session

    @app.post("/api/sessions/{session_id}/records/{item_id}/{set_index}/restore")
    def restore_set(session_id: str, item_id: str, set_index: int, body: Revision):
        """恢复原始实际组；同位置已重新记录时拒绝覆盖，保留两份来源的界限。"""
        key = f"{session_id}:{item_id}:{set_index}"
        with db.transaction() as conn:
            row = db.read(conn, "deleted_sets", key)
            current = db.read(conn, "sets", key)
            if not row and current:
                session = db.read(conn, "sessions", session_id)
                if session and not session.get("deleted_at"):
                    return session
            session = checked_session(db, conn, session_id, body.revision)
            if not row:
                raise HTTPException(404, "没有可恢复的记录")
            if current:
                raise HTTPException(409, "这一组已经重新记录，不能覆盖新记录")
            restored = {key: value for key, value in row.items() if key not in {"deleted_at", "deleted_from_revision"}}
            restored["updated_at"] = now()
            db.write(conn, "sets", key, restored)
            conn.execute("DELETE FROM entities WHERE kind='deleted_sets' AND id=?", (key,))
            set_event(db, conn, session, restored, "restore_set")
        return session
