"""侧栏主题由同一次开放式回答命名，替身模型验证元数据与编辑边界。"""
from copy import deepcopy

import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_conversation import start_ready

from fitness_agent.chat_provider import ChatProvider
from fitness_agent.chat_threads import fallback_title, separate_title
from fitness_agent.conversation import RUNTIME_VERSION

app = conversation_app
client = conversation_client


def create(client, thread_id="title-testing"):
    """创建独立空主题用于命名验收，不调用真实模型。"""
    response = client.post("/api/chat/threads", json={"request_id": thread_id})
    assert response.status_code == 200
    return response.json()


def send(client, request_id="title-message", thread_id="title-testing", text="请结合保存的资料，谈谈如何为下次练背准备器械和动作选择？"):
    """通过真实后台任务入口发送，TestClient 等待替身回答完成。"""
    return client.post("/api/chat", json={"text": text, "request_id": request_id, "thread_id": thread_id})


@pytest.fixture
def model(monkeypatch):
    """替身收集提示和次数，回复正文保持任意自然形式。"""
    captured = []

    def complete(self, messages, tools, request_key, max_tokens=None):
        """一次自然回答末尾附主题，内部推理不进入界面。"""
        captured.append(deepcopy(messages))
        return {"role": "assistant", "content": "可以先核对器械，再比较动作。\n\n- 先保留已确认动作\n- 缺少资料时继续追问\n<conversation-title>练背器械与动作准备</conversation-title>",
                "reasoning_content": "private-title-reasoning"}

    monkeypatch.setattr(ChatProvider, "complete", complete)
    return captured


def test_title_reuses_first_free_answer_and_never_leaks_metadata(client, app, model):
    """正文不被结构化模板替换；一次模型调用产生短主题，API 和续接正文不含标签。"""
    assert create(client)["title"] == "新对话"
    assert send(client).status_code == 200
    thread = app.state.db.get("chat_threads", "title-testing")
    assert thread["title"] == "练背器械与动作准备" and thread["title_source"] == "model"
    assert thread["title_auto_pending"] is False
    assert len(model) == 1
    assert model[0][-1] == {"role": "user", "content": "请结合保存的资料，谈谈如何为下次练背准备器械和动作选择？"}
    history = client.get("/api/chat?thread_id=title-testing")
    assert "<conversation-title>" not in history.text and "private-title-reasoning" not in history.text
    assert history.json()[0]["card"]["text"] == "可以先核对器械，再比较动作。\n\n- 先保留已确认动作\n- 缺少资料时继续追问"
    assert "<conversation-title>" not in app.state.db.get("chat_turns", "title-message")["model_messages"][-1]["content"]
    assert send(client).status_code == 200 and len(model) == 1
    assert not app.state.db.cost_history()


def test_only_first_completed_answer_names_new_thread(client, app, model):
    """后续追问不再请求或覆盖主题；旧版本主题和旧首页不被自动改名。"""
    create(client)
    send(client)
    assert send(client, request_id="followup-title", text="继续谈谈训练后的饮食").status_code == 200
    assert "侧栏需要" not in model[-1][0]["content"]
    assert app.state.db.get("chat_threads", "title-testing")["title"] == "练背器械与动作准备"
    app.state.db.put("chat_threads", "old-topic", {"id": "old-topic", "title": "旧主题名称原样保留", "created_at": "2026-01-01", "turn_count": 1})
    assert send(client, request_id="old-title-message", thread_id="old-topic").status_code == 200
    assert "侧栏需要" not in model[-1][0]["content"]
    assert app.state.db.get("chat_threads", "old-topic")["title"] == "旧主题名称原样保留"
    assert send(client, request_id="legacy-title-message", thread_id="legacy").status_code == 200
    assert "侧栏需要" not in model[-1][0]["content"]
    assert next(row for row in client.get("/api/chat/threads").json() if row["id"] == "legacy")["title"] == "此前对话"


@pytest.mark.parametrize("metadata", ["", "\n<conversation-title>" + "超长" * 30 + "</conversation-title>",
                                      "\n<conversation-title>未闭合的主题",
                                      "\n<conversation-title>主题</conversation-tit"])
