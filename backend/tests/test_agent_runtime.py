"""底层运行图的恢复验收：重启、副作用幂等、共享预算和证据隔离。"""
import json
from copy import deepcopy

import pytest
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app
from test_agents import client as conversation_client
from test_conversation import plan_and_sheet, start_ready

from fitness_agent.agent_tools import AgentTools
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.conversation import Message
from fitness_agent.db import BudgetExceeded
from fitness_agent.providers import ProviderError

app = conversation_app
client = conversation_client


def test_invalid_tool_arguments_return_actionable_paths_without_echoing_values(app):
    """参数错误可按schema修复；工具反馈不回显健康原文或输入值，也不执行坏请求。"""
    private_value = 'PRIVATE-HEALTH-VALUE'

    def repair(messages, tools):
        """读取实际工具反馈后修正状态枚举，不重试原来的无效值。"""
        feedback = json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))
        assert feedback['error'] == '工具参数格式无效'
        assert feedback['validation_issues'] == [{'path': 'status', 'type': 'literal_error'}]
        assert private_value not in json.dumps(feedback) and 'ctx' not in json.dumps(feedback)
        return call('get_training_state', {})

    provider = ScriptedProvider([call('get_training_state', {'status': private_value}), repair,
        {'role': 'assistant', 'content': '已核对训练单目录，当前没有训练单。'}])
    card, _, _ = run(app.state.db, provider, request_id='schema-feedback-repair-01')
    assert card['text'] == '已核对训练单目录，当前没有训练单。'
    assert not app.state.db.list('sheets') and not app.state.db.list('sessions') and not app.state.db.list('sets')


def test_fee_budget_can_close_tools_without_losing_facts_or_skipping_review(app):
    """只有费用预留失败才关闭工具；保留原始事实、输出上限与独立复查。"""
    def reject_catalog(messages, tools):
        """模拟目录太贵，但尚未发生付费请求。"""
        assert tools
        raise BudgetExceeded('合成费用预留不足')

    def finish(messages, tools):
        """只读收尾必须仍有工具证据，不能重新写记录或删除来源。"""
        assert tools == [] and any(row['role'] == 'tool' for row in messages)
        assert '回答仍需证据核验' in messages[-1]['content']
        return {'role': 'assistant', 'content': '当前资料已读取，未执行任何变更。'}

    provider = ScriptedProvider([call('get_profile', {'fields': ['goal']}), reject_catalog, finish,
        {'role': 'assistant', 'content': '{"status":"pass","issues":[]}'}])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(app.state.db, provider, request_id='fee-budget-finalize-01')
    assert card['quality']['status'] == 'passed' and card['agent_usage']['tool_calls'] == 1
    assert [row['tool'] for row in card['trace']][-2:] == ['budget_finalize', 'review']
    assert provider.keys[2].endswith(':budget-final') and provider.settings.chat_max_output_tokens == 2400
    with app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM personal_records').fetchone()[0] == 0


@pytest.mark.parametrize('facts_available', [False, True])
def test_fee_budget_never_invents_facts_or_retries_read_only_forever(app, facts_available):
    """没有事实就停止；只读费用也不够时仅失败一次，不改预算、不无限重试。"""
    def reject(messages, tools):
        """原月预算与费用记录保持不变。"""
        raise BudgetExceeded('合成预算不足')

    provider = ScriptedProvider(([call('get_profile', {'fields': ['goal']})] if facts_available else []) + [reject, reject])
    with pytest.raises(BudgetExceeded):
        run(app.state.db, provider, request_id='fee-budget-stop-' + str(facts_available))
    assert len(provider.seen) == (3 if facts_available else 1)
    assert not app.state.db.cost_history()


def test_other_value_errors_are_not_misclassified_as_fee_budget(app):
    """不按异常文案匹配预算，业务校验错误不能触发额外调用。"""
    def invalid(messages, tools):
        """普通值错误保持原有失败语义。"""
        raise ValueError('本月预算不足的普通文案')

    provider = ScriptedProvider([call('get_profile', {'fields': ['goal']}), invalid])
    with pytest.raises(ValueError):
        run(app.state.db, provider, request_id='fee-budget-not-a-limit')
    assert len(provider.seen) == 2


