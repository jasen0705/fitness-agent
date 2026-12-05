"""开放协作的行为验收：自由回答、复合问题、真实工具、上下文与执行边界。"""
import importlib.util
import json
from copy import deepcopy
from uuid import uuid4

import httpx
import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_conversation import plan_and_sheet, start_ready

from fitness_agent.agent_tools import AgentTools
from fitness_agent.agents import FitnessAgent
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.providers import ConfigurationError, ProviderError

app = conversation_app
client = conversation_client

def call(name, args=None, call_id="call-1"):
    """构造原生工具调用响应，保留真实消息接口而不是意图枚举。"""
    return {"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "type": "function",
             "function": {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)}}]}


class ScriptedProvider:
    """可检查每轮模型输入的测试驱动，验证协作机制而非答案质量。"""

    def __init__(self, responses, max_calls=12):
        """既有脚本固定全量参数基线；按需加载及其默认路径另有专项回归。"""
        self.responses = iter(responses)
        self.settings = Settings(_env_file=None, chat_max_calls=max_calls, chat_review_enabled=False, chat_tool_mode='full')
        self.seen = []
        self.keys = []

    def complete(self, messages, tools, request_key):
        """保存深拷贝，便于核对上下文、真实数据和思考字段回传。"""
        ChatProvider.validate_tool_history(messages)
        self.seen.append((deepcopy(messages), deepcopy(tools)))
        self.keys.append(request_key)
        response = next(self.responses)
        return response(messages, tools) if callable(response) else response


def run(db, provider, text="测试问题", session_id=None, request_id=None):
    """运行真实框架并收集真实步骤和内部消息，不使用付费模型。"""
    trace, stored = [], []
    agent = FitnessAgent(provider, db, Message(text=text, session_id=session_id, request_id=request_id or str(uuid4())),
                         lambda *step: trace.append(step), lambda messages: stored.append(deepcopy(messages)))
    return agent.run(), trace, stored


def test_general_question_is_free_answer_without_tools(app):
    """开放问题不被强制塞进分类或委派，不产生草稿或记录。"""
    answer = "RM 表示极限重复次数，组数则是完成多少组；具体负荷还需看动作和状态。"
    provider = ScriptedProvider([{"role": "assistant", "content": answer}])
    card, _, _ = run(app.state.db, provider, "RM 和组数有什么区别，能举例吗？")
    assert card["text"] == answer and card["agent_usage"]["delegations"] == 0
    assert card["cards"] == [] and not app.state.db.list("sheets")


def test_history_counts_unknown_legacy_kinds_and_delegates_facts(app):
    """统计由本地计算，未标组别不能补成正式组；主 Agent 收到原始统计而非只听子 Agent 转述。"""
    db = app.state.db
    db.put("sessions", "past", {"id": "past", "status": "completed"})
    db.put("session_plans", "past", {"id": "original-plan", "items": [{"id": "row", "name": "划船"}]})
    for index, kind in enumerate((None, "working", "drop"), 1):
        row = {"id": f"set-{index}", "session_id": "past", "item_id": "row", "set_index": index,
               "weight_kg": 20, "reps": 8}
        if kind:
            row["kind"] = kind
        db.put("sets", row["id"], row)

    def child_answer(messages, tools):
        """检索有三组而不是预设组数，其中旧记录组别未知。"""
        result = json.loads(messages[-1]["content"])
        assert result["summary"]["recorded_sets_count"] == 3
        assert result["summary"]["recorded_set_kinds"] == {"warmup": 0, "working": 1, "drop": 1, "unknown": 1}
        return {"role": "assistant", "content": "记录共三组，其中一组组别未知。"}

    def main_answer(messages, tools):
        """主 Agent 可以用工具统计核对子 Agent 结论，不自行重数冗长记录。"""
        result = json.loads(messages[-1]["content"])
        summary = result["verified_summaries"][0]["summary"]
        assert summary["recorded_sets_count"] == 3 and summary["matched_items_count"] == 1
        return {"role": "assistant", "content": "实际三组；一组递减，一组正式，一组组别未知。"}

    provider = ScriptedProvider([call("delegate", {"agent": "history", "task": "核对实际组数与组别"}),
                                 call("get_history", {"show_records": True}), child_answer, main_answer])
    card, _, _ = run(db, provider)
    assert "未知" in card["text"] and not card['cards'] and len(db.list("sets")) == 3


