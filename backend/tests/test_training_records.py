"""记录管理验收：删除恢复、历史统计、执行进度与旧请求保护。"""
from copy import deepcopy

from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_conversation import start_ready

from fitness_agent.agent_tools import AgentTools
from fitness_agent.conversation import Message, last_performance
from fitness_agent.domain import training_setup
from fitness_agent.training_sheets import session_context

app = conversation_app
client = conversation_client


def record(client, session, index=1, weight=80, reps=8, suffix="first"):
    """通过用户确认接口创建真实组，避免直接写库绕过执行规则。"""
    body = {"revision": session.get("revision", 1), "request_id": "record-management-" + suffix,
            "set": {"item_id": "squat", "set_index": index, "weight_kg": weight, "reps": reps}}
    response = client.post(f"/api/sessions/{session['id']}/proposals", json=body)
    assert response.status_code == 200, response.text
    proposal = response.json()
    response = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]})
    assert response.status_code == 200, response.text
    return response.json(), proposal


def remove(client, session, index=1):
    """删除指定实际组并返回新的训练版本。"""
    response = client.request("DELETE", f"/api/sessions/{session['id']}/records/squat/{index}",
                              json={"revision": session.get("revision", 1)})
    assert response.status_code == 200, response.text
    return response.json()


def test_session_delete_restore_preserves_snapshot_and_sets(client, app):
    """删除进行中的整次训练不影响原计划，恢复保持唯一会话和实际组。"""
    plan, sheet, session = start_ready(client)
    session, _ = record(client, session)
    db = app.state.db
    snapshot, rows = deepcopy(db.get("session_plans", session["id"])), deepcopy(db.list("sets"))
    response = client.request("DELETE", f"/api/sessions/{session['id']}", json={"revision": session["revision"]})
    assert response.status_code == 200, response.text
    deleted = response.json()
    assert deleted["status"] == "deleted" and deleted["deleted_status"] == "active"
    assert client.get("/api/sessions").json() == []
    assert len(client.get("/api/sessions?deleted=true").json()) == 1
    assert client.get("/api/sheets").json() == []
    assert client.get(f"/api/sessions/{session['id']}").status_code == 409
    assert client.post(f"/api/sessions/{session['id']}/complete", json={"feedback": "旧页面"}).status_code == 409
    assert client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": sheet["revision"]}).status_code == 409
    again = client.request("DELETE", f"/api/sessions/{session['id']}", json={"revision": session["revision"]})
    assert again.json() == deleted
    body = {"revision": deleted["revision"]}
    restored = client.post(f"/api/sessions/{session['id']}/restore", json=body).json()
    assert restored["status"] == "active" and restored["revision"] > deleted["revision"]
    assert client.post(f"/api/sessions/{session['id']}/restore", json=body).json() == restored
    assert len(client.get("/api/sessions").json()) == 1
    assert client.get("/api/sessions?deleted=true").json() == []
    assert db.get("plans", plan["id"]) == plan
    assert db.get("session_plans", session["id"]) == snapshot and db.list("sets") == rows


def test_deleted_completed_session_is_excluded_from_all_history_defaults(client, app):
    """删除完成记录后，Agent、默认重量和上次表现均不能继续引用它。"""
    plan, _, session = start_ready(client)
    session, _ = record(client, session)
    client.post(f"/api/sessions/{session['id']}/complete", json={"feedback": "正常"})
    db = app.state.db
    tools = AgentTools(db, Message(text="查看历史", request_id="history-visible-test"), [])
    assert tools.invoke("get_history", {}, "before")["summary"]["recorded_sets_count"] == 1
    deleted = client.request("DELETE", f"/api/sessions/{session['id']}", json={"revision": session["revision"]}).json()
    assert tools.invoke("get_history", {}, "after")["summary"]["recorded_sets_count"] == 0
    assert training_setup(plan, db)["setup"][0]["weight_kg"] is None
    exercise = {"name": "杠铃深蹲", "variant": "高杠", "equipment": "杠铃"}
    assert last_performance(db, exercise) is None
    fresh = client.post("/api/sheets", json={"plan_id": plan["id"], "request_id": "prepare-after-delete"}).json()
    assert fresh["setup"][0]["weight_kg"] is None
    restored = client.post(f"/api/sessions/{session['id']}/restore", json={"revision": deleted["revision"]}).json()
    assert restored["status"] == "completed"
    assert tools.invoke("get_history", {}, "restored")["summary"]["recorded_sets_count"] == 1
    assert training_setup(plan, db)["setup"][0]["weight_kg"] == 80


