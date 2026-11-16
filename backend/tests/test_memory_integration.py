"""记忆 API、工具权限、历史卡片及新问题上下文的端到端验收。"""
import json
from datetime import date

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_agents import ScriptedProvider, call, run
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent import memory
from fitness_agent.agent_tools import CATALOG, READ_TOOLS, AgentTools
from fitness_agent.agents import SPECIALISTS, FitnessAgent
from fitness_agent.conversation import Message

app = conversation_app
client = conversation_client


@pytest.fixture(autouse=True)
def local_date(monkeypatch):
    """固定上海日期，避免临时记忆测试在午夜跨日时波动。"""
    monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 4))


def manual_memory(client, content="我长期偏好固定器械", **fields):
    """通过管理页真实接口提出用户手工原话候选。"""
    response = client.post("/api/memories", json={"content": content, "source_quote": content,
                                                 "scope": "long_term", **fields})
    assert response.status_code == 200, response.text
    return response.json()


def topics(client):
    """使用真实主题 API 为隔离与跨主题读取建立两个上下文。"""
    for identity in ("memory-topic-one", "memory-topic-two"):
        response = client.post("/api/chat/threads", json={"request_id": identity})
        assert response.status_code == 200, response.text
    return "memory-topic-one", "memory-topic-two"


@pytest.mark.parametrize("action", ["list", "create", "confirm", "reject", "revoke"])
def test_memory_endpoints_require_token_before_read_or_write(client, app, action):
    """缺少或错误令牌均不能读取、提出、确认、拒绝或撤销用户记忆。"""
    row = manual_memory(client)
    method, path = ("GET", "/api/memories") if action == "list" else (
        "POST", "/api/memories" if action == "create" else f"/api/memories/{row['id']}/{action}")
    body = {"content": "原话", "source_quote": "原话", "scope": "long_term"}
    with TestClient(app) as anonymous:
        for headers in ({}, {"X-Access-Token": "wrong-token"}):
            response = anonymous.request(method, path, headers=headers, json=body if method == "POST" else None)
            assert response.status_code == 401
        assert anonymous.get("/api/memories?token=conversation-test").status_code == 401
    assert len(app.state.db.list("memories")) == 1
    assert app.state.db.get("memories", row["id"])["status"] == "pending"


def test_manual_api_validates_original_text_scope_and_status_transitions(client, app):
    """手动原话仍需确认；不接受无绑定当次范围、改写引用及超长四百字。"""
    valid = {"content": "以后优先固定器械", "source_quote": "以后优先固定器械", "scope": "long_term"}
    invalid = [{"scope": "session"}, {"source_quote": "我推测用户不喜欢自由重量"},
               {"content": "字" * 400, "source_quote": "字" * 400},
               {"scope": "stage"}, {"expires_on": "2026-10-18"}, {"scope": "assistant"}]
    for changes in invalid:
        response = client.post("/api/memories", json={**valid, **changes})
        assert response.status_code == 422, response.text
    assert client.get("/api/memories?status=unknown").status_code == 422
    assert app.state.db.list("memories") == []
    rejected = manual_memory(client)
    assert client.post(f"/api/memories/{rejected['id']}/reject").json()["status"] == "rejected"
    assert client.post(f"/api/memories/{rejected['id']}/confirm").status_code == 409
    row = manual_memory(client, content="以后每次四十分钟以内", scope="stage", expires_on="2026-10-18")
    assert row["status"] == "pending" and client.get("/api/memories?status=active").json() == []
    assert client.post(f"/api/memories/{row['id']}/confirm").json()["status"] == "active"
    assert client.post(f"/api/memories/{row['id']}/revoke").json()["status"] == "revoked"
    assert client.get("/api/memories?status=active").json() == []
    assert not app.state.db.cost_history()


def test_propose_memory_tool_only_creates_pending_card_and_quotes_current_user(client, app):
    """工具卡与实际候选一致，未确认前不能读取，助手结论不允许作为用户引用。"""
    first, _ = topics(client)
    body = Message(text="请记住我长期偏好固定器械", request_id="memory-tool-request", thread_id=first)
    tools = AgentTools(app.state.db, body, ["助手以前说用户每天都要练"])
    args = {"content": "长期偏好固定器械", "source_quote": "长期偏好固定器械", "scope": "long_term"}
    row = tools.invoke("propose_memory", args, "memory-tool-call")
    assert row["status"] == "pending" and app.state.db.get("memories", row["id"])["status"] == "pending"
    assert len(tools.cards) == 1 and tools.cards[0]["type"] == "memory"
    assert tools.cards[0]["memory"]["id"] == row["id"]
    assert tools.invoke("get_memories", {}, "read-before-confirm")["memories"] == []
    repeated = tools.invoke("propose_memory", args, "another-memory-tool-call")
    assert repeated["id"] == row["id"] and len(tools.cards) == 1
    with pytest.raises(HTTPException) as failure:
        tools.invoke("propose_memory", {"content": "用户每天都要练", "source_quote": "用户每天都要练",
                                       "scope": "long_term"}, "forged-memory-call")
    assert failure.value.status_code == 422 and len(app.state.db.list("memories")) == 1
    assert "confirm_memory" not in CATALOG and "revoke_memory" not in CATALOG