def test_specialist_failure_is_returned_to_coordinator(app):
    """某个子 Agent 中断后，主 Agent 仍获得明确错误并能解释资料缺口。"""
    def fail(messages, tools):
        """模拟子 Agent 的一次远程超时，不自动重付费重跑。"""
        raise ProviderError("子 Agent 超时")
    def answer(messages, tools):
        """主 Agent 读取子 Agent 错误，而非假装查询已经完成。"""
        assert "子 Agent 中断" in messages[-1]["content"]
        return {"role": "assistant", "content": "资料查询中断，这部分还无法核实。"}
    provider = ScriptedProvider([call("delegate", {"agent": "knowledge", "task": "核对资料"}), fail, answer])
    card, _, _ = run(app.state.db, provider)
    assert "无法核实" in card["text"] and card["agent_usage"]["model_calls"] == 3


def test_specialist_reads_real_result_and_coordinator_combines_it(client, app):
    """资料子 Agent 收到数据库结果，主 Agent 收到其分析，不要求固定回复段落。"""
    plan, _ = plan_and_sheet(client)

    def child_answer(messages, tools):
        """子 Agent 的工具结果包含本例真实动作及 RM 原文。"""
        result = json.loads(messages[-1]["content"])
        assert result["items"][0]["intensity"]["value"] == "8–12RM"
        assert "propose_record" not in {t["function"]["name"] for t in tools}
        return {"role": "assistant", "content": "原方案包含高杠深蹲和史密斯平替，8–12RM 是负荷表达，实际次数尚需填写。"}

    def main_answer(messages, tools):
        """主 Agent 以委派回交结论组织回答而不是卡片模板。"""
        assert "史密斯平替" in messages[-1]["content"]
        return {"role": "assistant", "content": "可以把史密斯作为同一槽位的候选，不能据此认为两个动作都必做。"}

    provider = ScriptedProvider([call("delegate", {"agent": "knowledge", "task": "检查保存方案中的平替和 RM"}),
                                 call("get_plan", {"id": plan["id"]}), child_answer, main_answer])
    card, trace, _ = run(app.state.db, provider, "讲讲这个方案为什么有史密斯和高杠，RM 应该怎么理解？")
    assert card["agent_usage"]["delegations"] == 1
    assert ("knowledge", "get_plan") in [(a, t) for a, t, _ in trace]
    assert not app.state.db.list("sets") and len(app.state.db.list("sheets")) == 1


def test_multiple_tools_and_followup_keep_actual_context(client, app):
    """一次可查询多资源，下一轮保留前轮工具身份和结果，支持指代追问。"""
    plan, _ = plan_and_sheet(client)
    first = call("find_plans", {"query": "腿"})
    first["tool_calls"].append(call("get_plan", {"id": plan["id"]}, "call-2")["tool_calls"][0])
    provider = ScriptedProvider([first, {"role": "assistant", "content": "这份腿部方案有两个候选动作。"}])
    card, _, saved = run(app.state.db, provider)
    app.state.db.put("chat_turns", "previous-turn", {"id": "previous-turn", "text": "请列出方案", "status": "completed",
                    "session_id": None, "card": card, "created_at": "2026-01-01", "model_messages": saved[-1]})
    next_provider = ScriptedProvider([{"role": "assistant", "content": "你说的第二个是史密斯深蹲。"}])
    run(app.state.db, next_provider, "第二个为什么只是候选？")
    messages = next_provider.seen[0][0]
    assert len([m for m in messages if m["role"] == "tool"]) == 2
    assert any(plan["id"] in (m.get("content") or "") for m in messages)