def test_set_delete_recomputes_progress_and_preserves_presets(client, app):
    """删除任一组后其真实位置回到未完成，不改逐组预设或另一条实际组。"""
    _, _, session = start_ready(client)
    session, _ = record(client, session)
    session, _ = record(client, session, index=2, suffix="second")
    db = app.state.db
    before = deepcopy(session["setup"])
    deleted = remove(client, session)
    detail = client.get(f"/api/sessions/{session['id']}").json()
    assert [r["set_index"] for r in detail["sets"]] == [2]
    assert [r["set_index"] for r in detail["deleted_sets"]] == [1]
    assert session_context(db, session["id"])["next_index"] == 1
    assert deleted["setup"] == before and deleted["revision"] == session["revision"] + 1
    assert all(event["row_id"] != f"{session['id']}:squat:1" for event in deleted["undo_stack"])
    again = client.request("DELETE", f"/api/sessions/{session['id']}/records/squat/1", json={"revision": session["revision"]})
    assert again.json() == deleted
    response = client.post(f"/api/sessions/{session['id']}/records/squat/1/restore", json={"revision": deleted["revision"]})
    assert response.status_code == 200, response.text
    restored = response.json()
    detail = client.get(f"/api/sessions/{session['id']}").json()
    assert len(detail["sets"]) == 2 and detail["deleted_sets"] == []
    assert session_context(db, session["id"])["next_index"] is None
    assert client.post(f"/api/sessions/{session['id']}/records/squat/1/restore", json={"revision": deleted["revision"]}).json() == restored


def test_completed_set_deletion_updates_counts_and_old_confirm_card(client, app):
    """旧卡显示记录已删除，恢复后可重新读取；重复确认不能复活已删除实际组。"""
    _, _, session = start_ready(client)
    session, proposal = record(client, session)
    client.post(f"/api/sessions/{session['id']}/complete", json={"feedback": ""})
    db = app.state.db
    db.put("chat_turns", "old-record-card", {"id": "old-record-card", "text": "记录", "status": "completed",
                                           "session_id": session["id"], "created_at": "2026-01-01", "steps": [],
                                           "card": {"type": "record", "proposal": proposal}})
    deleted = remove(client, session)
    tools = AgentTools(db, Message(text="历史", request_id="record-deleted-history"), [])
    assert tools.invoke("get_history", {}, "deleted")["summary"]["recorded_sets_count"] == 0
    turn = client.get("/api/chat", params={"session_id": session["id"]}).json()[0]
    assert turn["card"]["proposal"]["status"] == "removed"
    client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]})
    assert not db.list("sets")
    assert client.post(f"/api/sessions/{session['id']}/records/squat/1/restore", json={"revision": deleted["revision"]}).status_code == 200
    turn = client.get("/api/chat", params={"session_id": session["id"]}).json()[0]
    assert turn["card"]["proposal"]["status"] == "confirmed"


def test_restore_cannot_overwrite_new_record_and_stale_delete_is_blocked(client, app):
    """主动重新记录同位置的组后，旧存档和迟到请求不得覆盖新实际表现。"""
    _, _, session = start_ready(client)
    session, _ = record(client, session)
    deleted = remove(client, session)
    current, _ = record(client, deleted, weight=85, reps=7, suffix="replacement")
    url = f"/api/sessions/{session['id']}/records/squat/1"
    assert client.post(url + "/restore", json={"revision": current["revision"]}).status_code == 409
    assert client.request("DELETE", url, json={"revision": session["revision"]}).status_code == 409
    assert app.state.db.list("sets")[0]["weight_kg"] == 85
    assert client.request("DELETE", f"/api/sessions/{session['id']}/records/foreign/1", json={"revision": current["revision"]}).status_code == 404


def test_record_management_requires_auth_and_version(client, app):
    """未鉴权、缺失版本及过期版本均不能删除任何已保存训练。"""
    _, _, session = start_ready(client)
    before = deepcopy(app.state.db.list("sessions"))
    url = f"/api/sessions/{session['id']}"
    assert client.request("DELETE", url, headers={"X-Access-Token": "wrong"}, json={"revision": 1}).status_code == 401
    assert client.request("DELETE", url).status_code == 422
    assert client.request("DELETE", url, json={"revision": 999}).status_code == 409
    assert app.state.db.list("sessions") == before