def test_fee_finalize_rechecks_changed_facts_before_sending_them_again(app):
    """关闭工具不等于沿用已失效依据，费用失败期间更正的字段必须阻断。"""
    def change_profile(messages, tools):
        """模拟另一页面在模型预留前改正本轮读取的字段。"""
        app.state.db.put('profile', 'me', {'goal': '新的合成目标'})
        raise BudgetExceeded('合成预算不足')

    provider = ScriptedProvider([call('get_profile', {'fields': ['goal']}), change_profile])
    with pytest.raises(ValueError, match='个人资料已变化'):
        run(app.state.db, provider, request_id='fee-budget-changed-facts')
    assert len(provider.seen) == 2 and not app.state.db.cost_history()


def test_multi_tool_queue_keeps_original_assistant_calls(app):
    """工具执行队列独立于模型原始调用列表，处理完仍能向原生接口一一配对。"""
    response = call("find_plans")
    response["tool_calls"].append(call("get_profile", call_id="call-profile")["tool_calls"][0])
    provider = ScriptedProvider([response, {"role": "assistant", "content": "资料已核对。"}])
    run(app.state.db, provider, request_id="runtime-multi-tool")
    messages = provider.seen[-1][0]
    calls = [call for m in messages if m["role"] == "assistant" for call in m.get("tool_calls") or []]
    results = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert [call["id"] for call in calls] == results == ["call-1", "call-profile"]
    assert len(response["tool_calls"]) == 2


@pytest.mark.parametrize("messages", [
    [{"role": "tool", "tool_call_id": "lost-call", "content": "{}"}],
    [call("get_profile")],
    [call("get_profile"), {"role": "user", "content": "未补工具结果"}],
    [call("get_profile"), {"role": "tool", "tool_call_id": "wrong-call", "content": "{}"}],
])
def test_invalid_tool_history_is_rejected_before_paid_request(app, messages):
    """缺失、错配和中途插入消息在本地阻断，不把服务商 400 误报成权限不足。"""
    provider = ChatProvider(app.state.settings, app.state.db)
    before = deepcopy(app.state.db.cost_history())
    try:
        with pytest.raises(ProviderError, match="已阻止付费请求"):
            provider.complete(messages, [], "invalid-tool-history")
    finally:
        provider.close()
    assert app.state.db.cost_history() == before


def test_completed_checkpoint_does_not_call_model_again(app):
    """重复请求复用最终图状态，预算计数保留，内部推理不进入回答。"""
    provider = ScriptedProvider([{"role": "assistant", "content": "你好", "reasoning_content": "内部文本"}])
    first, _, _ = run(app.state.db, provider, request_id="runtime-complete")
    second_provider = ScriptedProvider([])
    second, _, _ = run(app.state.db, second_provider, request_id="runtime-complete")
    assert first == second and not second_provider.seen
    assert second["agent_usage"]["model_calls"] == 1
    assert "内部文本" not in json.dumps(second, ensure_ascii=False)
    with pytest.raises(ValueError, match="不同内容"):
        run(app.state.db, ScriptedProvider([]), "另一问题", request_id="runtime-complete")


