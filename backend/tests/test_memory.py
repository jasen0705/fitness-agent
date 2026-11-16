"""记忆验收：原话出处、人工确认、期限隔离、原子替换和重试幂等。"""
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from fitness_agent import memory
from fitness_agent.db import Database
from fitness_agent.memory import (
    MemoryProposal,
    active_memories,
    confirm_memory,
    list_memories,
    propose_memory,
    reject_memory,
    revoke_memory,
)


@pytest.fixture
def db(tmp_path, monkeypatch):
    """只写临时数据库并固定上海日期，不接触正式个人资料和付费模型。"""
    monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 4))
    database = Database(tmp_path / "memory.db")
    for identity in ("topic-one", "topic-two"):
        database.put("chat_threads", identity, {"id": identity})
    database.put("sessions", "training-one", {"id": "training-one", "status": "active"})
    return database


def message(text="我长期不喜欢跑步", request_id="memory-request-one", thread_id="topic-one", session_id=None):
    """模拟真实用户 Message 的字段，兼容管理页手动保存原话的入口。"""
    return SimpleNamespace(text=text, request_id=request_id,
                           thread_id=None if session_id else thread_id, session_id=session_id)


def candidate(db, body=None, key="proposal-one", scope="long_term", content="长期不喜欢跑步", **fields):
    """各场景通过相同候选入口保存原话，不直接写记忆实体。"""
    body = body or message()
    return propose_memory(db, body, {"content": content, "source_quote": content,
                                    "scope": scope, **fields}, key)


def test_pending_confirmation_provenance_and_restart(db):
    """原话候选不生效，人工确认及重启后保留来源，撤销后不再供模型读取。"""
    body = message()
    row = candidate(db, body)
    assert row["status"] == "pending" and active_memories(db, body) == []
    assert row["source"] == {"role": "user", "text": body.text, "request_id": body.request_id,
                              "session_id": None, "thread_id": "topic-one"}
    active = confirm_memory(db, row["id"])
    assert confirm_memory(db, row["id"]) == active
    reopened = Database(db.path)
    visible = active_memories(reopened, message(thread_id="topic-two"))[0]
    assert visible["id"] == active["id"] and visible["source"]["request_id"] == body.request_id
    assert "text" not in visible["source"] and "created_at" not in visible
    assert list_memories(reopened, "active")[0]["source"]["text"] == body.text
    revoked = revoke_memory(reopened, row["id"])
    assert revoke_memory(db, row["id"]) == revoked
    assert revoked["source"] == row["source"] and active_memories(db, body) == []


def test_proposals_require_user_substring_and_explicit_scope(db):
    """助手总结、猜测偏好、空白、无期限阶段和长期期限均不能成为候选。"""
    with pytest.raises(HTTPException) as failure:
        candidate(db, content="不喜欢深蹲")
    assert failure.value.status_code == 422 and list_memories(db) == []
    body = message()
    body.role = "assistant"
    with pytest.raises(HTTPException):
        candidate(db, body)
    for fields in ({"content": "讨厌有氧"}, {"content": " ", "source_quote": " "},
                   {"scope": "stage"}, {"expires_on": "2026-10-05"}, {"unexpected": "assistant"}):
        with pytest.raises(ValidationError):
            MemoryProposal.model_validate({"content": "长期不喜欢跑步", "source_quote": "长期不喜欢跑步",
                                           "scope": "long_term", **fields})
    with pytest.raises(HTTPException):
        candidate(db, scope="stage", expires_on="2026-10-03")
    assert not list_memories(db) and not db.cost_history()


def test_retry_deduplicates_same_source_even_with_another_tool_key(db, monkeypatch):
    """同源等价候选在不同工具调用中去重，跨日期重试仍返回原过期候选。"""
    body = message(text="今天轻一点")
    row = candidate(db, body, scope="session", content="今天轻一点")
    assert candidate(db, body, key="second-tool-call", scope="session", content="今天轻一点") == row
    assert len(list_memories(db)) == 1
    with pytest.raises(HTTPException) as failure:
        candidate(db, body, content="今天轻一点")
    assert failure.value.status_code == 409
    monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 5))
    replay = candidate(db, body, scope="session", content="今天轻一点")
    assert replay["id"] == row["id"] and replay["status"] == "expired"
    assert replay["stored_status"] == "pending"
    with pytest.raises(HTTPException) as failure:
        confirm_memory(db, row["id"])
    assert failure.value.status_code == 409


def test_session_memory_is_scoped_and_ends_with_day_or_training(db, monkeypatch):
    """临时偏好只绑定当日主题或活跃训练，不能跨主题、跨日或跟随下次训练。"""
    topic = message(text="今天轻一点")
    row = candidate(db, topic, scope="session", content="今天轻一点")
    confirm_memory(db, row["id"])
    assert row["expires_on"] == "2026-10-04"
    assert len(active_memories(db, topic)) == 1
    assert active_memories(db, message(thread_id="topic-two")) == []
    training = message(text="今天不用递减组", session_id="training-one", request_id="training-memory-request")
    training_row = candidate(db, training, key="training-memory", scope="session", content="今天不用递减组")
    confirm_memory(db, training_row["id"])
    assert len(active_memories(db, training)) == 1
    db.update("sessions", "training-one", status="completed")
    assert active_memories(db, training) == []
    assert len(list_memories(db, "expired")) == 1
    monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 5))
    assert active_memories(db, topic) == [] and len(list_memories(db, "expired")) == 2