def test_missing_or_invalid_title_keeps_short_fallback_once(client, app, monkeypatch, metadata):
    """标题格式问题不能损坏回答或启动第二次收费调用，首句短片段保留为回退。"""
    captured = []

    def complete(self, messages, tools, request_key, max_tokens=None):
        """模拟模型未按元数据约定输出，不触发任何重试。"""
        captured.append(deepcopy(messages))
        return {"role": "assistant", "content": "正常自然回答" + metadata}

    monkeypatch.setattr(ChatProvider, "complete", complete)
    create(client)
    text = "对于今天训练前需要怎样安排器械、重量、动作顺序，我想先聊聊。之后再定计划"
    assert send(client, text=text).status_code == 200
    thread = app.state.db.get("chat_threads", "title-testing")
    assert thread["title"] == fallback_title(text) and len(thread["title"]) <= 20
    assert thread["title_source"] == "fallback" and thread["title_auto_pending"] is False
    assert client.get("/api/chat?thread_id=title-testing").json()[0]["card"]["text"] == "正常自然回答"
    send(client, request_id="fallback-followup")
    assert len(captured) == 2 and "侧栏需要" not in captured[-1][0]["content"]


def test_manual_title_wins_during_inflight_answer(client, app, monkeypatch):
    """自动命名和用户改名竞争时，后台最终答案不能覆盖用户选择。"""
    create(client)

    def complete(self, messages, tools, request_key, max_tokens=None):
        """在替身回复前模拟用户通过独立接口改名。"""
        assert "侧栏需要" in messages[0]["content"]
        response = client.patch("/api/chat/threads/title-testing", json={"title": "我的下一次练背"})
        assert response.status_code == 200
        return {"role": "assistant", "content": "自然回答\n<conversation-title>模型提供的另一主题</conversation-title>"}

    monkeypatch.setattr(ChatProvider, "complete", complete)
    assert send(client).status_code == 200
    thread = app.state.db.get("chat_threads", "title-testing")
    assert thread["title"] == "我的下一次练背" and thread["title_source"] == "manual"
    assert client.get("/api/chat?thread_id=title-testing").json()[0]["card"]["text"] == "自然回答"


def test_rename_validates_plain_short_title_and_preserves_history_order(client, app, model):
    """改名不算新发言、不更改回答；空白、过长、标记和额外字段被拒绝。"""
    create(client)
    send(client)
    db = app.state.db
    before = deepcopy(db.get("chat_turns", "title-message"))
    updated_at = db.get("chat_threads", "title-testing")["updated_at"]
    response = client.patch("/api/chat/threads/title-testing", json={"title": "  上次训练\n复盘  "})
    assert response.status_code == 200 and response.json()["title"] == "上次训练 复盘"
    assert db.get("chat_turns", "title-message") == before
    assert response.json()["updated_at"] == updated_at
    for body in ({"title": "  "}, {"title": "名" * 21}, {"title": "<script>"}, {"title": "标题", "other": True}):
        assert client.patch("/api/chat/threads/title-testing", json=body).status_code == 422
    assert client.patch("/api/chat/threads/no-thread", json={"title": "新的名称"}).status_code == 404
    assert client.patch("/api/chat/threads/legacy", json={"title": "旧首页"}).status_code == 404
    db.put("chat_turns", "legacy-turn", {"id": "legacy-turn", "text": "旧消息", "session_id": None,
                                         "status": "completed", "created_at": "2026-01-01", "card": {"type": "answer", "text": "旧回答"}})
    old = deepcopy(db.get("chat_turns", "legacy-turn"))
    assert client.patch("/api/chat/threads/legacy", json={"title": "原来的训练讨论"}).status_code == 200
    assert db.get("chat_turns", "legacy-turn") == old
    assert next(row for row in client.get("/api/chat/threads").json() if row["id"] == "legacy")["title"] == "原来的训练讨论"


def test_failed_first_answer_can_name_first_success_without_extra_calls(client, app, monkeypatch):
    """失败的首次调用不消费命名机会，下一次成功回答才完成一次自动命名。"""
    calls = []

    def complete(self, messages, tools, request_key, max_tokens=None):
        """第一次模拟超时；第二次返回同轮标题。"""
        calls.append(deepcopy(messages))
        if len(calls) == 1:
            raise RuntimeError("模拟超时")
        return {"role": "assistant", "content": "终于回答\n<conversation-title>练背动作准备</conversation-title>"}

    monkeypatch.setattr(ChatProvider, "complete", complete)
    create(client)
    send(client)
    assert app.state.db.get("chat_turns", "title-message")["status"] == "failed"
    assert app.state.db.get("chat_threads", "title-testing")["title_auto_pending"] is True
    send(client, request_id="retry-title-message")
    assert app.state.db.get("chat_threads", "title-testing")["title"] == "练背动作准备"
    assert len(calls) == 2