def test_confirmed_session_state_is_fresh_for_coordinator_and_specialist(client, app):
    """确认后即使不显式要求查询，新状态仍覆盖旧待确认观测，并同步给子Agent。"""
    _, _, session = start_ready(client)
    body = Message(text="第二组减到70kg", request_id="old-adjustment", session_id=session["id"])
    tools = AgentTools(app.state.db, body, [])
    targets = deepcopy(session["setup"][0]["set_targets"])
    targets[1]["weight_kg"] = 70
    args = {"target": "session", "id": session["id"], "revision": 1,
            "changes": [{"item_id": "squat", "set_targets": targets}], "reason": "临时减量"}
    result = tools.invoke("propose_training_update", args, "fresh-state-update")
    old = {"id": "old-turn", "session_id": session["id"], "text": body.text, "status": "completed", "created_at": "2026-01-01",
           "model_messages": [{"role": "user", "content": body.text}, call("propose_training_update", args),
                {"role": "tool", "tool_call_id": "call-1", "content": json.dumps(result)},
                {"role": "assistant", "content": "调整还是待确认"}]}
    app.state.db.put("chat_turns", old["id"], old)
    assert client.post(f"/api/proposals/{result['id']}/confirm", json={"revision": 1}).status_code == 200

    def delegate(messages, specs):
        """主Agent不需要先调用查询工具就能看到本轮的正确确认状态。"""
        state = json.loads(messages[-2]["content"])["current_state"]
        assert state["session"]["revision"] == 2 and state["session"]["pending_update_id"] is None
        assert state["session"]["setup"]["set_targets"][1]["weight_kg"] == 70
        assert state["proposals"][0]["status"] == "confirmed"
        return call("delegate", {"agent": "history", "task": "核对已确认状态", "context": {"state_keys": ["session", "proposals"]}})

    def child(messages, specs):
        """子Agent获得同一份最新状态，不沿用旧工具的pending标记。"""
        state = json.loads(messages[-1]["content"])["current_state"]
        assert state["proposals"][0]["status"] == "confirmed"
        return {"role": "assistant", "content": "已确认，第二组70kg。"}

    provider = ScriptedProvider([delegate, child, {"role": "assistant", "content": "本次调整已生效。"}])
    _, _, saved = run(app.state.db, provider, "这组做完了，帮我记上", session["id"])
    assert app.state.db.get("chat_turns", old["id"]) == old
    assert not any("current_state" in (m.get("content") or "") for m in saved[-1])
    assert saved[-1][0] == {"role": "user", "content": "这组做完了，帮我记上"}


def test_sheet_confirmation_refreshes_only_related_context(client, app):
    """普通对话刷新关联训练单的确认状态，不把其他主题或身体资料带入上下文。"""
    _, sheet = plan_and_sheet(client)
    body = Message(text="减为一组", request_id="sheet-previous")
    result = AgentTools(app.state.db, body, []).invoke("propose_training_update", {
        "target": "sheet", "id": sheet["id"], "revision": 1,
        "changes": [{"item_id": "squat", "sets": 1}], "reason": "今天减量"}, "fresh-sheet-update")
    app.state.db.put("chat_turns", "sheet-prior", {"id": "sheet-prior", "text": body.text, "status": "completed", "created_at": "2026-01-01",
        "model_messages": [call("propose_training_update"), {"role": "tool", "tool_call_id": "call-1", "content": json.dumps(result)},
                           {"role": "assistant", "content": "待确认", "tool_calls": None}]})
    client.post(f"/api/proposals/{result['id']}/confirm", json={"revision": 1}).raise_for_status()
    provider = ScriptedProvider([{"role": "assistant", "content": "已生效。"}])
    run(app.state.db, provider, "刚才的调整如何了")
    state = json.loads(provider.seen[0][0][-2]["content"])["current_state"]
    assert state["proposals"][0]["status"] == "confirmed"
    assert state["sheets"][0]["revision"] == 2 and state["sheets"][0]["pending_update_id"] is None
    agent = FitnessAgent(ScriptedProvider([]), app.state.db,
                         Message(text="新主题", request_id="new-topic-state", thread_id="isolated-topic"), lambda *args: None)
    from fitness_agent.training_analytics import shanghai_today

    assert agent.current_context() == {"current_date": shanghai_today().isoformat(), "timezone": "Asia/Shanghai", "memories": []}