def test_confirmation_crosses_topics_only_for_long_term_and_history_refreshes_cards(client, app):
    """确认长期原话可跨主题，当次记忆保持隔离，旧对话卡随人工确认及撤销刷新。"""
    first, second = topics(client)
    permanent = manual_memory(client)
    assert client.post(f"/api/memories/{permanent['id']}/confirm").status_code == 200
    body = Message(text="请记住今天轻一点", request_id="topic-memory-request", thread_id=first)
    tools = AgentTools(app.state.db, body, [])
    session = tools.invoke("propose_memory", {"content": "今天轻一点", "source_quote": "今天轻一点",
                                              "scope": "session"}, "topic-memory-call")
    turn = {"id": body.request_id, "text": body.text, "thread_id": first, "session_id": None,
            "status": "completed", "created_at": "2026-10-04T09:00:00+08:00",
            "card": {"type": "answer", "text": "原话候选待确认", "cards": tools.cards},
            "model_messages": [{"role": "assistant", "content": "private-memory-reasoning"}]}
    app.state.db.put("chat_turns", turn["id"], turn)
    original = app.state.db.get("chat_turns", turn["id"])
    assert client.post(f"/api/memories/{session['id']}/confirm").status_code == 200
    same = tools.invoke("get_memories", {}, "same-topic-read")["memories"]
    other = AgentTools(app.state.db, Message(text="查看已确认偏好", request_id="other-topic-memory", thread_id=second), [])
    assert {row["id"] for row in same} == {permanent["id"], session["id"]}
    assert {row["id"] for row in other.invoke("get_memories", {}, "other-topic-read")["memories"]} == {permanent["id"]}
    visible = client.get("/api/chat", params={"thread_id": first}).json()[0]
    assert visible["card"]["cards"][0]["memory"]["status"] == "active"
    assert "model_messages" not in visible and "private-memory-reasoning" not in json.dumps(visible)
    assert app.state.db.get("chat_turns", turn["id"]) == original
    assert client.post(f"/api/memories/{session['id']}/revoke").status_code == 200
    refreshed = client.get("/api/chat", params={"thread_id": first}).json()[0]
    assert refreshed["card"]["cards"][0]["memory"]["status"] == "revoked"
    assert app.state.db.get("chat_turns", turn["id"]) == original


@pytest.mark.parametrize("specialist", ["knowledge", "history"])
def test_read_only_specialists_cannot_write_memory_even_if_model_requests_it(app, specialist):
    """资料和历史角色只有查询权限，伪造记忆工具调用也被运行时拒绝。"""
    args = {"content": "长期偏好固定器械", "source_quote": "长期偏好固定器械", "scope": "long_term"}
    provider = ScriptedProvider([call("delegate", {"agent": specialist, "task": "查询已确认偏好"}),
                                 call("propose_memory", args),
                                 {"role": "assistant", "content": "该工具没有权限，未保存候选。"},
                                 {"role": "assistant", "content": "没有创建记忆。"}])
    card, _, _ = run(app.state.db, provider, "请记住我长期偏好固定器械")
    assert "get_memories" in READ_TOOLS and "propose_memory" not in READ_TOOLS
    assert "propose_memory" not in SPECIALISTS[specialist].tools
    assert "propose_memory" not in {tool["function"]["name"] for tool in provider.seen[1][1]}
    denied = json.loads(provider.seen[2][0][-1]["content"])
    assert "权限" in denied["error"]
    assert not app.state.db.list("memories") and card["cards"] == []


