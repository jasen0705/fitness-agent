"""用真实对话图和隔离数据测试低延迟路径。"""

import json
from types import SimpleNamespace

import httpx
import pytest
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app
from test_agents import client as conversation_client

from fitness_agent.agent_runtime import DEFAULT_PRELOADED_TOOLS, AgentRuntime, initial_coordinator_tools
from fitness_agent.agents import FitnessAgent
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import Settings
from fitness_agent.conversation import Message, public_turn

app = conversation_app
client = conversation_client
ANSWER = {"role": "assistant", "content": "已经读取本次资料。"}
PASS = {"role": "assistant", "content": '{"status":"pass","issues":[]}'}


def test_decision_selection_precedes_default_tools_without_expanding_access():
    """优先预加载决策给出的合法集合，空集合才回退。"""
    _, defaults = initial_coordinator_tools("progressive", {"preloaded_tools": []})
    assert defaults == list(DEFAULT_PRELOADED_TOOLS)
    _, selected = initial_coordinator_tools("progressive", {"preloaded_tools": ["get_profile", "confirm_record"]})
    assert selected == ["get_profile"]


def test_high_risk_reads_skip_review_and_proposals_keep_review(app):
    """高频只读首轮就能执行，候选经过复查后仍是待确认。"""
    read = ScriptedProvider([call("get_training_state"), ANSWER])
    read.settings.chat_review_enabled = True
    read.settings.chat_tool_mode = "progressive"
    card, _, _ = run(app.state.db, read, "查一下训练安排。")
    assert card["quality"]["status"] == "not_required" and len(read.seen) == 2
    assert "get_training_state" in card["context_manifest"]["model_inputs"][0]["tool_names"]
    assert not any(row["tool"] == "load_tools" for row in card["trace"])

    quote = "我习惯周末训练"
    candidate = ScriptedProvider([call("propose_memory", {
        "content": quote, "source_quote": quote, "scope": "long_term",
    }), ANSWER, PASS])
    candidate.settings.chat_review_enabled = True
    card, _, _ = run(app.state.db, candidate, f"记住：{quote}")
    assert card["quality"]["status"] == "passed" and len(candidate.seen) == 3
    assert card["cards"][0]["memory"]["status"] == "pending"


@pytest.mark.parametrize(("facts", "cards", "state", "review"), [
    ([{"tool": "system_action", "result": {}}], [], {}, True),
    ([], [{"type": "nutrition_plan"}], {}, True),
    ([], [], {"response_contract": {"kind": "json_object"}}, True),
    ([{"tool": "get_body_constraints", "result": {"constraints": ["合成限制"]}}], [], {}, True),
    ([{"tool": "get_body_constraints", "result": {"constraints": []}}], [], {}, False),
])
def test_high_risk_review_conditions(app, facts, cards, state, review):
    """每项风险信号独立生效，旧停用开关仍覆盖新模式。"""
    model = ScriptedProvider([])
    model.settings.chat_review_enabled = True
    body = Message(text="测试", request_id="review-rule-check")
    runner = FitnessAgent(model, app.state.db, body, lambda *_: None)
    runner.facts, runner.tools.cards = facts, cards
    assert AgentRuntime(runner).should_review({"current_state": state}) is review
    model.settings.chat_review_enabled = False
    model.settings.chat_review_mode = "always"
    assert not FitnessAgent(model, app.state.db, body, lambda *_: None).review_enabled


@pytest.mark.parametrize("verdict", ["revise", "block"])
def test_optimistic_stream_replaces_draft_after_review(app, verdict):
    """首字先展示，审核 JSON 和内部推理不进入草稿。"""
    snapshots = []
    model = ScriptedProvider([])
    model.settings.chat_review_enabled = True
    model.settings.chat_review_mode = "always"

    def draft(messages, tools):
        """模拟一个分块返回的主 Agent 回答。"""
        model.on_text_delta("第一")
        model.on_text_delta("版")
        return {"role": "assistant", "content": "第一版", "reasoning_content": "私有推理"}

    def review(messages, tools):
        """审核开始时首字已展示，审核自身保持无工具且不流出。"""
        assert "第一" in snapshots and model.on_text_delta is None and not tools
        return {"role": "assistant", "content": json.dumps({
            "status": verdict, "issues": [{"claim": "原稿", "reason": "依据不足", "evidence_id": None}],
        })}

    model.responses = iter([draft, review] + ([ANSWER, PASS] if verdict == "revise" else []))
    runner = FitnessAgent(model, app.state.db, Message(text="合成问题", request_id="optimistic-draft"),
                          lambda *_: None, stream=snapshots.append)
    card = runner.run()
    assert snapshots[-1] == card["text"] != "第一版"
    assert card["quality"]["status"] == {"revise": "revised", "block": "blocked"}[verdict]
    assert all("私有推理" not in snapshot for snapshot in snapshots)
    assert not public_turn(app.state.db, {"status": "failed", "stream_text": "第一版", "stream_is_draft": True})["stream_text"]