def test_restart_after_write_replays_same_tool_without_duplicate_sheet(client, app, monkeypatch):
    """模拟工具写入后、检查点落盘前崩溃，重启仍只生成一张原版草稿。"""
    plan, _ = plan_and_sheet(client)
    original = AgentTools.invoke
    tool_keys = []

    def crash_after_write(self, name, args, key):
        """只在第一次已提交写入后打断运行，检验副作用与检查点之间的窗口。"""
        result = original(self, name, args, key)
        tool_keys.append(key)
        if len(tool_keys) == 1:
            raise RuntimeError("模拟进程中断")
        return result

    monkeypatch.setattr(AgentTools, "invoke", crash_after_write)
    provider = ScriptedProvider([call("prepare_training", {"id": plan["id"]})])
    with pytest.raises(RuntimeError, match="进程中断"):
        run(app.state.db, provider, request_id="runtime-write-gap")
    sheets_after_crash = deepcopy(app.state.db.list("sheets"))
    restarted = ScriptedProvider([{"role": "assistant", "content": "草稿保留，请核对后开始。"}])
    card, _, _ = run(app.state.db, restarted, request_id="runtime-write-gap")
    assert len(restarted.seen) == 1 and tool_keys[0] == tool_keys[1]
    assert app.state.db.list("sheets") == sheets_after_crash
    assert card["agent_usage"] == {"model_calls": 2, "tool_calls": 1, "delegations": 0}
    assert len([c for c in card["cards"] if c["type"] == "plan_confirm"]) == 1
    assert not app.state.db.list("sessions")


def test_failed_model_resumes_only_failed_node_with_reasoning_and_cards(client, app):
    """已完成工具和原生推理消息保留；续接失败网络节点使用原调用编号。"""
    plan, _ = plan_and_sheet(client)

    def fail(messages, tools):
        """模拟模型连接超时，不伪造一个正常回答。"""
        raise ProviderError("模拟模型超时")

    response = {**call("prepare_training", {"id": plan["id"]}), "reasoning_content": "私有推理"}
    first = ScriptedProvider([response, fail])
    with pytest.raises(ProviderError):
        run(app.state.db, first, request_id="runtime-model-gap")
    before = deepcopy(app.state.db.list("sheets"))
    second = ScriptedProvider([{"role": "assistant", "content": "请核对训练单。"}])
    card, _, _ = run(app.state.db, second, request_id="runtime-model-gap")
    assert second.keys == [first.keys[-1]]
    assert any(m.get("reasoning_content") == "私有推理" for m in second.seen[0][0])
    assert app.state.db.list("sheets") == before and card["cards"]
    assert card["agent_usage"]["model_calls"] == 2
    assert "私有推理" not in json.dumps(card, ensure_ascii=False)


def test_restart_in_child_preserves_parent_and_returns_raw_evidence(client, app):
    """子 Agent 中断后恢复其节点，主 Agent 能核对子 Agent 引用的工具原文。"""
    plan, _ = plan_and_sheet(client)

    def crash(messages, tools):
        """模拟进程退出，区别于可交回主 Agent 的服务商错误。"""
        raise RuntimeError("进程退出")

    first = ScriptedProvider([call("delegate", {"agent": "knowledge", "task": "核对动作与 RM"}),
                              call("get_plan", {"id": plan["id"]}), crash])
    with pytest.raises(RuntimeError):
        run(app.state.db, first, request_id="runtime-child-gap")

    def child(messages, tools):
        """恢复子 Agent 的原始工具结果，而非重新查询或从主 Agent 推理补造。"""
        assert json.loads(messages[-1]["content"])["id"] == plan["id"]
        assert len([m for m in messages if m["role"] == "tool"]) == 1
        assert not any(t["function"]["name"] == "propose_record" for t in tools)
        return {"role": "assistant", "content": "原文是 8–12RM。"}

    def coordinator(messages, tools):
        """子 Agent 的意见和工具证据分开交回，完整证据可以追溯到稳定编号。"""
        result = json.loads(messages[-1]["content"])
        assert result["answer"] == "原文是 8–12RM。"
        assert result["evidence"][0]["tool"] == "get_plan"
        assert result["evidence"][0]["result"]["id"] == plan["id"]
        assert len(result["evidence"][0]["id"]) == 32
        return {"role": "assistant", "content": "RM 不是组数。"}

    second = ScriptedProvider([child, coordinator])
    card, _, _ = run(app.state.db, second, request_id="runtime-child-gap")
    assert second.keys[0] == first.keys[-1]
    assert card["agent_usage"] == {"model_calls": 4, "tool_calls": 1, "delegations": 1}