def test_new_question_receives_effective_memory_without_entire_source_text(client, app):
    """新主题自动收到已确认原话及来源编号，其他来源消息内容不重复上传模型。"""
    first, second = topics(client)
    unrelated = "这是来源里其他私密文字，不应上传新问题"
    body = Message(text="请记住我长期偏好固定器械。" + unrelated, request_id="private-source-request", thread_id=first)
    tools = AgentTools(app.state.db, body, [])
    row = tools.invoke("propose_memory", {"content": "长期偏好固定器械", "source_quote": "长期偏好固定器械",
                                         "scope": "long_term"}, "private-source-call")
    client.post(f"/api/memories/{row['id']}/confirm").raise_for_status()
    provider = ScriptedProvider([{"role": "assistant", "content": "结合你的偏好，可以先讨论器械动作。"}])
    agent = FitnessAgent(provider, app.state.db, Message(text="建议怎么安排？", request_id="fresh-memory-question", thread_id=second),
                         lambda *step: None)
    agent.run()
    messages = provider.seen[0][0]
    state = next(json.loads(message["content"])["current_state"] for message in messages
                 if message["role"] == "user" and '"current_state"' in message["content"])
    assert state["memories"][0]["id"] == row["id"]
    assert state["memories"][0]["source"]["request_id"] == body.request_id
    assert "text" not in state["memories"][0]["source"]
    assert unrelated not in json.dumps(messages, ensure_ascii=False)
    assert app.state.db.get("memories", row["id"])["source"]["text"] == body.text
    client.post(f"/api/memories/{row['id']}/revoke").raise_for_status()
    next_agent = FitnessAgent(ScriptedProvider([{"role": "assistant", "content": "先说明今天的目标。"}]), app.state.db,
                             Message(text="继续", request_id="after-revoke-question", thread_id=second), lambda *step: None)
    assert next_agent.current_context()["memories"] == []


@pytest.mark.parametrize("change", ["revoke", "expire"])
def test_same_topic_history_cannot_restore_inactive_memory(client, app, monkeypatch, change):
    """同主题旧查询保留出处，新问题明确传入空有效集合，不能沿用历史 active 标记。"""
    first, _ = topics(client)
    row = manual_memory(client, content="阶段内每次最多四十分钟", scope="stage", expires_on="2026-10-04")
    client.post(f"/api/memories/{row['id']}/confirm").raise_for_status()
    previous = Message(text="查看已确认偏好", request_id="previous-memory-read", thread_id=first)
    snapshot = AgentTools(app.state.db, previous, []).invoke("get_memories", {}, "previous-memory-query")
    assert snapshot["memories"][0]["status"] == "active"
    old = {"id": previous.request_id, "text": previous.text, "thread_id": first, "session_id": None,
           "status": "completed", "created_at": "2026-10-04T09:00:00+08:00", "model_messages": [
               {"role": "user", "content": previous.text}, call("get_memories", call_id="history-memory-call"),
               {"role": "tool", "tool_call_id": "history-memory-call", "content": json.dumps(snapshot, ensure_ascii=False)},
               {"role": "assistant", "content": "当前阶段已确认四十分钟上限。"}]}
    app.state.db.put("chat_turns", old["id"], old)
    if change == "revoke":
        client.post(f"/api/memories/{row['id']}/revoke").raise_for_status()
    else:
        monkeypatch.setattr(memory, "_today", lambda: date(2026, 10, 5))

    def check_current_empty(messages, specs):
        """原始工具观测留档，模型投影收起旧内容，并明确当前有效集合为空。"""
        states = [json.loads(message["content"])["current_state"] for message in messages
                  if message["role"] == "user" and '"current_state"' in message["content"]]
        assert states[-1]["memories"] == []
        history = next(json.loads(message["content"]) for message in messages
                       if message.get("tool_call_id") == "history-memory-call")
        assert history["requires_refresh"] and "memories" not in history
        stored = app.state.db.get("chat_turns", old["id"])
        assert json.loads(stored["model_messages"][2]["content"])["memories"][0]["status"] == "active"
        return call("get_memories", call_id="current-memory-call")

    def check_refreshed_query(messages, specs):
        """重新查询真实库也返回空集合，确认模型拿到的有效数据没有重新激活旧记忆。"""
        assert messages[-1]["tool_call_id"] == "current-memory-call"
        assert json.loads(messages[-1]["content"])["memories"] == []
        return {"role": "assistant", "content": "当前没有仍有效的已确认偏好。"}

    provider = ScriptedProvider([check_current_empty, check_refreshed_query])
    agent = FitnessAgent(provider, app.state.db,
                         Message(text="现在还有什么有效偏好？", request_id="current-memory-question", thread_id=first),
                         lambda *step: None)
    card = agent.run()
    assert card["text"] == "当前没有仍有效的已确认偏好。"
    assert app.state.db.get("chat_turns", old["id"]) == old
    assert app.state.db.get("memories", row["id"])["source"]["text"] == row["content"]
