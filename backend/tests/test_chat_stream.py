"""公开流式快照验证：增量、标题边界、协作隔离与断线只读。"""
import json
import threading
import time

from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent.agents import FitnessAgent, visible_stream_text
from fitness_agent.conversation import Message

app = conversation_app
client = conversation_client


def test_agent_stream_hides_title_fragments_and_keeps_internal_reasoning(app):
    """正文真实分块回调，任意拆开的标题标签不进入公开草稿，原始推理仅留内部。"""
    class Provider:
        """模拟服务商分片，走真实 Agent 过滤与续接保存。"""
        settings = app.state.settings
        on_text_delta = None

        def complete(self, messages, tools, request_key):
            """逐字符发出正文和元数据，最终响应保持原接口结构。"""
            for character in "公开回答\n<conversation-title>训练准备</conversation-title>":
                self.on_text_delta(character)
            return {"role": "assistant", "content": "公开回答\n<conversation-title>训练准备</conversation-title>",
                    "reasoning_content": "private reasoning"}

    db = app.state.db
    db.put("chat_threads", "stream-title-thread", {"id": "stream-title-thread", "title_auto_pending": True})
    snapshots, stored = [], []
    agent = FitnessAgent(Provider(), db, Message(text="今天怎么练", request_id="stream-title-turn",
                         thread_id="stream-title-thread"), lambda *args: None, stored.append, snapshots.append)
    card = agent.run()
    assert any(value == "公" for value in snapshots)
    assert snapshots[-1] == card["text"] == "公开回答"
    assert all("<" not in value and "训练准备" not in value for value in snapshots)
    assert agent.thread_title == "训练准备"
    assert "private reasoning" in json.dumps(stored)
    assert "private reasoning" not in json.dumps(snapshots)
    assert visible_stream_text("正常回答<") == "正常回答"
    assert visible_stream_text("比较 a < b") == "比较 a < b"


def test_stream_snapshots_reconnect_are_readonly_and_never_leak(client, app):
    """SSE 展示持久化更新，恢复读取不调用模型或泄露内部消息，终态明确结束。"""
    db = app.state.db
    turn = {"id": "stream-live-turn", "text": "测试", "status": "running", "steps": [], "card": None,
            "stream_text": "", "created_at": "2026-10-02", "model_messages": [{"reasoning_content": "private"}],
            "reasoning_content": "also private"}
    db.put("chat_turns", turn["id"], turn)

    def update():
        """模拟后台收到服务商分片，再保存最终回答。"""
        time.sleep(0.2)
        db.update("chat_turns", turn["id"], stream_text="正在生成公开正文",
                  steps=[{"agent": "coordinator", "tool": "model", "text": "整理回答"}])
        time.sleep(0.2)
        db.update("chat_turns", turn["id"], status="completed", stream_text="", card={"type": "answer", "text": "最终正文"})

    worker = threading.Thread(target=update)
    worker.start()
    response = client.get("/api/chat/stream-live-turn/stream")
    worker.join()
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert frames[0]["status"] == "running" and frames[0]["stream_text"] == ""
    assert any(frame.get("stream_text") == "正在生成公开正文" for frame in frames)
    assert frames[-2]["status"] == "completed" and frames[-2]["card"]["text"] == "最终正文"
    assert response.text.endswith("event: done\ndata: {}\n\n")
    assert "private" not in response.text and "model_messages" not in response.text
    replay = client.get("/api/chat/stream-live-turn/stream")
    assert "最终正文" in replay.text and "event: done" in replay.text
    assert db.cost_history() == []
    assert client.get("/api/chat/missing-turn/stream").status_code == 404
    assert client.get("/api/chat/stream-live-turn/stream", headers={"X-Access-Token": "wrong"}).status_code == 401


def test_tool_round_stream_is_replaced_and_specialist_text_is_not_main_answer(app):
    """多轮主 Agent 正文重新开始，子 Agent 原文不冒充最终回答，工具事实仍留完整步骤。"""
    class Provider:
        """驱动一次资料协作及最终回答，不访问服务商。"""
        settings = app.state.settings
        on_text_delta = None

        def complete(self, messages, tools, request_key):
            """验证协作期间回调关闭；最终主 Agent 文本恢复真实增量。"""
            if ":knowledge:" in request_key:
                assert self.on_text_delta is None
                return {"role": "assistant", "content": "子 Agent 查询结论", "reasoning_content": "private specialist reasoning"}
            if request_key.endswith(":1"):
                self.on_text_delta("先查资料。")
                return {"role": "assistant", "content": "先查资料。", "tool_calls": [{"id": "stream-delegate", "type": "function",
                        "function": {"name": "delegate", "arguments": json.dumps({"agent": "knowledge", "task": "核对来源"})}}]}
            self.on_text_delta("最终")
            self.on_text_delta("回答")
            return {"role": "assistant", "content": "最终回答"}

    snapshots, steps = [], []
    agent = FitnessAgent(Provider(), app.state.db, Message(text="核对来源", request_id="stream-delegate-turn"),
                         lambda *step: steps.append(step), stream=snapshots.append)
    answer = agent.run()
    assert snapshots == ["", "先查资料。", "", "", "最终", "最终回答", "最终回答"]
    assert answer["text"] == "最终回答" and answer["agent_usage"]["model_calls"] == 3
    assert all("子 Agent 查询结论" not in text and "private" not in text for text in snapshots)
    assert ("coordinator", "summary", "先查资料。") in steps
    assert ("coordinator", "result", "协作已完成") in steps


def test_partial_text_remains_visible_after_interruption(client, app):
    """失败回答保留已收正文与明确错误，恢复连接不会把部分输出当作完整答案。"""
    app.state.db.put("chat_turns", "stream-failed-turn", {"id": "stream-failed-turn", "text": "测试", "status": "failed",
                     "stream_text": "尚未完成的正文", "steps": [], "card": None, "error": "服务中断", "created_at": "2026-10-02"})
    response = client.get("/api/chat/stream-failed-turn/stream")
    assert '"status": "failed"' in response.text
    assert "尚未完成的正文" in response.text and "服务中断" in response.text and "event: done" in response.text