def test_resume_rejects_changed_session_revision(client, app):
    """中断期间已完成或调整的训练不能继续用旧状态产生新建议。"""
    _, _, session = start_ready(client)

    def fail(messages, tools):
        """在首次模型请求打断，检查训练版本变化是否先于重付费检查。"""
        raise ProviderError("模拟超时")

    with pytest.raises(ProviderError):
        run(app.state.db, ScriptedProvider([fail]), session_id=session["id"], request_id="runtime-revision")
    app.state.db.update("sessions", session["id"], revision=session.get("revision", 1) + 1)
    restarted = ScriptedProvider([])
    with pytest.raises(ValueError, match="训练状态已变化"):
        run(app.state.db, restarted, session_id=session["id"], request_id="runtime-revision")
    assert not restarted.seen


def test_resume_rejects_manual_edit_of_sheet_created_before_failure(client, app):
    """本轮刚生成的训练单尚不在此前主题历史里，也必须受到版本续接保护。"""
    plan, _ = plan_and_sheet(client)
    previous_ids = {sheet["id"] for sheet in app.state.db.list("sheets")}

    def fail(messages, tools):
        """准备成功后中断，用户仍能在已保留的卡片里人工改训练单。"""
        raise ProviderError("模型中断")

    provider = ScriptedProvider([call("prepare_training", {"id": plan["id"]}), fail])
    with pytest.raises(ProviderError):
        run(app.state.db, provider, request_id="runtime-manual-edit")
    created = next(s for s in app.state.db.list("sheets") if s["id"] not in previous_ids)
    app.state.db.update("sheets", created["id"], revision=created["revision"] + 1)
    with pytest.raises(ValueError, match="训练状态已变化"):
        run(app.state.db, ScriptedProvider([]), request_id="runtime-manual-edit")


def test_api_retry_reuses_nodes_and_keeps_internal_state_private(client, app, monkeypatch):
    """用户显式续接，重复点击和普通 POST 重试不再次调用模型或增加历史轮次。"""
    plan, _ = plan_and_sheet(client)
    provider = ScriptedProvider([call("prepare_training", {"id": plan["id"]})])
    monkeypatch.setattr("fitness_agent.conversation.ChatProvider.complete", lambda self, *args: provider.complete(*args))
    body = Message(text="请准备训练", request_id="runtime-api-retry").model_dump()
    client.post("/api/chat", json=body)
    failed = client.get("/api/chat").json()[0]
    assert failed["status"] == "failed" and failed["retryable"]
    assert not any(key in failed for key in ("model_messages", "runtime_version", "frames"))
    before = deepcopy(app.state.db.list("sheets"))
    provider.responses = iter([{"role": "assistant", "content": "草稿请核对。"}])
    assert client.post("/api/chat/runtime-api-retry/retry").status_code == 200
    completed = client.get("/api/chat").json()[0]
    assert completed["status"] == "completed" and not completed["retryable"]
    calls = len(provider.seen)
    client.post("/api/chat/runtime-api-retry/retry")
    client.post("/api/chat", json=body)
    assert len(provider.seen) == calls and app.state.db.list("sheets") == before
    assert len(client.get("/api/chat").json()) == 1


def test_retry_rejects_legacy_and_superseded_context(client, app):
    """旧运行时及已有后续对话的失败轮次不能重新插入主题，避免状态倒退。"""
    row = {"id": "legacy-failed", "text": "问题", "status": "failed", "steps": [], "created_at": "2026-01-01"}
    app.state.db.put("chat_turns", row["id"], row)
    assert client.post("/api/chat/legacy-failed/retry").status_code == 409
    app.state.db.update("chat_turns", row["id"], runtime_version=1)
    app.state.db.put("chat_turns", "next-turn", {**row, "id": "next-turn", "created_at": "2026-01-02"})
    assert client.post("/api/chat/legacy-failed/retry").status_code == 409