def test_read_only_prefix_saves_once_and_stops_at_write_boundary(app, monkeypatch):
    """连续读只保存一次，夹在中间的候选仍单独保存，工具消息按顺序配对。"""
    committed, saves = [], []
    original_tool, original_save = AgentRuntime.tool, AgentRuntime.save

    def save(self, state):
        """记录保存次数，继续执行正常持久化。"""
        saves.append(len(self.runner.facts))
        return original_save(self, state)

    def tool(self, state):
        """记录单个图节点实际执行的工具和保存次数。"""
        previous, before = len(state["facts"]), len(saves)
        updated = original_tool(self, state)
        committed.append(([row["tool"] for row in updated["facts"][previous:]], len(saves) - before))
        return updated

    monkeypatch.setattr(AgentRuntime, "save", save)
    monkeypatch.setattr(AgentRuntime, "tool", tool)
    quote = "我习惯周末训练"
    batch = call("get_training_state", call_id="state")
    batch["tool_calls"] += call("get_memories", call_id="memory-list")["tool_calls"]
    batch["tool_calls"] += call("propose_memory", {
        "content": quote, "source_quote": quote, "scope": "long_term",
    }, "candidate")["tool_calls"]
    batch["tool_calls"] += call("get_body_constraints", call_id="constraints")["tool_calls"]
    provider = ScriptedProvider([batch, ANSWER])
    card, _, _ = run(app.state.db, provider, f"记住：{quote}")
    assert committed == [
        (["get_training_state", "get_memories"], 1), (["propose_memory"], 1), (["get_body_constraints"], 1),
    ]
    assert [row["tool_call_id"] for row in provider.seen[1][0] if row["role"] == "tool"] == [
        "state", "memory-list", "candidate", "constraints",
    ]
    assert card["agent_usage"]["tool_calls"] == 4


def test_first_sse_snapshot_is_persisted_without_waiting_for_the_flush_interval(client, app, monkeypatch):
    """清空草稿后的首字立即可读，后续增量仍受落盘频率限制。"""
    from fitness_agent import conversation

    clock = iter([100, 100.01, 100.02, 100.03])
    monkeypatch.setattr(conversation, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    request = {"text": "解释训练组数。", "request_id": "immediate-first-token"}
    model = ScriptedProvider([])
    model.settings.chat_review_enabled = True

    def draft(messages, tools):
        """在模型结束前检查供 SSE 读取的持久快照。"""
        model.on_text_delta("首")
        model.on_text_delta("字")
        turn = app.state.db.get("chat_turns", request["request_id"])
        assert turn["status"] == "running" and turn["stream_text"] == "首"
        return {"role": "assistant", "content": "首字"}

    model.responses = iter([draft])
    model.close = lambda: None
    monkeypatch.setattr(conversation, "ChatProvider", lambda *_: model)
    assert client.post("/api/chat", json=request).status_code == 200
    turn = app.state.db.get("chat_turns", request["request_id"])
    assert turn["status"] == "completed" and turn["card"]["text"] == "首字"


def test_reviewer_model_and_rates_are_scoped_to_review(app):
    """复查请求和费用使用实际模型，缺单项费率才回退。"""
    requests = []

    def respond(request):
        """检查 HTTP 请求体并提供确定的合成用量。"""
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": PASS, "finish_reason": "stop"}],
                                       "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})

    settings = Settings(_env_file=None, chat_api_key="test", chat_model="chat-large",
                        chat_input_per_million=2, chat_output_per_million=4,
                        chat_review_model="review-light", chat_review_input_per_million=0)
    messages = [{"role": "user", "content": "合成测试"}]
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = ChatProvider(settings, app.state.db, client)
        model.complete(messages, [], "normal-chat")
        model.complete_review(messages, "review")
        model.complete_review_bounded(messages, "review-bounded", 128)
        model.complete(messages, [], "later-chat")
    assert [request["model"] for request in requests] == ["chat-large", "review-light", "review-light", "chat-large"]
    assert requests[2]["max_tokens"] == 128 and requests[2]["response_format"] == {"type": "json_object"}
    assert sorted((round(row["spent"], 8), json.loads(row["usage"])["model"]) for row in app.state.db.cost_history()) == [
        (0.0004, "review-light"), (0.0004, "review-light"), (0.0024, "chat-large"), (0.0024, "chat-large"),
    ]
