"""公开流式快照验证：增量、标题边界、协作隔离与断线只读。"""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from test_agents import ScriptedProvider
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client

from fitness_agent.agents import FitnessAgent, visible_stream_text
from fitness_agent.conversation import LiveTurn, Message
from fitness_agent.providers import ProviderError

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


def test_stream_snapshots_reconnect_are_readonly_and_never_leak(client, app, monkeypatch):
    """实际后台生产者向两个订阅者推送，草稿可见时 SQLite 尚未收到本次正文。"""
    db = app.state.db
    identity = 'stream-live-turn'
    path = f'/api/chat/{identity}/stream'
    started, connected, fragment_sent, reconnect_sent, finish = (Event() for _ in range(5))
    source_events = LiveTurn.events
    readers = []

    async def observed_events(self, **kwargs):
        """在响应实际刷新前分辨首次订阅和重连续读，避免使用固定睡眠。"""
        readers.append(len(readers))
        listener = readers[-1]
        async for event in source_events(self, **kwargs):
            connected.set()
            if '正在生成公开正文' in event:
                (fragment_sent if listener == 0 else reconnect_sent).set()
            yield event

    monkeypatch.setattr(LiveTurn, 'events', observed_events)

    def answer(messages, tools):
        """模拟尚未产出终态的服务商，让测试同时读取实时内容和持久化行。"""
        started.set()
        assert connected.wait(5)
        model.on_text_delta('正在生成公开正文')
        assert finish.wait(5)
        return {'role': 'assistant', 'content': '最终正文', 'reasoning_content': 'private reasoning'}

    model = ScriptedProvider([answer])
    model.close = lambda: None
    monkeypatch.setattr(app.state, 'chat_provider_factory', lambda *_: model, raising=False)
    with ThreadPoolExecutor(max_workers=3) as pool:
        sent = pool.submit(client.post, '/api/chat', json={'text': '测试', 'request_id': identity})
        try:
            assert started.wait(5)
            reader = pool.submit(client.get, path)
            assert fragment_sent.wait(5)
            assert db.get('chat_turns', identity)['stream_text'] == ''
            assert client.get('/api/chat').json()[0]['stream_text'] == '正在生成公开正文'
            reconnect = pool.submit(client.get, path)
            assert reconnect_sent.wait(5)
        finally:
            finish.set()
        assert sent.result().status_code == 200
        response = reader.result()
        assert '正在生成公开正文' in reconnect.result().text
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert frames[0]["status"] == "running" and frames[0]["stream_text"] == ""
    assert any(frame.get("stream_text") == "正在生成公开正文" for frame in frames)
    assert frames[-2]["status"] == "completed" and frames[-2]["card"]["text"] == "最终正文"
    assert response.text.endswith("event: done\ndata: {}\n\n")
    assert "private" not in response.text and "model_messages" not in response.text
    replay = client.get(path)
    assert "最终正文" in replay.text and "event: done" in replay.text
    assert len(model.seen) == 1
    trace = client.get(f"/api/observability/turns/{identity}").json()
    assert trace["sse"]["count"] in {1, 2} and trace["sse"]["first_ms"] >= 0
    assert trace["summary"]["provider_calls"] == 1 and trace["summary"]["upstream_requests"] == 0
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


@pytest.mark.parametrize('draft', [False, True])
def test_interruption_only_exposes_partial_text_without_review(client, app, monkeypatch, draft):
    """中断在终态一次性保存已收正文，审核草稿不会通过历史或 SSE 重连公开。"""
    def abort(messages, tools):
        """失败发生在首次增量之后，正文还没有作为步骤更新落盘。"""
        model.on_text_delta('尚未完成的正文')
        raise ProviderError('服务中断')

    model = ScriptedProvider([abort])
    model.settings.chat_review_enabled = draft
    model.close = lambda: None
    monkeypatch.setattr(app.state, 'chat_provider_factory', lambda *_: model, raising=False)
    assert client.post('/api/chat', json={'text': '测试', 'request_id': 'stream-failed-turn'}).status_code == 200
    response = client.get('/api/chat/stream-failed-turn/stream')
    assert '"status": "failed"' in response.text
    assert ('尚未完成的正文' in response.text) is not draft
    assert 'event: done' in response.text
