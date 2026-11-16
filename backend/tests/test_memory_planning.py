"""本人用途选择：参考记忆按需检索，安排约束和身体资料仍独立核对。"""
from copy import deepcopy

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_memory import candidate as memory_candidate
from test_memory import db as memory_fixture
from test_memory import message
from test_training_progression import candidate, ready, setup_progression

from fitness_agent.agent_tools import CATALOG, AgentTools
from fitness_agent.memory import (
    MemoryPlanningEdit,
    MemoryProposal,
    active_memories,
    confirm_memory,
    memory_context,
    revoke_memory,
    set_memory_planning_use,
)

app = conversation_app
client = conversation_client
memory_db = memory_fixture


def seed_memories(db, count, *, planning=True):
    """批量合成已确认长期原话，用于超过上限的真实查询与评估，不写正式库。"""
    with db.transaction() as conn:
        for n in range(count):
            identity = f"reference-{n}"
            db.write(conn, "memories", identity, {"id": identity, "content": f"历史参考备注{n}",
                "source_quote": f"历史参考备注{n}", "scope": "long_term", "status": "active",
                "created_at": f"2026-10-01T00:{n // 60:02d}:{n % 60:02d}Z", "updated_at": "2026-10-01",
                "context": None, "expires_on": None, "use_for_planning": planning,
                "source": {"role": "user", "text": f"历史参考备注{n}", "request_id": f"source-{n}",
                    "session_id": None, "thread_id": None}})


def test_legacy_default_reference_retrieval_and_audit(memory_db):
    """旧记录默认参与核对；本人改用途后原话可检索、来源保留、版本和审计持久化。"""
    db = memory_db
    row = memory_candidate(db)
    active = confirm_memory(db, row["id"])
    assert active["use_for_planning"] and active["planning_revision"] == 0
    changed = set_memory_planning_use(db, row["id"], {"revision": 0, "use_for_planning": False})
    assert not changed["use_for_planning"] and changed["planning_revision"] == 1
    assert changed["source"] == active["source"] and changed["content"] == active["content"]
    assert memory_context(db, message())["memories"] == []
    assert active_memories(db, message(), {"query": "不喜欢跑步"})[0]["id"] == row["id"]
    assert db.get("memory_planning_revisions", row["id"] + ":1")["before"] is True
    assert set_memory_planning_use(db, row["id"], {"revision": 1, "use_for_planning": False}) == changed
    with pytest.raises(HTTPException) as error:
        set_memory_planning_use(db, row["id"], {"revision": 0, "use_for_planning": True})
    assert error.value.status_code == 409
    restored = set_memory_planning_use(db, row["id"], {"revision": 1, "use_for_planning": True})
    assert memory_context(db, message())["memories"][0]["planning_revision"] == 2
    assert restored["use_for_planning"] and len(db.list("memory_planning_revisions")) == 2
    revoke_memory(db, row["id"])
    assert active_memories(db, message()) == []
    with pytest.raises(HTTPException):
        set_memory_planning_use(db, row["id"], {"revision": 2, "use_for_planning": False})


def test_model_cannot_select_reference_purpose_or_use_write_tool(memory_db):
    """模型候选严格拒绝用途字段，也不能调用本人用途写接口对应工具。"""
    with pytest.raises(ValidationError):
        MemoryProposal.model_validate({"content": "原话", "source_quote": "原话", "scope": "long_term", "use_for_planning": False})
    for patch in ({"revision": True, "use_for_planning": False}, {"revision": 0, "use_for_planning": "false"}):
        with pytest.raises(ValidationError):
            MemoryPlanningEdit.model_validate(patch)
    assert "set_memory_planning_use" not in CATALOG and "planning-use" not in CATALOG
    pending = memory_candidate(memory_db)
    with pytest.raises(HTTPException) as error:
        set_memory_planning_use(memory_db, pending["id"], {"revision": 0, "use_for_planning": False})
    assert error.value.status_code == 409


def test_filter_before_limit_keeps_old_constraint_and_scope(memory_db):
    """101条较新参考不会遮住旧约束；仅当次记忆仍按主题隔离。"""
    db = memory_db
    old = confirm_memory(db, memory_candidate(db)["id"])
    db.update("memories", old["id"], created_at="2020-01-01T00:00:00Z")
    seed_memories(db, 101, planning=False)
    context = memory_context(db, message())
    assert [row["id"] for row in context["memories"]] == [old["id"]]
    assert "memory_coverage" not in context
    assert len(active_memories(db, message(), {"limit": 100})) == 100
    assert old["id"] not in {row["id"] for row in active_memories(db, message(), {"limit": 100})}
    session = confirm_memory(db, memory_candidate(db, key="session", scope="session")["id"])
    assert session["id"] not in {row["id"] for row in memory_context(db, message(thread_id="topic-two"))["memories"]}
    assert len(memory_context(db, message())["memories"]) == 2