def test_training_does_not_block_discussion_of_future_plan(client, app):
    """训练中的方案讨论仍可回答，只有执行新草稿被工具拒绝。"""
    plan, _, session = start_ready(client)
    provider = ScriptedProvider([call("prepare_training", {"id": plan["id"]}),
                                 {"role": "assistant", "content": "可以先讨论下次如何安排；本次训练保持当前执行快照。"}])
    before = deepcopy(app.state.db.get("sessions", session["id"]))
    card, _, _ = run(app.state.db, provider, "我想改下次计划，为什么不先练单腿？", session["id"])
    assert "可以先讨论" in card["text"]
    assert "本次训练中不能新建" in provider.seen[1][0][-1]["content"]
    assert app.state.db.get("sessions", session["id"]) == before


def test_fake_confirmation_tool_and_unknown_parameters_return_error(app):
    """不存在的写入工具及非法额外参数交回模型，不触发任何操作。"""
    provider = ScriptedProvider([call("confirm", {"id": "anything"}), call("get_jobs", {"extra": 1}),
                                 {"role": "assistant", "content": "需要使用界面确认。"}])
    run(app.state.db, provider)
    assert "没有此工具权限" in provider.seen[1][0][-1]["content"]
    assert "参数格式无效" in provider.seen[2][0][-1]["content"]
    assert not app.state.db.list("sets")


def test_child_cannot_delegate_recursively_and_loops_are_bounded(app):
    """子 Agent 无递归权限，共享总调用上限，末轮不再提供工具。"""
    responses = [call("delegate", {"agent": "knowledge", "task": "查询"}),
                 call("delegate", {"agent": "history", "task": "继续递归"}),
                 {"role": "assistant", "content": "资料不足"}, {"role": "assistant", "content": "请提供视频"}]
    provider = ScriptedProvider(responses, max_calls=4)
    card, _, _ = run(app.state.db, provider)
    assert card["agent_usage"]["model_calls"] == 4
    assert any("没有此工具权限" in (m.get("content") or "") for m in provider.seen[2][0])
    assert provider.seen[-1][1] == []


def test_pending_record_requires_actual_user_report_and_never_auto_confirms(client, app):
    """中文数字报告可生成卡，但用户未报告时不能拿预设或旧消息冒充实际。"""
    _, _, session = start_ready(client)
    tools = AgentTools(app.state.db, Message(text="这组八十公斤做了八个", request_id="actual-chinese-report", session_id=session["id"]), [])
    result = tools.invoke("propose_record", {"revision": 1, "weight_kg": 80, "reps": 8, "report_quote": "八十公斤做了八个"}, "chinese-actual")
    assert result["proposal"]["status"] == "pending" and not app.state.db.list("sets")
    tools.body.text = "这组做完了"
    with pytest.raises(ValueError, match="报告原文"):
        tools.invoke("propose_record", {"revision": 1, "weight_kg": 80, "reps": 8, "report_quote": "八十公斤做了八个"}, "cannot-guess")


def test_current_state_exposes_saved_alternatives_and_confirm_isolated(client, app):
    """协作可以查平替并建议换用；确认前原单、执行快照和实际组不变。"""
    _, sheet, session = start_ready(client)
    tools = AgentTools(app.state.db, Message(text="想换史密斯", request_id="change-alternative", session_id=session["id"]), [])
    state = tools.invoke("get_training_state", {}, "state")
    assert state["available_alternatives"][0]["id"] == "smith"
    before = deepcopy(app.state.db.get("sheets", sheet["id"]))
    missing = tools.invoke("propose_change", {"kind": "replace", "revision": 1, "replacement_id": "smith"}, "replace-missing")
    assert missing["status"] == "needs_input" and missing["form"]["weight_kg"] is None
    result = tools.invoke("propose_change", {"kind": "replace", "revision": 1, "replacement_id": "smith", "weight_kg": 60, "reps": 8, "sets": 2}, "replacement")
    assert result["proposal"]["status"] == "pending"
    assert app.state.db.get("sheets", sheet["id"]) == before
    assert app.state.db.get("sessions", session["id"]) == session