def test_title_extraction_only_strips_terminal_metadata():
    """正文中讨论类似标签时保持内容，终尾有效标签则归一化换行为短纯文本。"""
    text = "正文\n<conversation-title>示例</conversation-title>\n后面的解释"
    assert separate_title(text) == (text, None)
    assert separate_title("自由正文\n<conversation-title>‘练背\n动作准备’</conversation-title>") == ("自由正文", "练背 动作准备")


@pytest.mark.parametrize("separator", ["", " ", "\n"])
def test_inline_title_is_removed_without_consuming_previous_explanations(separator):
    """末尾元数据不要求换行；前文已闭合的示例标签与其后解释完整保留。"""
    body = "正文里举例 <conversation-title>示例</conversation-title>，接着讨论训练方案。"
    answer = body + separator + "<conversation-title>练背动作准备</conversation-title>\n\n"
    assert separate_title(answer) == (body, "练背动作准备")
    assert separate_title(body + separator + "<conversation-title>截断主题</conversation-tit") == (body, None)
    assert separate_title(body + separator + "<conversation-title>截断主题") == (body, None)


def test_closed_title_followed_by_natural_answer_is_preserved():
    """最后一个标签已经闭合但后面仍有正常答复时，不将其当作末尾元数据。"""
    body = "先解释 <conversation-title>标签名称</conversation-title>，后面的正常回答继续保留。"
    assert separate_title(body) == (body, None)
    assert separate_title(body + "这里再引用闭合标签 </conversation-title>") == (body + "这里再引用闭合标签 </conversation-title>", None)


def test_tool_collaboration_keeps_title_out_of_internal_history(client, app, monkeypatch):
    """协作仍按真实必要性运行；主 Agent 标题不污染工具续接或子 Agent 回交正文。"""
    seen = []

    def complete(self, messages, tools, request_key, max_tokens=None):
        """依次模拟主委派、子自然回答和主综合，同轮生成标题而不新增调用。"""
        seen.append(deepcopy(messages))
        if len(seen) == 1:
            return {"role": "assistant", "content": "准备委派\n<conversation-title>中间标题不会保存</conversation-title>",
                    "tool_calls": [{"id": "delegate-title", "type": "function", "function": {"name": "delegate",
                    "arguments": '{"agent":"knowledge","task":"比较动作选择的依据"}'}}]}
        if len(seen) == 2:
            assert "侧栏需要" not in messages[0]["content"]
            return {"role": "assistant", "content": "先比较动作及器械条件\n<conversation-title>子主题也不会保存</conversation-title>"}
        assert "conversation-title" not in messages[-1]["content"]
        return {"role": "assistant", "content": "根据器械条件比较动作。\n<conversation-title>练背动作选择依据</conversation-title>"}

    monkeypatch.setattr(ChatProvider, "complete", complete)
    create(client)
    send(client)
    turn = app.state.db.get("chat_turns", "title-message")
    assert turn["status"] == "completed" and turn["card"]["agent_usage"]["model_calls"] == 3
    assert "conversation-title" not in str(turn["model_messages"])
    assert app.state.db.get("chat_threads", "title-testing")["title"] == "练背动作选择依据"
    assert turn["card"]["text"] == "根据器械条件比较动作。"


def test_training_chat_is_read_only_after_retirement(client, app, monkeypatch):
    """旧页面不能发起或重跑训练中对话，已有消息仍按原会话查询。"""
    _, _, session = start_ready(client)

    def complete(*args, **kwargs):
        """退役入口不应发起模型请求。"""
        pytest.fail("训练中对话不应调用模型")

    monkeypatch.setattr(ChatProvider, "complete", complete)
    message = {"session_id": session["id"], "text": "讲讲这次训练的动作安排", "request_id": "old-training-turn"}
    assert client.post("/api/chat", json=message).status_code == 410
    assert not app.state.db.list("chat_turns")
    app.state.db.put("chat_turns", message["request_id"], {"id": message["request_id"],
        "session_id": session["id"], "text": message["text"], "status": "failed",
        "created_at": "2026-11-20T01:00:00Z", "steps": [], "runtime_version": RUNTIME_VERSION})
    (saved,) = client.get("/api/chat", params={"session_id": session["id"]}).json()
    assert saved["text"] == message["text"] and not saved["retryable"]
    assert client.post("/api/chat", json=message).json()["id"] == saved["id"]
    assert client.post(f"/api/chat/{saved['id']}/retry").status_code == 410
    assert not app.state.db.list("chat_threads")
