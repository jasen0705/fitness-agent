"""独立对话的持久化、上下文隔离和旧历史兼容，不调用付费模型。"""
import json

import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent.chat_provider import ChatProvider
from fitness_agent.chat_threads import thread_directory

app = conversation_app
client = conversation_client


@pytest.fixture
def model(monkeypatch):
    """保留真实 Agent 历史组装路径，只将付费接口替换为可检查的模型输入。"""
    captured = []

    def complete(self, messages, tools, request_key, max_tokens=None):
        """逐轮收集独立主题消息，返回不会创建训练单或记录的自然回答。"""
        captured.append(messages)
        return {"role": "assistant", "content": "已回答当前主题", "reasoning_content": "private-thread-reasoning"}

    monkeypatch.setattr(ChatProvider, "complete", complete)
    return captured


def test_thread_creation_is_idempotent_and_directory_is_recent_first(client, app):
    """空主题不进历史，旧空主题也隐藏；实际消息决定计数、排序和展开目录。"""
    for index in range(8):
        response = client.post("/api/chat/threads", json={"request_id": f"thread-{index}"})
        assert response.status_code == 200
        thread = response.json()
        assert thread["title"] == "新对话" and thread["turn_count"] == 0
    assert client.post("/api/chat/threads", json={"request_id": "thread-7"}).json()["id"] == "thread-7"
    app.state.db.update("chat_threads", "thread-0", turn_count=99)
    assert client.get("/api/chat/threads").json() == []
    assert len(app.state.db.list("chat_threads")) == 8
    assert not app.state.db.cost_history() and not app.state.db.list("chat_turns")
    for index in range(8):
        app.state.db.put("chat_turns", f"turn-{index}", {
            "id": f"turn-{index}", "thread_id": f"thread-{index}", "text": "合成消息",
            "status": "running" if index == 7 else "failed" if index == 6 else "completed",
            "created_at": f"2026-10-25T00:00:0{index}+00:00"})
    threads = client.get("/api/chat/threads").json()
    assert len(threads) == 8 and threads[0]["id"] == "thread-7"
    assert all(row["turn_count"] == 1 for row in threads) and threads[0]["running"]
    assert client.post("/api/chat/threads", json={"request_id": "invalid/id"}).status_code == 422


def test_new_thread_context_does_not_read_legacy_or_other_thread(client, app, model):
    """旧对话可回看，普通主题、训练现场及另一个主题的模型上下文互不串联。"""
    db = app.state.db
    for row_id, session_id, text in (("old-home", None, "旧首页的秘密上下文"), ("old-training", "session-test", "训练现场上下文")):
        db.put("chat_turns", row_id, {"id": row_id, "session_id": session_id, "text": text,
                                     "status": "completed", "steps": [], "created_at": "2026-01-01",
                                     "model_messages": [{"role": "user", "content": text}]})
    for thread in ("thread-one", "thread-two"):
        client.post("/api/chat/threads", json={"request_id": thread})
    client.post("/api/chat", json={"text": "第一个主题的独立问题", "request_id": "message-one", "thread_id": "thread-one"})
    assert {row["id"] for row in client.get("/api/chat/threads").json()} == {"legacy", "thread-one"}
    client.post("/api/chat", json={"text": "第二个主题的独立问题", "request_id": "message-two", "thread_id": "thread-two"})
    assert "第一个主题的独立问题" not in json.dumps(model[-1], ensure_ascii=False)
    assert "旧首页的秘密上下文" not in json.dumps(model[-1], ensure_ascii=False)
    assert "训练现场上下文" not in json.dumps(model[-1], ensure_ascii=False)
    client.post("/api/chat", json={"text": "继续第二个主题", "request_id": "message-three", "thread_id": "thread-two"})
    assert "第二个主题的独立问题" in json.dumps(model[-1], ensure_ascii=False)
    one = client.get("/api/chat?thread_id=thread-one")
    assert len(one.json()) == 1 and "private-thread-reasoning" not in one.text
    assert len(client.get("/api/chat?thread_id=thread-two").json()) == 2
    assert [row["id"] for row in client.get("/api/chat?thread_id=legacy").json()] == ["old-home"]
    assert client.get("/api/chat").json() == client.get("/api/chat?thread_id=legacy").json()
    directory = thread_directory(db)
    assert directory[0]["id"] == "thread-two" and directory[0]["turn_count"] == 2
    assert next(row for row in directory if row["id"] == "legacy")["turn_count"] == 1
    assert db.get("chat_threads", "thread-one")["title"] == "第一个主题的独立问题"
    assert "model_messages" in db.get("chat_turns", "old-home")


def test_thread_validation_and_request_identity_are_scoped(client, app, model):
    """不存在主题、混用训练会话或跨主题复用请求编号均拒绝，不产生额外费用。"""
    for thread in ("thread-one", "thread-two"):
        client.post("/api/chat/threads", json={"request_id": thread})
    body = {"text": "普通问题", "request_id": "message-one", "thread_id": "thread-one"}
    assert client.post("/api/chat", json=body).status_code == 200
    assert client.post("/api/chat", json=body).status_code == 200 and len(model) == 1
    assert client.post("/api/chat", json={**body, "thread_id": "thread-two"}).status_code == 409
    assert client.post("/api/chat", json={**body, "request_id": "missing-thread", "thread_id": "missing"}).status_code == 404
    assert client.get("/api/chat?thread_id=missing").status_code == 404
    assert client.get("/api/chat?thread_id=thread-one&session_id=some-training").status_code == 422
    assert client.post("/api/chat", json={**body, "session_id": "some-training"}).status_code == 422
    assert len(app.state.db.list("chat_turns")) == 1


def test_running_lock_applies_only_to_the_same_thread(client, app, model):
    """一条主题在运行不阻塞另一主题，同主题请求仍避免并发续接。"""
    for thread in ("thread-one", "thread-two"):
        client.post("/api/chat/threads", json={"request_id": thread})
    app.state.db.put("chat_turns", "running-one", {"id": "running-one", "text": "正在分析",
                     "thread_id": "thread-one", "session_id": None, "status": "running", "steps": [], "created_at": "2026-01-01"})
    body = {"text": "下一问", "request_id": "message-two", "thread_id": "thread-one"}
    assert client.post("/api/chat", json=body).status_code == 409
    assert client.post("/api/chat", json={**body, "thread_id": "thread-two"}).status_code == 200
    assert len(model) == 1 and "正在分析" not in json.dumps(model[0], ensure_ascii=False)