def test_evaluation_copy_preserves_real_history_snapshot_key(client, app, tmp_path):
    """评测快照使用会话查找键，不能把方案正文 id 当成训练会话编号丢失历史。"""
    plan, _, session = start_ready(client)
    assert plan["id"] != session["id"]
    result = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "eval-copy-record",
        "set": {"item_id": "squat", "set_index": 1, "weight_kg": 80, "reps": 8}}).json()
    client.post(f"/api/proposals/{result['id']}/confirm", json={"revision": 1})
    client.post(f"/api/sessions/{session['id']}/complete", json={})
    spec = importlib.util.spec_from_file_location("eval_script", PROJECT_ROOT / "scripts/evaluate_conversation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sandbox = Database(tmp_path / "sandbox.sqlite3")
    module.copy_evaluation_data(app.state.db, sandbox)
    assert sandbox.get("session_plans", session["id"])["id"] == plan["id"]
    tools = AgentTools(sandbox, Message(text="查历史", request_id="copied-history"), [])
    history = tools.invoke("get_history", {"query": "深蹲"}, "history")
    assert history["performances"][0]["sets"][0]["weight_kg"] == 80
    assert history["performances"][0]["recorded_volume_kg_reps"] == 640


def test_chat_does_not_leak_reasoning_and_refreshes_nested_cards(client, app, monkeypatch):
    """内部思考字段继续传给模型但不出现在读取或幂等 API 返回中。"""
    def answer(self, messages, tools, request_key, max_tokens=2400):
        """模拟包含内部推理字段的自然回答。"""
        return {"role": "assistant", "content": "公开回答", "reasoning_content": "private reasoning"}
    monkeypatch.setattr(ChatProvider, "complete", answer)
    body = {"text": "随便解释一种训练概念", "request_id": "thinking-private"}
    client.post("/api/chat", json=body)
    assert "private reasoning" in json.dumps(app.state.db.get("chat_turns", body["request_id"]))
    assert "private reasoning" not in client.get("/api/chat").text
    assert "private reasoning" not in client.post("/api/chat", json=body).text


def test_new_model_requires_own_prices_and_other_host_requires_own_key(app):
    """独立对话模型不继承别的价格，官方服务不能收到百炼密钥。"""
    settings = Settings(_env_file=None, api_key="video-only", vision_input_per_million=1, vision_output_per_million=1,
                        chat_model="other-model", chat_api_base_url="https://api.deepseek.com/v1")
    provider = ChatProvider(settings, app.state.db)
    try:
        assert not provider.key and provider.input_rate is None
        with pytest.raises(ConfigurationError):
            provider.complete([{"role": "user", "content": "hi"}], [], "other-provider")
        assert not app.state.db.cost_history()
    finally:
        provider.close()


def test_native_tool_payload_cache_usage_and_reasoning_roundtrip(app):
    """实际 HTTP 请求包含原生工具及原样思考字段，缓存命中不重复扣费。"""
    captured = []
    def respond(request):
        """校验第二轮带回 thinking 字段与 tool_call_id。"""
        payload = json.loads(request.content)
        captured.append(payload)
        if len(captured) == 1:
            message = call("get_jobs") | {"reasoning_content": "hidden"}
        else:
            assert payload["messages"][1]["reasoning_content"] == "hidden"
            assert payload["messages"][-1]["tool_call_id"] == "call-1"
            message = {"role": "assistant", "content": "完成查询"}
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 50}})
    settings = Settings(_env_file=None, api_key="test", vision_input_per_million=1, vision_output_per_million=2)
    client = httpx.Client(transport=httpx.MockTransport(respond))
    provider = ChatProvider(settings, app.state.db, client)
    messages = [{"role": "user", "content": "查询"}]
    tools = [{"type": "function", "function": {"name": "get_jobs", "parameters": {"type": "object"}}}]
    first = provider.complete(messages, tools, "native-test")
    assert provider.complete(messages, tools, "native-test") == first
    messages += [first, {"role": "tool", "tool_call_id": "call-1", "content": "{}"}]
    provider.complete(messages, [], "native-next")
    assert len(captured) == 2 and "response_format" not in captured[0]
    assert app.state.db.budget_summary()["spent"] == pytest.approx(.0004)
    client.close()