def test_audit_write_failure_rolls_back_use_change(memory_db, monkeypatch):
    """审计写入失败时回滚用途，不能留下未经记录的解除。"""
    db = memory_db
    row = confirm_memory(db, memory_candidate(db)["id"])
    before = deepcopy(db.get("memories", row["id"]))
    original = db.write

    def fail_audit(conn, kind, identity, data):
        """模拟审计持久化异常，不阻断普通实体读取。"""
        if kind == "memory_planning_revisions":
            raise RuntimeError("audit unavailable")
        return original(conn, kind, identity, data)

    monkeypatch.setattr(db, "write", fail_audit)
    with pytest.raises(RuntimeError):
        set_memory_planning_use(db, row["id"], {"revision": 0, "use_for_planning": False})
    assert db.get("memories", row["id"]) == before


def test_user_reference_choice_unblocks_actual_next_training(client, app):
    """同一真实接口链：101条默认约束阻断，本人逐条标参考并重核对后能提候选。"""
    db = app.state.db
    sheet, initial = setup_progression(client, db)
    assert initial["status"] == "ready"
    seed_memories(db, 101)
    ready(client)
    blocked = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert blocked["status"] == "needs_input" and any("覆盖" in gap for gap in blocked["gaps"])
    assert "next_targets" not in blocked["items"][0]
    original_sets = deepcopy(db.list("sets"))
    for n in range(101):
        response = client.put(f"/api/memories/reference-{n}/planning-use", json={"revision": 0, "use_for_planning": False})
        assert response.status_code == 200, response.text
    unreviewed = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert unreviewed["status"] == "needs_input" and any("先核对" in gap for gap in unreviewed["gaps"])
    ready(client)
    result = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert result["status"] == "ready"
    assert [(t["weight_kg"], t["reps"]) for t in result["items"][0]["next_targets"]] == [(82.5, 8), (82.5, 8)]
    proposal = candidate(client, sheet, result)
    assert proposal.status_code == 200 and proposal.json()["status"] == "pending"
    assert db.list("sets") == original_sets and db.get("sheets", sheet["id"])["setup"] == sheet["setup"]
    assert len(db.list("memory_planning_revisions")) == 101
    invalid = client.put("/api/memories/reference-0/planning-use", json={"revision": 0, "use_for_planning": True})
    assert invalid.status_code == 409
    assert client.put("/api/memories/reference-0/planning-use", json={"revision": 1, "use_for_planning": True}).status_code == 200
    assert client.post(f"/api/proposals/{proposal.json()['id']}/confirm", json={"revision": proposal.json()["revision"]}).status_code == 409


def test_reference_choice_never_removes_body_constraint(client, app):
    """身体限制独立于记忆用途；全部参考记忆也不能解除当前已授权状况。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db)
    seed_memories(db, 101, planning=False)
    from fitness_agent.training_analytics import shanghai_today

    record = {"kind": "body_status", "event_date": shanghai_today().isoformat(), "use_for_planning": True,
              "category": "current_limitation", "content": "合成肩部不适", "valid_until": None, "resolved": False}
    created = client.post("/api/personal-records", json={"request_id": "memory-use-body", "record": record})
    assert created.status_code == 200, created.text
    ready(client)
    result = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert result["status"] == "needs_input" and any("身体限制" in gap for gap in result["gaps"])
    assert "next_targets" not in result["items"][0]
    assert len(AgentTools(db, None, []).invoke("get_body_constraints", {}, "body")["constraints"]) == 1


def test_reference_rag_keeps_purpose_and_invalidates_source_version(memory_db):
    """参考原话仍能词法检索；本人恢复安排用途后来源版本更新，旧摘录不可冒充当前。"""
    from fitness_agent.retrieval import search_evidence

    db = memory_db
    seed_memories(db, 1, planning=False)
    query = {"query": "历史参考备注0", "collections": ["memories"], "start_date": "2026-10-01", "end_date": "2026-10-04"}
    before = search_evidence(db, message(), query)["items"][0]
    assert before["metadata"]["use_for_planning"] is False
    set_memory_planning_use(db, "reference-0", {"revision": 0, "use_for_planning": True})
    after = search_evidence(db, message(), query)["items"][0]
    assert after["metadata"]["use_for_planning"] is True and after["source_version"] != before["source_version"]


def test_purpose_api_requires_user_auth_and_strict_current_version(client, app):
    """未鉴权、伪布尔、缺版本或已过期记忆不能修改用途，均不留下审计。"""
    from fastapi.testclient import TestClient

    db = app.state.db
    seed_memories(db, 1)
    url = "/api/memories/reference-0/planning-use"
    with TestClient(app) as anonymous:
        assert anonymous.put(url, json={"revision": 0, "use_for_planning": False}).status_code == 401
    for body in ({"use_for_planning": False}, {"revision": 0, "use_for_planning": "false"},
                 {"revision": True, "use_for_planning": False}):
        assert client.put(url, json=body).status_code == 422
    db.update("memories", "reference-0", expires_on="2000-01-01")
    assert client.put(url, json={"revision": 0, "use_for_planning": False}).status_code == 409
    assert not db.list("memory_planning_revisions") and db.get("memories", "reference-0")["use_for_planning"]