def test_stage_expiry_and_query_filter_leave_long_term_available(db, monkeypatch):
    """阶段偏好在明确上界当天有效；到期后仍可读取长期偏好及其原始来源。"""
    stage = candidate(db, message(text="这两周每次最多四十分钟", request_id="stage-memory-request"),
                      key="stage-memory", scope="stage", content="这两周每次最多四十分钟", expires_on="2026-10-18")
    confirm_memory(db, stage["id"])
    long_term = candidate(db)
    confirm_memory(db, long_term["id"])
    query_body = message(thread_id="topic-two")
    monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 18))
    assert len(active_memories(db, query_body)) == 2
    assert [row["id"] for row in active_memories(db, query_body, {"scope": "stage", "query": "四十"})] == [stage["id"]]
    monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 19))
    assert [row["id"] for row in active_memories(db, query_body)] == [long_term["id"]]
    assert list_memories(db, "expired")[0]["id"] == stage["id"]


def test_replacement_is_atomic_and_history_cannot_be_reactivated(db):
    """替换确认前旧记忆有效，确认时原子撤销；旧候选竞争失败不覆盖新偏好。"""
    old = candidate(db)
    confirm_memory(db, old["id"])
    update = message(text="现在我喜欢跑步", request_id="replacement-memory-request")
    replacement = candidate(db, update, key="replacement-one", content="现在我喜欢跑步", replaces_id=old["id"])
    other = candidate(db, message(text="现在只跑两公里", request_id="competing-memory-request"),
                      key="replacement-two", content="现在只跑两公里", replaces_id=old["id"])
    assert [row["id"] for row in active_memories(db, update)] == [old["id"]]
    changed = confirm_memory(db, replacement["id"])
    assert changed["replaces_id"] == old["id"]
    assert db.get("memories", old["id"])["replaced_by"] == changed["id"]
    assert db.get("memories", old["id"])["source"] == old["source"]
    with pytest.raises(HTTPException):
        confirm_memory(db, other["id"])
    assert db.get("memories", other["id"])["status"] == "pending"
    assert [row["id"] for row in active_memories(db, update)] == [changed["id"]]
    rejected = reject_memory(db, other["id"])
    assert reject_memory(db, other["id"]) == rejected
    for identity in (old["id"], other["id"]):
        with pytest.raises(HTTPException):
            confirm_memory(db, identity)
    with pytest.raises(HTTPException):
        reject_memory(db, changed["id"])


@pytest.mark.parametrize("scope", ["stage", "session"])
def test_expired_active_cannot_be_replaced_or_confirm_old_replacement(db, monkeypatch, scope):
    """期限或训练结束使旧记忆失效，既不能新提替换也不能确认先前替换。"""
    body = message(text="今天轻一点", session_id="training-one" if scope == "session" else None)
    fields = {"expires_on": "2026-10-04"} if scope == "stage" else {}
    old = candidate(db, body, scope=scope, content="今天轻一点", **fields)
    confirm_memory(db, old["id"])
    update = message(text="以后正常训练", request_id="replacement-memory-request")
    replacement = candidate(db, update, key="replace-before-expiry", content="以后正常训练", replaces_id=old["id"])
    if scope == "stage":
        monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 5))
    else:
        db.update("sessions", "training-one", status="completed")
    with pytest.raises(HTTPException) as failure:
        candidate(db, update, key="replace-after-expiry", content="以后正常训练", replaces_id=old["id"], scope="stage", expires_on="2026-10-18")
    assert failure.value.status_code == 409
    with pytest.raises(HTTPException) as failure:
        confirm_memory(db, replacement["id"])
    assert failure.value.status_code == 409
    assert db.get("memories", replacement["id"])["status"] == "pending"
    assert db.get("memories", old["id"])["status"] == "active"
    assert "replaced_by" not in db.get("memories", old["id"])


def test_failed_replacement_write_rolls_back_both_status_changes(db, monkeypatch):
    """撤销旧记忆后新记忆写入失败，事务回滚后旧记忆仍是唯一有效项。"""
    old = candidate(db)
    confirm_memory(db, old["id"])
    update = message(text="现在我喜欢跑步", request_id="replacement-memory-request")
    replacement = candidate(db, update, key="replace-failure", content="现在我喜欢跑步", replaces_id=old["id"])
    original_write = db.write

    def fail_new_memory(conn, kind, identity, data):
        """模拟仅在新记忆激活写入时发生数据库异常。"""
        if kind == "memories" and identity == replacement["id"] and data["status"] == "active":
            raise RuntimeError("simulated write failure")
        return original_write(conn, kind, identity, data)

    monkeypatch.setattr(db, "write", fail_new_memory)
    with pytest.raises(RuntimeError, match="simulated write failure"):
        confirm_memory(db, replacement["id"])
    assert db.get("memories", replacement["id"])["status"] == "pending"
    assert db.get("memories", old["id"])["status"] == "active"
    assert "replaced_by" not in db.get("memories", old["id"])
    assert [row["id"] for row in active_memories(db, update)] == [old["id"]]