def test_deepseek_thinking_tool_continuation_preserves_old_history(app):
    """切换模型后保留旧回答，思考字段仅在请求副本补齐；工具续接携带原始推理及独立预算。"""
    captured = []

    def respond(request):
        """验证官方端点、思考开关及足够的输出额度，第二轮核对工具身份。"""
        payload = json.loads(request.content)
        captured.append(payload)
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert request.headers["authorization"] == "Bearer deepseek-test"
        assert payload["model"] == "deepseek-flash"
        assert payload["thinking"] == {"type": "enabled"} and payload["reasoning_effort"] == "low"
        assert payload["max_tokens"] == 8192 and "enable_thinking" not in payload
        assert payload["messages"][1]["reasoning_content"] == ""
        if len(captured) == 1:
            assert payload["tool_choice"] == "auto"
            message = call("get_jobs") | {"reasoning_content": "private-tool-reasoning"}
        else:
            assert payload["messages"][-2]["reasoning_content"] == "private-tool-reasoning"
            assert payload["messages"][-1]["tool_call_id"] == "call-1"
            message = {"role": "assistant", "content": "已核对"}
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 50}})

    settings = Settings(_env_file=None, api_key="bailian-not-shared", chat_model="deepseek-flash",
                        chat_api_base_url="https://api.deepseek.com", chat_api_key="deepseek-test",
                        chat_input_per_million=2, chat_output_per_million=8, chat_thinking=True,
                        chat_max_output_tokens=8192)
    assert settings.chat_missing_config == []
    messages = [{"role": "user", "content": "旧问题"}, {"role": "assistant", "content": "原有千问回答"},
                {"role": "user", "content": "继续查任务"}]
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = ChatProvider(settings, app.state.db, client)
        first = provider.complete(messages, [{"type": "function", "function": {"name": "get_jobs"}}], "ds-first")
        assert "reasoning_content" not in messages[1]
        messages += [first, {"role": "tool", "tool_call_id": "call-1", "content": "[]"}]
        assert provider.complete(messages, [], "ds-next")["content"] == "已核对"
    assert app.state.db.budget_summary()["spent"] == pytest.approx(.0012)


def test_status_distinguishes_video_and_unconfigured_deepseek(tmp_path):
    """视频配置齐全不等于 DeepSeek 就绪，状态接口只暴露模型与缺项名称。"""
    from fastapi.testclient import TestClient

    from fitness_agent.api import create_app
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token="status-test",
                        api_key="private-video-key", vision_input_per_million=1, vision_output_per_million=1,
                        asr_per_minute=.01, chat_model="deepseek-flash", chat_api_base_url="https://api.deepseek.com",
                        chat_input_per_million=2, chat_output_per_million=8)
    with TestClient(create_app(settings, run_workers=False), headers={"X-Access-Token": "status-test"}) as client:
        response = client.get("/api/status")
    result = response.json()
    assert result["configured"] is True and result["chat_configured"] is False
    assert result["chat_missing_config"] == ["FITNESS_CHAT_API_KEY"]
    assert result["models"]["chat"] == "deepseek-flash"
    assert "private-video-key" not in response.text


def test_timeout_settles_conservative_budget_without_exposing_secret(app):
    """网络中断保守结算，不暴露异常 URL 或授权信息。"""
    def timeout(request):
        """模拟服务可能已处理请求但客户端连接中断。"""
        raise httpx.ReadTimeout("secret-key-from-remote", request=request)
    settings = Settings(_env_file=None, api_key="test", vision_input_per_million=1, vision_output_per_million=1)
    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        provider = ChatProvider(settings, app.state.db, client)
        with pytest.raises(ProviderError, match="超时") as error:
            provider.complete([{"role": "user", "content": "hi"}], [], "timeout")
        assert "secret-key" not in str(error.value)
    budget = app.state.db.budget_summary()
    assert budget["reserved"] == 0 and budget["spent"] > 0
